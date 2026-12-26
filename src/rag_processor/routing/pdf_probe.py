"""Measures what is on the pages of a PDF, within hard limits.

It reports how much text a sample of pages holds, and which pages are pictures,
so that the classifier can tell text that can be extracted from text that only
exists as pixels.

PDF parsing is pure Python, cannot be interrupted from another thread and holds
the interpreter lock, and a one-kilobyte file is enough to keep it busy for ten
seconds. :func:`probe_pdf` therefore runs :func:`measure_text` in a child process
that is killed when it takes too long.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import re
import resource
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pdfplumber
from pdfminer.layout import LTChar, LTContainer, LTCurve, LTImage
from pdfminer.pdfdevice import PDFTextDevice
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
from pdfminer.pdfinterp import PDFPageInterpreter
from pdfminer.pdftypes import dict_value, int_value, stream_value
from pdfminer.psparser import literal_name
from pdfplumber.utils.text import chars_to_textmap

from rag_processor.core.exceptions import ValidationError
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    import io
    from collections.abc import Iterator
    from multiprocessing.connection import Connection
    from multiprocessing.context import ForkServerContext

    from pdfminer.layout import LTComponent
    from pdfminer.pdfcolor import PDFColorSpace
    from pdfminer.pdfdevice import PDFTextSeq
    from pdfminer.pdfinterp import PDFGraphicState, PDFTextState
    from pdfplumber._typing import T_obj
    from pdfplumber.page import Page

logger = get_logger(__name__)

_ENCRYPTED = "PDF is password-protected. Remove the password and upload it again."
_DAMAGED = "PDF is damaged and cannot be read. Export it again and upload the new file."
_NO_PAGES = "PDF has no pages"
_PAGE_SKIPPED = "PDF page skipped"
_TOO_COMPLEX = (
    "PDF is too complex to analyze. Split it into smaller files, or print it to a "
    "new PDF, and upload it again."
)

# Share of a page that pictures must cover for the page to be one picture, as a
# scan is. A scanned page placed on another common paper size still covers at
# least 78% of it (legal on letter), so three quarters leaves room for that.
SCAN_COVERAGE = 0.75
# Pictures covering less of a page than this are logos, icons and signatures.
_PICTURE_COVERAGE = 0.10
# Text drawn as outlines takes a curve or more for every character, thousands on
# a page. Forms, tables and slide graphics have few.
_DRAWN_PAGE_CURVES = 500
# A content stream this short can place pictures but not set a page of text.
_PLACING_ONLY_BYTES = 1024
# A content stream draws a picture or form as "/Name Do".
_DRAWN_OBJECT = re.compile(rb"/([^\s/<>\[\]()]+)\s+Do\b")
# Pages outside the sample that are checked, cheaply, for being pictures.
_MAX_PAGES_SEARCHED = 1000
# Text rendering modes that paint nothing (PDF 1.7, table 106).
_UNPAINTED_MODES = frozenset({3, 7})
# What pdfminer writes for a glyph when the font does not say which character it
# is. Such text is on the page for a reader, but cannot be extracted.
_UNMAPPED_GLYPH = re.compile(r"\(cid:\d+\)")


@dataclass(frozen=True)
class PicturePage:
    """A page that carries a picture of some size.

    Pictures that appear on more than one page (backgrounds, logos, watermarks)
    are decoration and do not count.

    Attributes:
        number (int): Page number, from 1.
        chars (int): Characters extracted from the page.
        coverage (float): Share of the page the pictures cover, 0 to 1.
        hidden_text (bool): Most of the text is not painted, as in the layer an
            OCR program puts over a scan. Only checked on pages that are covered.
    """

    number: int
    chars: int
    coverage: float
    hidden_text: bool = False


@dataclass(frozen=True)
class PdfText:
    """What was found on the pages of a PDF.

    Attributes:
        total_pages (int): Number of pages in the document.
        sampled_pages (int): Number of pages read, spread over the document.
        sampled_chars (int): Characters extracted from those pages.
        picture_pages (tuple[PicturePage, ...]): Pages with a picture, among the
            sampled ones and others that looked like they were only a picture.
        drawn_pages (int): Sampled pages drawn with a great many curves.
        unmapped_pages (tuple[int, ...]): For each sampled page on which glyphs
            with no known character outnumber the other characters, the number
            of those glyphs. They are not counted in ``sampled_chars``.
    """

    total_pages: int
    sampled_pages: int
    sampled_chars: int
    picture_pages: tuple[PicturePage, ...] = ()
    drawn_pages: int = 0
    unmapped_pages: tuple[int, ...] = ()


@dataclass(frozen=True)
class _PageContent:
    """Facts about one page. Each picture is (object id, share of the page)."""

    chars: int
    pictures: tuple[tuple[int | None, float], ...]
    curves: int
    unmapped: int = 0


class UnreadablePdfError(ValidationError):
    """A PDF cannot be analyzed. The message tells the user what to do about it."""


def _open_failure(exc: Exception) -> str:
    """Log why a PDF could not be opened.

    Args:
        exc (Exception): What pdfplumber raised.

    Returns:
        str: What to tell the user.
    """
    # pdfplumber wraps the pdfminer error as the first argument. Its text is not
    # usable: str(PDFPasswordIncorrect()) is empty.
    cause: object = exc.args[0] if exc.args else exc
    encryption_errors = (PDFPasswordIncorrect, PDFEncryptionError)
    encrypted = isinstance(cause, encryption_errors) or isinstance(
        exc, encryption_errors
    )
    logger.info(
        "PDF cannot be opened",
        error_type=type(cause if isinstance(cause, Exception) else exc).__name__,
        error=str(exc),
    )
    return _ENCRYPTED if encrypted else _DAMAGED


def measure_text(source: Path | io.BytesIO, max_pages: int) -> PdfText:
    """Read a sample of pages, in the calling process.

    At most twice ``max_pages`` pages are parsed: the sample, spread over the
    document, and then pages elsewhere that look like they are only a picture,
    so that a few scanned pages in a long file are not stepped over.

    There is no limit on time or memory. Use :func:`probe_pdf` for uploads.

    Args:
        source (Path | io.BytesIO): PDF on disk or in memory.
        max_pages (int): Maximum number of pages in the sample.

    Returns:
        PdfText: Page and character counts, and the pages with pictures.

    Raises:
        MemoryError: If the process runs out of memory.
        UnreadablePdfError: If the PDF is encrypted, damaged or empty.
    """
    # #ASSUME: External Resources: pdfplumber does not document what it raises.
    # Besides its own errors, damaged files make it raise TypeError, IndexError,
    # KeyError, AttributeError and others from deep inside the parser.
    # #VERIFY: test_reason covers a real file for each kind that was seen, and
    # everything else is treated as damage to this one file.
    try:
        with pdfplumber.open(source) as pdf:
            pages = pdf.pages
            sample = _spread(len(pages), max_pages)
            read = {index: _read_page(pages[index]) for index in sample}
            sampled = [content for content in read.values() if content is not None]
            found = _picture_pages(read)
            if not any(_is_bare_scan(page) for page in found):
                for index in _find_picture_only(pages, read, max_pages):
                    read[index] = _read_page(pages[index])
                found = _picture_pages(read)
            picture_pages = tuple(
                replace(page, hidden_text=_text_is_hidden(pages[page.number - 1]))
                if page.chars and page.coverage >= SCAN_COVERAGE
                else page
                for page in found
            )
    except MemoryError:
        raise
    except Exception as exc:
        raise UnreadablePdfError(_open_failure(exc)) from exc

    if not sample:
        raise UnreadablePdfError(_NO_PAGES)
    if not sampled:
        raise UnreadablePdfError(_DAMAGED)
    return PdfText(
        total_pages=len(pages),
        sampled_pages=len(sampled),
        sampled_chars=sum(content.chars for content in sampled),
        picture_pages=picture_pages,
        drawn_pages=sum(content.curves >= _DRAWN_PAGE_CURVES for content in sampled),
        unmapped_pages=tuple(
            content.unmapped for content in sampled if content.unmapped
        ),
    )


def probe_pdf(
    path: Path,
    *,
    max_pages: int,
    timeout_seconds: float,
    memory_mb: int,
) -> PdfText:
    """Count the text on a sample of pages, in a child process with limits.

    Blocks until the child answers or is killed, so call it from a worker thread.

    Args:
        path (Path): PDF on disk.
        max_pages (int): Maximum number of pages to read.
        timeout_seconds (float): Time after which the child is killed.
        memory_mb (int): Address space the child may use.

    Returns:
        PdfText: Page and character counts.

    Raises:
        UnreadablePdfError: If the PDF is encrypted, damaged or empty, or exceeds
            one of the limits.
    """
    context = _process_context()
    receiver, sender = context.Pipe(duplex=False)
    child = context.Process(
        target=_run_child,
        args=(sender, path, max_pages, memory_mb),
        daemon=True,
    )
    # #CRITICAL: Timing: the caller's thread cannot be cancelled, so this block
    # must always end soon after the timeout, whatever the file does.
    # #VERIFY: poll() bounds the wait and SIGKILL cannot be ignored by the child.
    try:
        child.start()
        sender.close()
        outcome: PdfText | str = _TOO_COMPLEX
        if receiver.poll(timeout_seconds):
            try:
                outcome = receiver.recv()
            except EOFError:
                # The child died without an answer, for example killed by the
                # kernel for using too much memory.
                logger.warning("PDF probe process died", exit_code=child.exitcode)
        else:
            logger.warning("PDF probe timed out", timeout_seconds=timeout_seconds)
    finally:
        receiver.close()
        if child.pid is not None:
            child.kill()
            child.join()
        child.close()

    if isinstance(outcome, str):
        raise UnreadablePdfError(outcome)
    return outcome


def _run_child(
    sender: Connection,
    path: Path,
    max_pages: int,
    memory_mb: int,
) -> None:
    """Measure a PDF and send the result, or the reason there is none.

    Args:
        sender (Connection): Where to send a ``PdfText`` or a reason.
        path (Path): PDF on disk.
        max_pages (int): Maximum number of pages to read.
        memory_mb (int): Address space this process may use.
    """
    # Parsing can allocate about 90 MB per second. Without a limit of its own, a
    # few such files at once would get the whole service killed for its memory.
    limit = memory_mb * 1024 * 1024
    # macOS does not implement this limit, and a container may already have set a
    # lower one. Both raise ValueError, and neither is a reason to refuse the PDF.
    with contextlib.suppress(ValueError):
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    # Several probes can still add up to more than the container has. The kernel
    # should then stop one of them, which refuses one PDF, and not the service.
    # Only Linux has this file.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")
    # #CRITICAL: Security: pdfminer's warnings quote values from the file, which
    # is the user's, and nothing else in this process keeps them out of the logs.
    # #VERIFY: test_parser_warnings_do_not_quote_the_file reads standard error.
    logging.getLogger("pdfminer").setLevel(logging.CRITICAL)
    outcome: PdfText | str
    try:
        outcome = measure_text(path, max_pages)
    except UnreadablePdfError as exc:
        outcome = exc.message
    except MemoryError:
        outcome = _TOO_COMPLEX
    sender.send(outcome)


@lru_cache(maxsize=1)
def _process_context() -> ForkServerContext:
    """Return the multiprocessing context for probe processes.

    A fork server starts each child from a clean single-threaded process, which
    is safe while this process runs threads, and it imports the PDF libraries
    once instead of once per file.

    Each child also runs the script that started this process, here the
    ``uvicorn`` command, before it starts work. Preloading ``__main__`` is meant
    to spare it that, but Python before 3.13 never tells the fork server where
    the script is, so what the script imports is named as well. Without it,
    every PDF paid for importing the server again.

    Returns:
        ForkServerContext: Context whose server has this module loaded.
    """
    context = multiprocessing.get_context("forkserver")
    # A module that is not installed is passed over in silence.
    context.set_forkserver_preload(["__main__", __name__, "uvicorn.main"])
    return context


def _spread(total: int, limit: int) -> list[int]:
    """Pick page indexes spread evenly from the first page to the last.

    Args:
        total (int): Number of pages in the document.
        limit (int): Maximum number of indexes.

    Returns:
        list[int]: Ascending page indexes.
    """
    if total <= limit:
        return list(range(total))
    if limit == 1:
        return [0]
    return [index * (total - 1) // (limit - 1) for index in range(limit)]


def _leaves(container: LTContainer[LTComponent]) -> Iterator[LTComponent]:
    """Yield everything drawn on a page, looking inside forms and figures.

    Args:
        container (LTContainer[LTComponent]): A page layout or a part of one.

    Yields:
        LTComponent: Each thing that does not hold others, in drawing order.
    """
    for item in container:
        if isinstance(item, LTContainer):
            yield from _leaves(cast("LTContainer[LTComponent]", item))
        else:
            yield item


def _page_objects(page: Page) -> tuple[list[T_obj], list[T_obj], int]:
    """Collect what measuring a page needs: characters, pictures and curves.

    ``page.chars``, ``page.images`` and ``len(page.curves)`` answer the same, but
    to get there pdfplumber builds a dictionary of some twenty resolved values
    for every character, line and curve, which took most of the processor time
    spent on a page of text. Laying the text out reads seven of them.

    Args:
        page (Page): Page to read.

    Returns:
        tuple[list[T_obj], list[T_obj], int]: Characters, with what the text
        layout reads; pictures, as pdfplumber describes them; number of curves.
    """
    chars: list[T_obj] = []
    pictures: list[T_obj] = []
    curves = 0
    left, top = page.mediabox[:2]
    height = page.height
    for item in _leaves(page.layout):
        # #CRITICAL: Data Integrity: a marked-content id is whatever the file
        # says, and so can a font's name be. Nested deeply enough, pdfplumber
        # cannot read either and the page counts as unreadable. Anything but
        # the usual types is still handed to it, so that stays so.
        # #VERIFY: test_page_pdfplumber_cannot_read_is_still_skipped.
        mcid = getattr(item, "mcid", None)
        unusual = not (mcid is None or isinstance(mcid, int))
        if isinstance(item, LTImage):
            pictures.append(page.process_object(item))
        elif isinstance(item, LTChar):
            if unusual or not isinstance(item.fontname, str):
                page.process_object(item)
            # pdfplumber's own arithmetic, so that characters fall into the same
            # words and lines to the last decimal place.
            char_top = (height - item.y1) + top
            chars.append(
                {
                    "text": item.get_text(),
                    "upright": item.upright,
                    "x0": item.x0 + left,
                    "x1": item.x1 + left,
                    "top": char_top,
                    "bottom": (height - item.y0) + top,
                    "doctop": page.initial_doctop + char_top,
                }
            )
        else:
            if unusual:
                page.process_object(item)
            # Lines and rectangles are subclasses, and are not curves.
            curves += type(item) is LTCurve
    return chars, pictures, curves


def _read_page(page: Page) -> _PageContent | None:
    """Read one page and release the parsed page.

    Args:
        page (Page): Page to read.

    Returns:
        _PageContent | None: What is on it, or None if the page cannot be read.
        Other readers often can, so one bad page does not condemn the document.

    Raises:
        MemoryError: If the process runs out of memory.
    """
    try:
        chars, images, curves = _page_objects(page)
        # The text page.extract_text() gives, laid out by the same function.
        laid_out = chars_to_textmap(chars, layout_bbox=page.bbox).as_string
        text, unmapped = _UNMAPPED_GLYPH.subn("", laid_out)
        pictures = tuple(
            (image["stream"].objid, _share_of_page(image, _visible_box(page)))
            for image in images
        )
        if unmapped <= len("".join(text.split())):
            unmapped = 0  # a few stray glyphs, such as symbols in a formula
        return _PageContent(len(text), pictures, curves, unmapped)
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - see the note in measure_text
        logger.info(_PAGE_SKIPPED, error_type=type(exc).__name__)
        return None
    finally:
        # pdfplumber keeps the parsed layout of every visited page until told
        # otherwise: about 8 MB for a page of plain text.
        page.close()


def _visible_box(page: Page) -> tuple[float, float, float, float]:
    """Return the part of a page that is shown and printed.

    Cropping a page, for example to cut the margins off a scan, sets its CropBox
    and leaves the MediaBox as large as it was.

    Args:
        page (Page): Page to read.

    Returns:
        tuple[float, float, float, float]: Left, top, right, bottom of the CropBox
        within the MediaBox, or the MediaBox if the two do not overlap.
    """
    left, top, right, bottom = page.bbox
    crop_left, crop_top, crop_right, crop_bottom = page.cropbox
    box = (
        max(left, crop_left),
        max(top, crop_top),
        min(right, crop_right),
        min(bottom, crop_bottom),
    )
    return box if box[0] < box[2] and box[1] < box[3] else page.bbox


def _share_of_page(
    image: dict[str, float], bbox: tuple[float, float, float, float]
) -> float:
    """Return the share of a page that one picture covers.

    Args:
        image (dict[str, float]): Picture as pdfplumber reports it.
        bbox (tuple[float, float, float, float]): Page: left, top, right, bottom.

    Returns:
        float: Between 0 and 1. Parts outside the page do not count.
    """
    left, top, right, bottom = bbox
    width = min(image["x1"], right) - max(image["x0"], left)
    height = min(image["bottom"], bottom) - max(image["top"], top)
    area = (right - left) * (bottom - top)
    return max(width, 0) * max(height, 0) / area if area > 0 else 0.0


def _picture_pages(read: dict[int, _PageContent | None]) -> list[PicturePage]:
    """List the pages that carry a picture which is not decoration.

    Args:
        read (dict[int, _PageContent | None]): Pages read, by index.

    Returns:
        list[PicturePage]: In page order, without the check for hidden text.
    """
    readable = sorted(
        (index, content) for index, content in read.items() if content is not None
    )
    # On how many of the pages read each picture appears. Inline pictures have no
    # object id and belong to their page.
    # #EDGE: Data integrity: a scanned page put in twice can share one picture
    # object, and then passes for a background.
    # #VERIFY: counted in KNOWN_FAILURES of tests/unit/test_routing_accuracy.py.
    uses = Counter(
        ref
        for _, content in readable
        for ref in {ref for ref, _ in content.pictures if ref is not None}
    )
    found: list[PicturePage] = []
    for index, content in readable:
        own = sum(
            share for ref, share in content.pictures if ref is None or uses[ref] == 1
        )
        if own >= _PICTURE_COVERAGE:
            found.append(PicturePage(index + 1, content.chars, min(own, 1.0)))
    return found


def _is_bare_scan(page: PicturePage) -> bool:
    """Tell whether a page settles that the document has pages without text.

    Args:
        page (PicturePage): Page with a picture.

    Returns:
        bool: True for a covered page with no text, other than the first, which
        may be a cover.
    """
    return page.number > 1 and page.coverage >= SCAN_COVERAGE and not page.chars


def _find_picture_only(
    pages: list[Page],
    read: dict[int, _PageContent | None],
    limit: int,
) -> list[int]:
    """Pick pages outside the sample that look like they are only a picture.

    No page is parsed here, so the search costs little even in a long document.

    Args:
        pages (list[Page]): All pages.
        read (dict[int, _PageContent | None]): Pages already read, by index.
        limit (int): Maximum number of pages to pick.

    Returns:
        list[int]: Page indexes, spread over the candidates.
    """
    others = [index for index in range(len(pages)) if index not in read]
    candidates = [
        others[position]
        for position in _spread(len(others), _MAX_PAGES_SEARCHED)
        if _only_places_objects(pages[others[position]])
    ]
    return [candidates[position] for position in _spread(len(candidates), limit)]


def _only_places_objects(page: Page) -> bool:
    """Check for a page that draws a picture or form and next to nothing else.

    Some tools wrap a whole page of text or drawing in a form, so a form that is
    drawn has to be short as well. Reading those pages would cost as much again
    as the sample.

    Args:
        page (Page): Page to check, without parsing it.

    Returns:
        bool: True if it has such objects, a very short content stream, and draws
        no long form.

    Raises:
        MemoryError: If the process runs out of memory.
    """
    try:
        xobjects = dict_value(page.page_obj.resources.get("XObject"))
        if not xobjects:
            return False
        parts = [stream_value(part) for part in page.page_obj.contents]
        # The stored size is checked first, so that only small streams are
        # decompressed: a page of prose can also be stored in a kilobyte.
        if sum(int_value(part.get("Length")) for part in parts) > _PLACING_ONLY_BYTES:
            return False
        content = b"\n".join(part.get_data() for part in parts)
        if len(content) > _PLACING_ONLY_BYTES:
            return False
        for name in _DRAWN_OBJECT.findall(content):
            drawn = stream_value(xobjects.get(name.decode("latin-1")))
            if (
                literal_name(drawn.get("Subtype")) == "Form"
                and int_value(drawn.get("Length")) > _PLACING_ONLY_BYTES
            ):
                return False
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - see the note in measure_text
        logger.info(_PAGE_SKIPPED, error_type=type(exc).__name__)
        return False
    return True


class _PaintCounter(PDFTextDevice):
    """Counts the characters a page paints and those it only places."""

    painted = 0
    unpainted = 0

    def render_string(
        self,
        textstate: PDFTextState,
        seq: PDFTextSeq,
        ncs: PDFColorSpace,
        graphicstate: PDFGraphicState,
    ) -> None:
        """Count one run of text. Called by pdfminer.

        Args:
            textstate (PDFTextState): Font and rendering mode of the run.
            seq (PDFTextSeq): Text, with spacing adjustments.
            ncs (PDFColorSpace): Not used.
            graphicstate (PDFGraphicState): Not used.
        """
        del ncs, graphicstate  # part of pdfminer's signature
        font = textstate.font
        if font is None:
            return
        count = sum(
            sum(1 for _ in font.decode(part)) for part in seq if isinstance(part, bytes)
        )
        if textstate.render in _UNPAINTED_MODES:
            self.unpainted += count
        else:
            self.painted += count


def _text_is_hidden(page: Page) -> bool:
    """Check whether most of a page's text is invisible.

    Args:
        page (Page): Page to read.

    Returns:
        bool: True if more characters are placed than painted. False if the
        page cannot be read.

    Raises:
        MemoryError: If the process runs out of memory.
    """
    counter = _PaintCounter(page.pdf.rsrcmgr)
    try:
        PDFPageInterpreter(page.pdf.rsrcmgr, counter).process_page(page.page_obj)
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - see the note in measure_text
        logger.info(_PAGE_SKIPPED, error_type=type(exc).__name__)
        return False
    return counter.unpainted > counter.painted
