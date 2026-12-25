"""Tests for the bounded PDF text probe."""

from __future__ import annotations

import io
import multiprocessing
import os
import subprocess
import sys
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from rag_processor.models.job import FileClassification, Pipeline
from rag_processor.routing.classifier import FileClassifier
from rag_processor.routing.pdf_probe import (
    UnreadablePdfError,
    measure_text,
    probe_pdf,
)
from rag_processor.routing.router import FileRouter
from tests.unit import file_samples as samples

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
        """A 2 KB file must not occupy a worker for ten seconds."""
        # The first probe also starts the fork server, which is not timed here.
        warm_up = self._store(tmp_path, samples.text_pdf())
        probe_pdf(warm_up, max_pages=1, timeout_seconds=30, memory_mb=1024)
        path = self._store(tmp_path, samples.slow_pdf())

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
        path.write_bytes(samples.slow_pdf())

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
        path.write_bytes(samples.slow_pdf())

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
