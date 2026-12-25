"""Upload tests that use real file bytes, real limits and the real file system.

``test_ingest.py`` mocks MIME detection to focus on the response contract. These
tests do not: they exercise libmagic, the size limit, temp-file cleanup and
routing together, because that is where uploads were wrongly rejected or leaked.
"""

from __future__ import annotations

import asyncio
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
from rag_processor.core.config import Settings
from rag_processor.main import app
from rag_processor.models.job import FileClassification, Pipeline, Priority
from rag_processor.routing.router import FileRouter, RoutingResult
from tests.unit import file_samples as samples

if TYPE_CHECKING:
    from collections.abc import Generator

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

    def test_classification_runs_off_the_event_loop(self, client: TestClient) -> None:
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
        response = _upload(client, ("a.txt", b"hello world\n"))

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

    def test_routing_failure_removes_the_batch(
        self, client: TestClient, upload_dir: Path
    ) -> None:
        """An unexpected classifier error must not orphan stored files."""

        class BrokenRouter(FileRouter):
            def route_from_bytes(self, *_: object, **__: object) -> RoutingResult:
                raise RuntimeError

            def route_from_path(self, *_: object, **__: object) -> RoutingResult:
                raise RuntimeError

        app.dependency_overrides[get_file_router] = BrokenRouter
        response = _upload(client, ("a.txt", b"hello\n"), ("b.txt", b"hello\n"))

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
        """Cancelling the handler removes finished files and the partial one.

        Stalling on read 1 leaves the finished first file and an empty temp file on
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
