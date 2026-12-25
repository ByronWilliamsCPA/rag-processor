"""Measures how much text a PDF contains, within hard limits.

PDF parsing is pure Python, cannot be interrupted from another thread and holds
the interpreter lock, and a one-kilobyte file is enough to keep it busy for ten
seconds. :func:`probe_pdf` therefore runs :func:`measure_text` in a child process
that is killed when it takes too long.
"""

from __future__ import annotations

import contextlib
import multiprocessing
import resource
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect

from rag_processor.core.exceptions import ValidationError
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    import io
    from multiprocessing.connection import Connection
    from multiprocessing.context import ForkServerContext

    from pdfplumber.page import Page

logger = get_logger(__name__)

_ENCRYPTED = "PDF is password-protected. Remove the password and upload it again."
_DAMAGED = "PDF is damaged and cannot be read. Export it again and upload the new file."
_NO_PAGES = "PDF has no pages"
_TOO_COMPLEX = (
    "PDF is too complex to analyze. Split it into smaller files, or print it to a "
    "new PDF, and upload it again."
)


@dataclass(frozen=True)
class PdfText:
    """Amount of text found on the sampled pages of a PDF.

    Attributes:
        total_pages (int): Number of pages in the document.
        sampled_pages (int): Number of pages that were read.
        sampled_chars (int): Characters extracted from those pages.
    """

    total_pages: int
    sampled_pages: int
    sampled_chars: int


class UnreadablePdfError(ValidationError):
    """A PDF cannot be analyzed. The message tells the user what to do about it."""


def measure_text(source: Path | io.BytesIO, max_pages: int) -> PdfText:
    """Count the text on a sample of pages, in the calling process.

    There is no limit on time or memory. Use :func:`probe_pdf` for uploads.

    Args:
        source (Path | io.BytesIO): PDF on disk or in memory.
        max_pages (int): Maximum number of pages to read.

    Returns:
        PdfText: Page and character counts.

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
            counts = [_count_chars(pages[index]) for index in sample]
    except MemoryError:
        raise
    except Exception as exc:
        # pdfplumber wraps the pdfminer error as the first argument. Its text is
        # not usable: str(PDFPasswordIncorrect()) is empty.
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
        raise UnreadablePdfError(_ENCRYPTED if encrypted else _DAMAGED) from exc

    if not counts:
        raise UnreadablePdfError(_NO_PAGES)
    readable = [count for count in counts if count is not None]
    if not readable:
        raise UnreadablePdfError(_DAMAGED)
    return PdfText(
        total_pages=len(pages),
        sampled_pages=len(readable),
        sampled_chars=sum(readable),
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

    Returns:
        ForkServerContext: Context whose server has this module loaded.
    """
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload(["__main__", __name__])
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


def _count_chars(page: Page) -> int | None:
    """Count the characters on one page and release the parsed page.

    Args:
        page (Page): Page to read.

    Returns:
        int | None: Number of characters, or None if the page cannot be read.
        Other readers often can, so one bad page does not condemn the document.

    Raises:
        MemoryError: If the process runs out of memory.
    """
    try:
        return len(page.extract_text() or "")
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - see the note in measure_text
        logger.info("PDF page skipped", error_type=type(exc).__name__)
        return None
    finally:
        # pdfplumber keeps the parsed layout of every visited page until told
        # otherwise: about 8 MB for a page of plain text.
        page.close()
