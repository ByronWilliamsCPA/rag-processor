"""Tests for the bounded PDF text probe."""

from __future__ import annotations

import io
import multiprocessing
import os
import random
import subprocess
import sys
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pdfplumber
import pytest
from pdfminer.layout import LTChar
from pdfplumber.page import Page
from pdfplumber.utils.text import chars_to_textmap

from rag_processor.models.job import FileClassification, Pipeline
from rag_processor.routing import pdf_probe
from rag_processor.routing.classifier import FileClassifier
from rag_processor.routing.pdf_probe import (
    UnreadablePdfError,
    measure_text,
    probe_pdf,
)
from rag_processor.routing.router import FileRouter
from tests.unit import file_samples as samples
from tests.unit.routing_set import measure

LINE = "The quick brown fox jumps over the lazy dog and keeps on running far away."
MEDIA_BOX = b"[0 0 1200 792]"
FONT = b"/F1 3 0 R"


def _numbered_pages(count: int) -> bytes:
    """Return a PDF whose page N shows N copies of one character."""
    return samples.pdf(*(samples.pdf_text("x" * n) for n in range(1, count + 1)))


class TestSampling:
    """Only a bounded number of pages is parsed, spread over the document."""

    def test_short_document_is_read_in_full(self) -> None:
        """Below the limit nothing changes."""
        result = measure_text(io.BytesIO(_numbered_pages(4)), max_pages=10)

        assert result.total_pages == 4
        assert result.sampled_pages == 4
        assert result.sampled_chars == 1 + 2 + 3 + 4

    def test_long_document_is_sampled_from_first_to_last_page(self) -> None:
        """Page N has N characters, so the sum tells which pages were read."""
        result = measure_text(io.BytesIO(_numbered_pages(31)), max_pages=4)

        assert result.total_pages == 31
        assert result.sampled_pages == 4
        assert result.sampled_chars == 1 + 11 + 21 + 31

    def test_one_page_limit(self) -> None:
        """The smallest allowed setting reads the first page."""
        result = measure_text(io.BytesIO(_numbered_pages(3)), max_pages=1)

        assert result.sampled_chars == 1

    def test_pages_are_released_after_reading(self) -> None:
        """Memory must not grow with the number of sampled pages."""
        dense = b"BT /F1 8 Tf 20 780 Td " + (b"(%s) Tj 0 -12 Td " % LINE.encode()) * 20

        def peak(pages: int) -> int:
            content = io.BytesIO(samples.pdf(*[dense + b"ET"] * pages))
            tracemalloc.start()
            measure_text(content, max_pages=pages)
            peak_bytes = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            return peak_bytes

        assert peak(5) < 2 * peak(1)


class TestUnreadable:
    """Every failure turns into a reason the user can act on."""

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            (samples.encrypted_pdf(), "password-protected"),
            (b"%PDF-1.4\nnot really a pdf", "damaged"),
            (samples.text_pdf()[:300], "damaged"),
            (samples.text_pdf().replace(MEDIA_BOX, b"[(a) 0 1 1]"), "damaged"),
            (samples.text_pdf().replace(MEDIA_BOX, b"null"), "damaged"),
            (samples.text_pdf().replace(MEDIA_BOX, b"[]"), "damaged"),
            (samples.text_pdf().replace(FONT, b"/F1 <</Subtype/Type0>>"), "damaged"),
            (samples.pdf(), "no pages"),
        ],
        ids=[
            "encrypted",
            "garbage",
            "truncated",
            "MalformedPDFException",
            "TypeError",
            "IndexError",
            "KeyError-on-only-page",
            "no-pages",
        ],
    )
    def test_reason(self, content: bytes, reason: str) -> None:
        """Whatever pdfplumber raises, the caller sees one error type."""
        with pytest.raises(UnreadablePdfError, match=reason):
            measure_text(io.BytesIO(content), max_pages=10)

    def test_one_bad_page_does_not_condemn_the_document(self) -> None:
        """pdfplumber gives up on pages that other readers can still show."""
        content = samples.pdf(samples.pdf_text(LINE), samples.pdf_text(LINE))
        broken = content.replace(FONT, b"/F1 <</Subtype/Type0>>", 1)

        result = measure_text(io.BytesIO(broken), max_pages=10)

        assert result.total_pages == 2
        assert result.sampled_pages == 1
        assert result.sampled_chars == len(LINE)


def _one_page(content: bytes, *, boxes: str = "", resources: str = "") -> bytes:
    """Return a one-page PDF with ``/F1`` (Helvetica) and any extra entries."""
    pdf = measure._Pdf()
    picture = pdf.image(measure._scan(random.Random("probe")))
    boxes = boxes or "/MediaBox [0 0 612 792]"
    resources = resources or (
        f"<< /Font << /F1 {pdf.font} 0 R >> /XObject << /Im0 {picture} 0 R >> >>"
    )
    pdf._pages.append(
        pdf.add(
            f"<< /Type /Page /Parent {pdf._tree} 0 R {boxes} "
            f"/Contents {pdf.stream(content)} 0 R /Resources {resources} >>".encode()
        )
    )
    return pdf.build()


def _gaps_at_the_tolerance() -> bytes:
    """Characters about 3 units apart, the distance that starts a word or line."""
    rng = random.Random("gaps")
    shown = [b"BT /F1 10 Tf "]
    for row in range(40):
        x = 0.0
        for _ in range(30):
            x += 2.222 + rng.choice([0, 2.9999, 3, 3.0001, -1, 8])
            y = 700 - 12 * row + rng.choice([0, 0, 2.9999, 3, 3.0001])
            shown.append(b"1 0 0 1 %.4f %.4f Tm (i) Tj " % (x - 1000, y - 1000))
    boxes = "/MediaBox [-1000.333 -1000.777 -388.333 -208.777]"
    return _one_page(b"".join(shown) + b"ET", boxes=boxes)


_TURNED = (
    b"BT /F1 12 Tf 0 1 -1 0 300 100 Tm (read from below) Tj "
    b"-1 0 0 -1 400 500 Tm (upside down) Tj 0.7 0.7 -0.7 0.7 90 90 Tm (aslant) Tj "
    b"1 0 0 1 72 700 Tm (upright) Tj ET"
)
_DRAWING = (
    b"1 1 m 2 3 4 5 6 7 c S 10 10 m 20 30 l S 10 10 20 30 re f "
    b"5 5 m 9 9 l 9 1 l h B /P << /MCID 4 >> BDC 1 1 m 8 2 l 3 9 l S EMC "
    b"BI /W 2 /H 2 /CS /G /BPC 8 ID abcd EI q 612 0 0 792 0 0 cm /Im0 Do Q"
)


class TestSameAsPdfplumber:
    """Reading less per character must not change anything that is found."""

    @pytest.mark.parametrize(
        "content",
        [
            measure._two_columns(random.Random("two"), 2),
            measure._searchable_in_form(random.Random("form"), 1),
            measure._unmapped_text([(120, "beside readable text")]),
            _gaps_at_the_tolerance(),
            _one_page(_TURNED),
            _one_page(_TURNED, boxes="/MediaBox [50 -70 662 722] /Rotate 90"),
            _one_page(_DRAWING),
            _one_page(b""),
        ],
        ids=[
            "columns",
            "text-in-a-form",
            "unmapped",
            "tolerance",
            "turned-text",
            "turned-page",
            "drawing",
            "blank",
        ],
    )
    def test_text_pictures_and_curves(self, content: bytes) -> None:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            for page in pdf.pages:
                expected = (page.extract_text(), page.images, len(page.curves))
                page.close()

                chars, images, curves = pdf_probe._page_objects(page)
                text = chars_to_textmap(chars, layout_bbox=page.bbox).as_string

                assert (text, curves) == (expected[0], expected[2])
                assert [
                    (image["stream"].objid, image["x0"], image["top"], image["x1"])
                    for image in images
                ] == [
                    (image["stream"].objid, image["x0"], image["top"], image["x1"])
                    for image in expected[1]
                ]

    def test_characters_are_not_turned_into_pdfplumber_objects(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """That took most of the processor time spent on a page of text."""
        handled: list[object] = []
        original = Page.process_object

        def counting(page, item):
            handled.append(item)
            return original(page, item)

        monkeypatch.setattr(Page, "process_object", counting)

        result = measure_text(io.BytesIO(samples.text_pdf()), max_pages=10)

        assert result.sampled_chars > 100
        assert not [item for item in handled if isinstance(item, LTChar)]

    @pytest.mark.parametrize(
        "drawn",
        [b"BT /F1 9 Tf 72 700 Td (words) Tj ET", b"1 1 m 2 3 4 5 6 7 c S"],
        ids=["text", "curve"],
    )
    def test_page_pdfplumber_cannot_read_is_still_skipped(self, drawn: bytes) -> None:
        """A marked-content id nested beyond reading, which only a bad file has."""
        nested = b"[" * 3000 + b"]" * 3000
        content = _one_page(b"/P << /MCID " + nested + b" >> BDC " + drawn + b" EMC")

        with pytest.raises(UnreadablePdfError, match="damaged"):
            measure_text(io.BytesIO(content), max_pages=10)

    def test_font_name_that_contains_itself(self) -> None:
        pdf = measure._Pdf()
        loop = pdf.add(b"")
        pdf._objects[loop - 1] = b"[%d 0 R]" % loop
        descriptor = pdf.add(b"<< /Type /FontDescriptor /FontName %d 0 R >>" % loop)
        font = pdf.add(
            b"<< /Type /Font /Subtype /TrueType /BaseFont /Own "
            b"/FontDescriptor %d 0 R >>" % descriptor
        )
        resources = pdf.add(b"<< /Font << /F1 %d 0 R >> >>" % font)
        pdf.page(b"BT /F1 9 Tf 72 700 Td (words) Tj ET", resources=resources)
        content = io.BytesIO(pdf.build())

        with pytest.raises(UnreadablePdfError, match="damaged"):
            measure_text(content, max_pages=10)


# The uvicorn command, reduced to what matters here: it imports the server, and a
# probe process runs it again before doing its work.
_LAUNCHER = """
import multiprocessing, os, sys
from pathlib import Path

if multiprocessing.current_process().name != "MainProcess":
    Path(os.environ["SEEN"]).write_text(str("uvicorn.main" in sys.modules))

import uvicorn.main
from rag_processor.routing.pdf_probe import probe_pdf

if __name__ == "__main__":
    probe_pdf(Path(sys.argv[1]), max_pages=1, timeout_seconds=30, memory_mb=1024)
"""


class TestChildProcess:
    """The probe runs where it can be stopped."""

    @staticmethod
    def _store(tmp_path: Path, content: bytes) -> Path:
        path = tmp_path / "upload.part"
        path.write_bytes(content)
        return path

    def test_result_comes_back(self, tmp_path: Path) -> None:
        """A normal file gives the same answer as an in-process call."""
        content = _numbered_pages(12)
        path = self._store(tmp_path, content)

        result = probe_pdf(path, max_pages=3, timeout_seconds=30, memory_mb=1024)

        assert result == measure_text(io.BytesIO(content), max_pages=3)

    def test_server_is_not_imported_again_for_every_file(self, tmp_path: Path) -> None:
        """Each child runs the launching script, which must find its imports."""
        pytest.importorskip("uvicorn")
        launcher = tmp_path / "launcher.py"
        launcher.write_text(_LAUNCHER)
        path = self._store(tmp_path, samples.text_pdf())
        seen = tmp_path / "seen"

        subprocess.run(  # noqa: S603 - fixed command, no user input
            [sys.executable, str(launcher), str(path)],
            env={**os.environ, "SEEN": str(seen)},
            check=True,
            timeout=60,
        )

        # From Python 3.13 the child does not run the script again at all.
        assert seen.exists() or sys.version_info >= (3, 13)
        assert not seen.exists() or seen.read_text() == "True"

    def test_reason_comes_back(self, tmp_path: Path) -> None:
        """A rejection crosses the process boundary."""
        path = self._store(tmp_path, samples.encrypted_pdf())

        with pytest.raises(UnreadablePdfError, match="password-protected"):
            probe_pdf(path, max_pages=3, timeout_seconds=30, memory_mb=1024)

    def test_slow_pdf_is_killed(self, tmp_path: Path) -> None:
        """A file of a few KB must not occupy a worker for half a minute."""
        # The first probe also starts the fork server, which is not timed here.
        warm_up = self._store(tmp_path, samples.text_pdf())
        probe_pdf(warm_up, max_pages=1, timeout_seconds=30, memory_mb=1024)
        path = self._store(tmp_path, samples.slow_pdf(samples.OUTLASTS_A_TIME_LIMIT))

        started = time.monotonic()
        with pytest.raises(UnreadablePdfError, match="too complex"):
            probe_pdf(path, max_pages=10, timeout_seconds=1, memory_mb=4096)

        assert time.monotonic() - started < 4
        assert multiprocessing.active_children() == []

    @pytest.mark.skipif(sys.platform != "linux", reason="the kernel setting is Linux's")
    def test_child_is_the_first_to_go_when_memory_runs_out(
        self, tmp_path: Path
    ) -> None:
        """Several probes at once must not get the service itself killed."""
        path = tmp_path / "slow.pdf"
        path.write_bytes(samples.slow_pdf(samples.OUTLASTS_A_TIME_LIMIT))

        def probe() -> None:
            with pytest.raises(UnreadablePdfError):
                probe_pdf(path, max_pages=1, timeout_seconds=3, memory_mb=4096)

        with ThreadPoolExecutor(1) as worker:
            running = worker.submit(probe)
            scores: set[str] = set()
            deadline = time.monotonic() + 2
            while "1000" not in scores and time.monotonic() < deadline:
                for child in multiprocessing.active_children():
                    score = Path(f"/proc/{child.pid}/oom_score_adj")
                    scores.add(score.read_text().strip())
                time.sleep(0.02)
            running.result()

        assert "1000" in scores

    def test_memory_limit(self, tmp_path: Path) -> None:
        """Running out of the memory allowance is a rejection, not a crash."""
        path = self._store(tmp_path, samples.slow_pdf())

        with pytest.raises(UnreadablePdfError, match="too complex"):
            probe_pdf(path, max_pages=10, timeout_seconds=60, memory_mb=400)


class TestRouting:
    """Classifier and router pass the outcome on."""

    def test_classifier_applies_the_time_limit(self, tmp_path: Path) -> None:
        """A PDF that hits the limit is refused with a reason."""
        path = tmp_path / "slow.pdf"
        path.write_bytes(samples.slow_pdf(samples.OUTLASTS_A_TIME_LIMIT))

        result = FileClassifier(pdf_timeout_seconds=1).classify_from_path(path)

        assert result.classification == FileClassification.UNKNOWN
        assert result.rejection_reason is not None
        assert "too complex" in result.rejection_reason

    def test_readable_pdf_has_no_rejection(self, tmp_path: Path) -> None:
        """The normal case routes to document processing."""
        path = tmp_path / "ok.part"
        path.write_bytes(samples.text_pdf())

        result = FileRouter().route_from_path(path, "ok.pdf")

        assert result.classification == FileClassification.BORN_DIGITAL_PDF
        assert result.pipeline == Pipeline.DOC_PROCESSING
        assert result.rejection_reason is None

    def test_large_media_file_is_not_loaded(self, tmp_path: Path) -> None:
        """Files other than PDFs are classified without reading them whole."""
        path = tmp_path / "long.wav"
        path.write_bytes(samples.wav(seconds=1500))
        size = path.stat().st_size

        tracemalloc.start()
        result = FileRouter().route_from_path(path)
        peak_bytes = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()

        assert result.classification == FileClassification.AUDIO
        assert peak_bytes < size / 10
