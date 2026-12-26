"""Upload tests that use real file bytes, real limits and the real file system.

``test_ingest.py`` mocks MIME detection to focus on the response contract. These
tests do not: they exercise libmagic, the size limit, temp-file cleanup and
routing together, because that is where uploads were wrongly rejected or leaked.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import UploadFile, status
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile as StarletteUploadFile

from rag_processor.api.dependencies import get_file_router
from rag_processor.api.ingest import ingest_files
from rag_processor.auth.models import CloudflareUser
from rag_processor.core.config import Settings, settings
from rag_processor.main import app
from rag_processor.middleware.correlation import (
    get_correlation_id,
    set_correlation_id,
)
from rag_processor.models.job import FileClassification, Pipeline, Priority
from rag_processor.routing import probe_pool
from rag_processor.routing.router import FileRouter, RoutingResult
from tests.unit import file_samples as samples

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

MAX_BYTES = 1024 * 1024


@pytest.fixture
def upload_dir(tmp_path: Path) -> Path:
    """Return the root upload directory."""
    return tmp_path


@pytest.fixture(autouse=True)
def ingest_settings(upload_dir: Path) -> Generator[MagicMock, None, None]:
    """Use the shipped MIME allowlist with a 1 MB limit and a temp directory."""
    with (
        patch("rag_processor.auth.cloudflare.settings") as auth,
        patch("rag_processor.api.ingest.settings") as mock,
    ):
        auth.cloudflare_enabled = False
        mock.max_file_size_mb = 1
        mock.max_file_size_bytes = MAX_BYTES
        mock.max_files_per_upload = 100
        mock.max_upload_total_mb = 500
        mock.max_upload_total_bytes = 500 * MAX_BYTES
        mock.allowed_mime_types = Settings.model_fields[
            "allowed_mime_types"
        ].get_default(call_default_factory=True)
        mock.upload_dir = str(upload_dir)
        mock.enqueue_enabled = False
        yield mock


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    """Create a client that turns unhandled server errors into 500 responses."""
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _upload(client: TestClient, *files: tuple[str, bytes]) -> Any:
    return client.post(
        "/api/v1/ingest",
        files=[
            ("files", (name, BytesIO(content), "application/octet-stream"))
            for name, content in files
        ],
    )


def _stored_files(upload_dir: Path) -> list[Path]:
    return sorted(p for p in upload_dir.rglob("*") if p.is_file())


def _entries(upload_dir: Path) -> list[Path]:
    return list(upload_dir.rglob("*"))


def _user() -> CloudflareUser:
    return CloudflareUser(
        email="dev@localhost",
        user_id="dev-user-001",
        groups=[],
        issued_at="2026-01-01T00:00:00Z",
        expires_at="2026-01-01T00:00:00Z",
    )


class _StubRouter(FileRouter):
    """Route every file to Prepare-Doc, after calling `seen` with its type."""

    def __init__(self, seen: Callable[[str | None], object]) -> None:
        super().__init__()
        self._seen = seen

    def route_from_path(
        self,
        file_path: str | Path,
        filename: str | None = None,
        *,
        mime_type: str | None = None,
    ) -> RoutingResult:
        self._seen(mime_type)
        return RoutingResult(
            FileClassification.DOCUMENT, Pipeline.DOC_PROCESSING, "high", {}
        )


async def _ingest(router: FileRouter, *files: tuple[str, bytes]) -> Any:
    """Call the upload handler on this event loop."""
    return await ingest_files(
        files=[UploadFile(BytesIO(data), filename=name) for name, data in files],
        priority=Priority.NORMAL,
        user=_user(),
        file_router=router,
    )


def _pdf(name: str = "a.pdf") -> tuple[str, bytes]:
    return name, samples.text_pdf()


class _Signal:
    """An event of the running loop that another thread can set.

    Waiting for it takes no thread, which some tests have only one of.
    """

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._event = asyncio.Event()

    def set(self) -> None:
        self._loop.call_soon_threadsafe(self._event.set)

    async def wait(self) -> None:
        await asyncio.wait_for(self._event.wait(), timeout=5)


def _submissions(
    executor: ThreadPoolExecutor, monkeypatch: pytest.MonkeyPatch
) -> _Signal:
    """Return a signal set when the executor is next handed work."""
    submitted = _Signal()
    submit = executor.submit

    def submit_and_tell(*args: Any, **kwargs: Any) -> Any:
        future = submit(*args, **kwargs)
        submitted.set()
        return future

    monkeypatch.setattr(executor, "submit", submit_and_tell)
    return submitted


@pytest.fixture
def probe_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Callable[[int], ThreadPoolExecutor], None, None]:
    """Give PDFs a fresh set of probe threads of the given number."""
    made: list[ThreadPoolExecutor] = []

    def make(count: int) -> ThreadPoolExecutor:
        monkeypatch.setattr(probe_pool.settings, "pdf_probe_concurrency", count)
        probe_pool.pdf_probe_executor.cache_clear()
        made.append(probe_pool.pdf_probe_executor())
        return made[-1]

    yield make
    for executor in made:
        executor.shutdown(wait=False, cancel_futures=True)
    probe_pool.pdf_probe_executor.cache_clear()


class TestRealFileTypes:
    """Every allowed type must survive a round trip through the real libmagic."""

    @pytest.mark.parametrize(
        ("filename", "content", "file_type", "classification"),
        [
            ("a.wav", samples.wav(), "audio/wav", "audio"),
            ("a.m4a", samples.m4a(), "audio/mp4", "audio"),
            ("a.mp3", samples.mp3(), "audio/mpeg", "audio"),
            ("art.mp3", samples.mp3_with_cover_art(), "audio/mpeg", "audio"),
            ("a.ogg", samples.ogg(), "audio/ogg", "audio"),
            ("a.flac", samples.flac(), "audio/flac", "audio"),
            ("v.mp4", samples.mp4(), "video/mp4", "video"),
            ("v.m4v", samples.m4v(), "video/mp4", "video"),
            ("v.mov", samples.mov(), "video/quicktime", "video"),
            ("v.webm", samples.webm(), "video/webm", "video"),
            ("d.pdf", samples.text_pdf(), "application/pdf", "born_digital_pdf"),
            ("d.doc", samples.legacy_doc(), "application/msword", "document"),
            ("d.docx", samples.ooxml("word/document.xml"), samples.DOCX, "document"),
            ("d.xlsx", samples.ooxml("xl/workbook.xml"), samples.XLSX, "document"),
            ("d.pptx", samples.ooxml("ppt/presentation.xml"), samples.PPTX, "document"),
            ("d.csv", samples.CSV, "text/csv", "document"),
            ("d.txt", b"Meeting notes\n", "text/plain", "document"),
            ("d.md", samples.MARKDOWN, "text/markdown", "document"),
            ("py.md", samples.MARKDOWN_WITH_PYTHON, "text/markdown", "document"),
            ("js.md", samples.MARKDOWN_WITH_SCRIPT, "text/markdown", "document"),
            ("py.txt", samples.MARKDOWN_WITH_PYTHON, "text/plain", "document"),
            ("n.md", b"Files start with %PDF-1.7.\n", "text/markdown", "document"),
            ("n.txt", b"Files start with %PDF-1.7.\n", "text/plain", "document"),
            ("n.csv", b"header,%PDF-1.4\n", "text/csv", "document"),
        ],
        ids=[
            "wav",
            "m4a",
            "mp3",
            "mp3-cover-art",
            "ogg",
            "flac",
            "mp4",
            "m4v",
            "mov",
            "webm",
            "pdf",
            "doc",
            "docx",
            "xlsx",
            "pptx",
            "csv",
            "txt",
            "markdown",
            "markdown-with-python",
            "markdown-with-js",
            "txt-with-python",
            "markdown-quoting-pdf",
            "txt-quoting-pdf",
            "csv-quoting-pdf",
        ],
    )
    def test_accepted_with_canonical_type(
        self,
        client: TestClient,
        filename: str,
        content: bytes,
        file_type: str,
        classification: str,
    ) -> None:
        """The upload is accepted, and both layers agree on what the file is."""
        response = _upload(client, (filename, content))

        assert response.status_code == status.HTTP_201_CREATED, response.text
        job = response.json()["jobs"][0]
        assert job["file_type"] == file_type
        assert job["classification"] == classification
        assert job["pipeline"] != "none"

    @pytest.mark.parametrize(
        ("filename", "content"),
        [
            ("report.docx", samples.zip_of("a.txt", "b.txt")),
            ("report.docx", samples.zip_of("word/document.xml", "b.txt")),
            ("report.docx", samples.zip_of("[Content_Types].xml", "b.txt")),
            ("report.docx", samples.ooxml("word/document.xml")[:-30]),
            ("both.docx", samples.zip_of("[Content_Types].xml", "word/a", "xl/a")),
            ("tool.py", samples.MARKDOWN_WITH_PYTHON),
            ("tool.md", b"#!/bin/sh\nexit 0\n" + bytes(range(256)) * 8),
            ("photo.txt", b"BM\x36\x30\0\0\0\0\0\0\x36\0\0\0\x28\0\0\0" + b"\0" * 40),
        ],
        ids=[
            "zip-named-docx",
            "word-folder-without-content-types",
            "content-types-without-office-part",
            "truncated-docx",
            "two-office-types-at-once",
            "source-code",
            "binary-payload-named-md",
            "bmp-named-txt",
        ],
    )
    def test_filename_does_not_buy_acceptance(
        self, client: TestClient, upload_dir: Path, filename: str, content: bytes
    ) -> None:
        """A document extension on other content is still refused."""
        response = _upload(client, (filename, content))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
        assert "not allowed" in response.json()["detail"]["errors"][0]
        assert list(upload_dir.iterdir()) == []

    def test_routing_uses_the_type_that_was_validated(self, client: TestClient) -> None:
        """Detecting twice could route a file as something nobody checked."""
        with patch(
            "rag_processor.api.ingest.detect_mime_type", return_value="image/png"
        ):
            response = _upload(client, ("a.txt", b"hello\n"))

        job = response.json()["jobs"][0]
        assert job["file_type"] == "image/png"
        assert job["classification"] == "image"


class TestBoundedMemory:
    """Uploads are streamed, never held in memory as one object."""

    def test_oversize_file_is_not_read_in_full(self, client: TestClient) -> None:
        """Reading stops as soon as the limit is passed."""
        sizes: list[int] = []
        lengths: list[int] = []
        original_read = StarletteUploadFile.read

        async def spy(self: StarletteUploadFile, size: int = -1) -> bytes:
            data = await original_read(self, size)
            sizes.append(size)
            lengths.append(len(data))
            return data

        with patch.object(StarletteUploadFile, "read", spy):
            response = _upload(client, ("big.bin", b"\0" * (8 * MAX_BYTES)))

        assert "exceeds maximum size" in response.text
        assert sizes, "the handler no longer reads through UploadFile.read"
        assert min(sizes) > 0, "an unbounded read() pulls the whole file into memory"
        assert sum(lengths) <= 3 * MAX_BYTES

    @pytest.mark.parametrize(
        ("filename", "content"),
        [("a.txt", b"hello world\n"), ("a.pdf", samples.text_pdf())],
        ids=["text", "pdf"],
    )
    def test_classification_runs_off_the_event_loop(
        self, client: TestClient, filename: str, content: bytes
    ) -> None:
        """PDF parsing is slow and blocking, so it must not run on the loop."""
        on_loop: list[bool] = []

        class ProbeRouter(FileRouter):
            def _probe(self) -> RoutingResult:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    on_loop.append(False)
                else:
                    on_loop.append(True)
                return RoutingResult(
                    FileClassification.DOCUMENT, Pipeline.DOC_PROCESSING, "high", {}
                )

            def route_from_bytes(self, *_: object, **__: object) -> RoutingResult:
                return self._probe()

            def route_from_path(self, *_: object, **__: object) -> RoutingResult:
                return self._probe()

        app.dependency_overrides[get_file_router] = ProbeRouter
        response = _upload(client, (filename, content))

        assert response.status_code == status.HTTP_201_CREATED
        assert on_loop == [False]


class TestSizeStatusCode:
    """413 means size was the only problem."""

    BIG = b"\0" * (MAX_BYTES + 1)

    def test_all_oversize_returns_413(self, client: TestClient) -> None:
        """Every file rejected for size gives 413 with the usual detail shape."""
        response = _upload(client, ("a.bin", self.BIG), ("b.bin", self.BIG))

        assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
        assert response.json()["detail"] == {
            "message": "No valid files uploaded",
            "errors": [
                "a.bin: File exceeds maximum size of 1MB",
                "b.bin: File exceeds maximum size of 1MB",
            ],
        }

    def test_mixed_reasons_return_400(self, client: TestClient) -> None:
        """One file rejected for another reason makes the whole answer 400."""
        response = _upload(client, ("a.bin", self.BIG), ("empty.txt", b""))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert len(response.json()["detail"]["errors"]) == 2

    def test_exactly_at_the_limit_is_accepted(self, client: TestClient) -> None:
        """The limit itself is allowed."""
        response = _upload(client, ("a.txt", b"line of text\n" * 80659 + b"x" * 9))

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["jobs"][0]["file_size_bytes"] == MAX_BYTES

    def test_oversize_next_to_valid_file(
        self, client: TestClient, upload_dir: Path
    ) -> None:
        """A valid file still goes through, and only that file stays on disk."""
        response = _upload(client, ("a.bin", self.BIG), ("ok.txt", b"hello\n"))

        assert response.status_code == status.HTTP_201_CREATED
        body = response.json()
        assert body["total_files"] == 1
        assert body["rejected"] == [
            {"filename": "a.bin", "reason": "File exceeds maximum size of 1MB"}
        ]
        assert [p.read_bytes() for p in _stored_files(upload_dir)] == [b"hello\n"]


class TestCleanup:
    """No failure path may leave upload data behind."""

    @pytest.mark.parametrize(
        ("filename", "content"),
        [("a.txt", b"hello\n"), ("a.pdf", samples.text_pdf())],
        ids=["text", "pdf"],
    )
    def test_routing_failure_removes_the_batch(
        self, client: TestClient, upload_dir: Path, filename: str, content: bytes
    ) -> None:
        """An unexpected classifier error must not orphan stored files."""

        class BrokenRouter(FileRouter):
            def route_from_bytes(self, *_: object, **__: object) -> RoutingResult:
                raise RuntimeError

            def route_from_path(self, *_: object, **__: object) -> RoutingResult:
                raise RuntimeError

        app.dependency_overrides[get_file_router] = BrokenRouter
        response = _upload(client, (filename, content), ("b.txt", b"hello\n"))

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert list(upload_dir.iterdir()) == []

    def test_all_invalid_removes_the_batch(
        self, client: TestClient, upload_dir: Path
    ) -> None:
        """Rejected files leave neither temp files nor an empty directory."""
        response = _upload(client, ("a.txt", b""), ("b.zip", samples.zip_of("x")))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert list(upload_dir.iterdir()) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stall_on_read", [1, 2])
    async def test_cancelled_request_removes_the_batch(
        self, upload_dir: Path, stall_on_read: int
    ) -> None:
        """Cancelling the handler removes copied files and the partial one.

        Stalling on read 1 leaves the copied first file and an empty temp file on
        disk; stalling on read 2 leaves data in the temp file as well.
        """
        stalled = asyncio.Event()

        class StalledUpload(UploadFile):
            reads = 0

            async def read(self, size: int = -1) -> bytes:
                self.reads += 1
                if self.reads == stall_on_read:
                    stalled.set()
                    await asyncio.Event().wait()
                return await super().read(size)

        user = CloudflareUser(
            email="dev@localhost",
            user_id="dev-user-001",
            groups=[],
            issued_at="2026-01-01T00:00:00Z",
            expires_at="2026-01-01T00:00:00Z",
        )
        task = asyncio.create_task(
            ingest_files(
                files=[
                    UploadFile(BytesIO(b"hello\n"), filename="done.txt"),
                    StalledUpload(BytesIO(b"hello\n"), filename="slow.txt"),
                ],
                priority=Priority.NORMAL,
                user=user,
                file_router=FileRouter(),
            )
        )
        await asyncio.wait_for(stalled.wait(), timeout=5)
        assert len(_stored_files(upload_dir)) == 2

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert _entries(upload_dir) == []

    @pytest.mark.parametrize("fails", ["Job", "enqueue_batch_jobs"])
    def test_failure_after_storing_removes_the_batch(
        self,
        client: TestClient,
        upload_dir: Path,
        ingest_settings: MagicMock,
        fails: str,
    ) -> None:
        """Every step between storing and queueing cleans up when it fails."""
        ingest_settings.enqueue_enabled = True
        with patch(f"rag_processor.api.ingest.{fails}", side_effect=RuntimeError):
            response = _upload(client, ("a.txt", b"hello\n"))

        assert response.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR
        assert list(upload_dir.iterdir()) == []


class TestUnusablePdfs:
    """A PDF nobody can process is refused up front, with a reason."""

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            (samples.encrypted_pdf(), "password"),
            (samples.text_pdf()[:60], "damaged"),
        ],
        ids=["encrypted", "truncated"],
    )
    def test_rejected_without_affecting_other_files(
        self, client: TestClient, upload_dir: Path, content: bytes, reason: str
    ) -> None:
        """The other files of the upload are still accepted."""
        response = _upload(client, ("bad.pdf", content), ("ok.txt", b"hello\n"))

        assert response.status_code == status.HTTP_201_CREATED, response.text
        body = response.json()
        assert [job["filename"] for job in body["jobs"]] == ["ok.txt"]
        assert [file["filename"] for file in body["rejected"]] == ["bad.pdf"]
        assert reason in body["rejected"][0]["reason"]
        assert "1 file(s) rejected" in body["message"]
        assert len(_stored_files(upload_dir)) == 1

    def test_nothing_rejected_gives_an_empty_list(self, client: TestClient) -> None:
        """Clients can read ``rejected`` without checking whether it is there."""
        response = _upload(client, ("ok.txt", b"hello\n"))

        assert response.json()["rejected"] == []


class TestUploadLimits:
    """Limits on the upload as a whole."""

    def test_too_many_files(
        self, client: TestClient, upload_dir: Path, ingest_settings: MagicMock
    ) -> None:
        """One file over the limit refuses the upload before anything is stored."""
        ingest_settings.max_files_per_upload = 2
        files = [(f"{i}.txt", b"hello\n") for i in range(3)]

        assert _upload(client, *files[:2]).status_code == status.HTTP_201_CREATED
        before = _stored_files(upload_dir)
        response = _upload(client, *files)

        assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
        assert response.json()["detail"] == {
            "message": "Upload is too large",
            "errors": ["Upload has 3 files; the maximum is 2"],
        }
        assert _stored_files(upload_dir) == before

    def test_too_many_bytes_in_total(
        self, client: TestClient, upload_dir: Path, ingest_settings: MagicMock
    ) -> None:
        """Files that are fine one by one can be too much together."""
        ingest_settings.max_upload_total_mb = 1
        ingest_settings.max_upload_total_bytes = MAX_BYTES
        half = b"x" * (MAX_BYTES // 2)

        at_limit = _upload(client, ("a.txt", half), ("b.txt", half))
        assert at_limit.status_code == status.HTTP_201_CREATED
        before = _stored_files(upload_dir)
        response = _upload(client, ("a.txt", half), ("b.txt", half + b"x"))

        assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
        assert response.json()["detail"]["errors"] == [
            "Upload exceeds the maximum total size of 1MB"
        ]
        assert _stored_files(upload_dir) == before

    def test_shipped_defaults(self) -> None:
        """The defaults are 100 files and 500 MB."""
        shipped = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

        assert shipped.max_files_per_upload == 100
        assert shipped.max_upload_total_bytes == 500 * 1024 * 1024


class TestStoredNames:
    """The name on disk comes from the job, never from the user."""

    @pytest.mark.parametrize(
        "filename",
        [
            "a." + "b" * 300,
            "報告書" * 60 + ".txt",
            "é" * 250,
            "." + "x" * 300,
            "../../../etc/passwd",
            "CON.txt",
            "a b<>:|?*.txt",
            "..",
        ],
        ids=[
            "long-extension",
            "multibyte-stem",
            "no-extension",
            "dotfile",
            "traversal",
            "reserved",
            "special-characters",
            "parent-dir",
        ],
    )
    def test_any_name_is_accepted_and_kept_as_metadata(
        self, client: TestClient, upload_dir: Path, filename: str
    ) -> None:
        """Two files with the same awkward name are stored side by side."""
        response = _upload(client, (filename, b"hello\n"), (filename, b"again\n"))

        assert response.status_code == status.HTTP_201_CREATED, response.text
        body = response.json()
        batch_dir = upload_dir / body["batch_id"]
        assert [job["filename"] for job in body["jobs"]] == [filename, filename]
        assert [
            (batch_dir / f"{job['job_id']}.txt").read_bytes() for job in body["jobs"]
        ] == [b"hello\n", b"again\n"]
        assert len(_stored_files(upload_dir)) == 2

    def test_extension_follows_the_content(
        self, client: TestClient, upload_dir: Path
    ) -> None:
        """The worker can trust the extension, whatever the user called the file."""
        response = _upload(client, ("notes.txt", samples.text_pdf()))

        assert response.status_code == status.HTTP_201_CREATED, response.text
        assert [p.suffix for p in _stored_files(upload_dir)] == [".pdf"]


class TestProbeThreads:
    """PDFs are classified on threads of their own, a few at a time."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [1, 2])
    async def test_no_more_pdfs_are_probed_at_once_than_there_are_threads(
        self, probe_threads: Callable[[int], ThreadPoolExecutor], count: int
    ) -> None:
        """Each probe is a process of its own, whatever the number of uploads."""
        probe_threads(count)
        together = threading.Barrier(count, timeout=5)
        lock = threading.Lock()
        running = 0
        peak = 0

        def probe(_: str | None) -> None:
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            together.wait()
            time.sleep(0.05)
            with lock:
                running -= 1

        router = _StubRouter(probe)
        await asyncio.gather(*(_ingest(router, _pdf()) for _ in range(6)))

        assert peak == count

    @pytest.mark.asyncio
    async def test_a_pdf_being_probed_holds_no_default_thread(
        self, probe_threads: Callable[[int], ThreadPoolExecutor]
    ) -> None:
        """Other work does not wait behind PDFs, however many there are."""
        probe_threads(1)
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        probing = _Signal()
        release = threading.Event()

        def probe(mime_type: str | None) -> None:
            if mime_type == "application/pdf":
                probing.set()
                release.wait(10)

        router = _StubRouter(probe)
        pdfs = [asyncio.create_task(_ingest(router, _pdf())) for _ in range(2)]
        try:
            await probing.wait()
            text = await asyncio.wait_for(
                _ingest(router, ("a.txt", b"hello\n")), timeout=5
            )
            assert text.total_files == 1
        finally:
            release.set()
            await asyncio.gather(*pdfs)

    @pytest.mark.asyncio
    async def test_pdf_is_probed_on_a_probe_thread_with_the_correlation_id(
        self, probe_threads: Callable[[int], ThreadPoolExecutor]
    ) -> None:
        """The log entries of a probe still say which request it belongs to."""
        probe_threads(1)
        set_correlation_id("probe-of-this-request")
        seen: list[tuple[str, str | None]] = []
        router = _StubRouter(
            lambda _: seen.append(
                (threading.current_thread().name, get_correlation_id())
            )
        )

        await _ingest(router, _pdf())

        [(thread, correlation_id)] = seen
        assert thread.startswith("pdf-probe")
        assert correlation_id == "probe-of-this-request"

    @pytest.mark.slow
    @pytest.mark.asyncio
    async def test_waiting_for_a_probe_thread_is_not_timed(
        self,
        probe_threads: Callable[[int], ThreadPoolExecutor],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A sound PDF is not refused as too complex because it had to wait."""
        executor = probe_threads(1)
        monkeypatch.setattr(settings, "pdf_probe_timeout_seconds", 3.0)
        router = FileRouter()
        # Start the process that probes are forked from, outside the measurement
        await _ingest(router, _pdf())
        release = threading.Event()
        executor.submit(release.wait, 30)
        submitted = _submissions(executor, monkeypatch)

        upload = asyncio.create_task(_ingest(router, _pdf()))
        await submitted.wait()
        # In the queue for longer than the probe's time limit
        await asyncio.sleep(4)
        release.set()
        response = await upload

        [job] = response.jobs
        assert job.classification == FileClassification.BORN_DIGITAL_PDF
        assert response.rejected == []

    @pytest.mark.asyncio
    async def test_cancelled_while_waiting_for_a_probe_thread_leaves_nothing(
        self,
        probe_threads: Callable[[int], ThreadPoolExecutor],
        upload_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A PDF whose request is cancelled before its turn is never probed."""
        executor = probe_threads(1)
        release = threading.Event()
        executor.submit(release.wait, 10)
        probed: list[str | None] = []
        submitted = _submissions(executor, monkeypatch)
        task = asyncio.create_task(_ingest(_StubRouter(probed.append), _pdf()))
        await submitted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert _entries(upload_dir) == []
        release.set()
        executor.submit(lambda: None).result(5)
        assert probed == []

    @pytest.mark.asyncio
    async def test_cancelled_while_a_probe_runs_leaves_nothing(
        self,
        probe_threads: Callable[[int], ThreadPoolExecutor],
        upload_dir: Path,
    ) -> None:
        """A running probe cannot be stopped, but its request is cleaned up."""
        executor = probe_threads(1)
        second = _Signal()
        release = threading.Event()
        probed: list[str | None] = []

        def probe(mime_type: str | None) -> None:
            probed.append(mime_type)
            if len(probed) == 2:
                second.set()
                release.wait(10)

        task = asyncio.create_task(
            _ingest(_StubRouter(probe), _pdf("a.pdf"), _pdf("b.pdf"))
        )
        await second.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert _entries(upload_dir) == []
        release.set()
        # The thread is free again
        executor.submit(lambda: None).result(5)


class TestEarlyRelease:
    """A PDF can wait long for its turn; the server's copies must not wait too."""

    @pytest.mark.asyncio
    async def test_uploads_are_released_before_any_is_inspected(self) -> None:
        """A file up to 1 MiB stays in memory until it is closed."""
        files = [
            UploadFile(BytesIO(b"hello\n"), filename="a.txt"),
            UploadFile(BytesIO(b""), filename="empty.txt"),
            UploadFile(BytesIO(samples.text_pdf()), filename="c.pdf"),
        ]
        closed: list[list[bool]] = []
        router = _StubRouter(
            lambda _: closed.append([upload.file.closed for upload in files])
        )

        await ingest_files(
            files=files,
            priority=Priority.NORMAL,
            user=_user(),
            file_router=router,
        )

        assert closed == [[True, True, True], [True, True, True]]

    @pytest.mark.asyncio
    async def test_a_refused_upload_is_released_too(self) -> None:
        """One that is too large or empty is not looked at again."""
        files = [
            UploadFile(BytesIO(b"\0" * (MAX_BYTES + 1)), filename="big.bin"),
            UploadFile(BytesIO(b""), filename="empty.txt"),
            UploadFile(BytesIO(b"hello\n"), filename="ok.txt"),
        ]
        closed: list[list[bool]] = []
        router = _StubRouter(
            lambda _: closed.append([upload.file.closed for upload in files])
        )

        await ingest_files(
            files=files,
            priority=Priority.NORMAL,
            user=_user(),
            file_router=router,
        )

        assert closed == [[True, True, True]]

    def test_rejections_stay_in_the_order_of_the_files(
        self, client: TestClient
    ) -> None:
        """Some are refused while being copied, others when they are inspected."""
        response = _upload(
            client,
            ("a.zip", samples.zip_of("x")),
            ("empty.txt", b""),
            ("ok.txt", b"hello\n"),
            ("big.bin", b"\0" * (MAX_BYTES + 1)),
        )

        assert response.status_code == status.HTTP_201_CREATED
        refused = [file["filename"] for file in response.json()["rejected"]]
        assert refused == ["a.zip", "empty.txt", "big.bin"]
