"""Tests for ingest API endpoint."""

import tempfile
from io import BytesIO
from unittest.mock import patch

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from rag_processor.main import app
from rag_processor.models.batch import Batch
from tests.unit import file_samples as samples


@pytest.fixture
def temp_upload_dir():
    """Create a temporary upload directory."""
    return tempfile.mkdtemp()


@pytest.fixture(autouse=True)
def mock_auth_settings():
    """Mock auth settings to enable bypass mode."""
    with patch("rag_processor.auth.cloudflare.settings") as mock:
        mock.cloudflare_enabled = False
        yield mock


@pytest.fixture(autouse=True)
def mock_ingest_settings(temp_upload_dir):
    """Mock ingest settings for file upload."""
    with patch("rag_processor.api.ingest.settings") as mock:
        mock.max_file_size_mb = 100
        mock.max_file_size_bytes = 100 * 1024 * 1024
        mock.max_files_per_upload = 100
        mock.max_upload_total_mb = 500
        mock.max_upload_total_bytes = 500 * 1024 * 1024
        mock.allowed_mime_types = [
            "application/pdf",
            "image/png",
            "image/jpeg",
            "text/plain",
        ]
        mock.upload_dir = temp_upload_dir
        # Default to no enqueue so the base upload tests don't require Redis.
        mock.enqueue_enabled = False
        yield mock


@pytest.fixture
def client():
    """Create test client."""
    return TestClient(app)


@pytest.fixture
def sample_pdf():
    """Create a one-page PDF with a text layer."""
    return BytesIO(samples.text_pdf())


@pytest.fixture
def sample_text():
    """Create a text file for testing."""
    return BytesIO(b"Hello, World!")


class TestIngestEndpoint:
    """Tests for POST /api/v1/ingest."""

    def test_ingest_no_files_returns_422(self, client):
        """Test that uploading no files returns 422 (validation error)."""
        response = client.post("/api/v1/ingest", files=[])

        # FastAPI returns 422 Unprocessable Entity for validation errors
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_ingest_single_file_success(self, client, sample_pdf):
        """Test successful single file upload."""
        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
            )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert "batch_id" in data
        assert data["total_files"] == 1
        assert len(data["jobs"]) == 1
        assert data["jobs"][0]["filename"] == "test.pdf"
        assert data["jobs"][0]["status"] == "stored"
        # Verify routing info is included
        assert "classification" in data["jobs"][0]
        assert "pipeline" in data["jobs"][0]

    def test_ingest_multiple_files_success(self, client):
        """Test successful multiple file upload."""
        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.side_effect = ["application/pdf", "text/plain"]

            files = [
                ("files", ("doc1.pdf", BytesIO(samples.text_pdf()), "application/pdf")),
                ("files", ("doc2.txt", BytesIO(b"text content"), "text/plain")),
            ]

            response = client.post("/api/v1/ingest", files=files)

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["total_files"] == 2
        assert len(data["jobs"]) == 2

    def test_ingest_with_priority(self, client, sample_pdf):
        """Test upload with priority parameter."""
        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
                data={"priority": "high"},
            )

        assert response.status_code == status.HTTP_201_CREATED

    def test_ingest_without_legacy_field_succeeds(self, client, sample_pdf):
        """Upload with no vector store field works (field no longer exists)."""
        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
            )

        assert response.status_code == status.HTTP_201_CREATED

    def test_ingest_ignores_legacy_target_vector_store(self, client, sample_pdf):
        """A legacy target_vector_store form value is ignored, not stored or echoed."""
        with (
            patch("rag_processor.api.ingest.detect_mime_type") as mock_detect,
            patch("rag_processor.api.ingest.Batch", wraps=Batch) as mock_batch,
        ):
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
                data={"target_vector_store": "qdrant-prod"},
            )

        assert response.status_code == status.HTTP_201_CREATED
        assert "target_vector_store" not in response.text
        assert "qdrant-prod" not in response.text
        assert "target_vector_store" not in mock_batch.call_args.kwargs

    def test_ingest_invalid_mime_type_rejected(self, client):
        """Test that files with invalid MIME types are rejected."""
        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.return_value = "application/x-executable"

            response = client.post(
                "/api/v1/ingest",
                files=[
                    (
                        "files",
                        ("bad.exe", BytesIO(b"MZ..."), "application/octet-stream"),
                    )
                ],
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "not allowed" in str(data["detail"]).lower()

    def test_ingest_empty_file_rejected(self, client):
        """Test that empty files are rejected."""
        response = client.post(
            "/api/v1/ingest",
            files=[("files", ("empty.txt", BytesIO(b""), "text/plain"))],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestAwkwardFilenames:
    """Tests for filenames that must not reach the file system."""

    def test_path_traversal_stays_in_upload_dir(self, client, temp_upload_dir):
        """The name is kept for display, but is not used to store the file."""
        from pathlib import Path

        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.return_value = "text/plain"

            response = client.post(
                "/api/v1/ingest",
                files=[
                    ("files", ("../../../etc/passwd", BytesIO(b"test"), "text/plain"))
                ],
            )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        # The original filename is preserved for user reference
        assert data["jobs"][0]["filename"] == "../../../etc/passwd"

        # The file itself is stored under its job ID, inside the batch directory
        batch_dir = Path(temp_upload_dir) / data["batch_id"]
        assert [p.name for p in batch_dir.iterdir()] == [
            f"{data['jobs'][0]['job_id']}.txt"
        ]

    def test_special_characters(self, client):
        """Test that special characters are handled."""
        with patch("rag_processor.api.ingest.detect_mime_type") as mock_detect:
            mock_detect.return_value = "text/plain"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("file<>:name.txt", BytesIO(b"test"), "text/plain"))],
            )

        assert response.status_code == status.HTTP_201_CREATED


class TestIngestEnqueue:
    """Tests for the persist+enqueue wiring gated by settings.enqueue_enabled."""

    def test_enqueue_called_when_enabled(
        self, client, sample_pdf, mock_ingest_settings
    ):
        """When enqueue is enabled, the batch and its jobs are enqueued."""
        mock_ingest_settings.enqueue_enabled = True

        with (
            patch("rag_processor.api.ingest.detect_mime_type") as mock_detect,
            patch("rag_processor.api.ingest.enqueue_batch_jobs") as mock_enqueue,
        ):
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
            )

        assert response.status_code == status.HTTP_201_CREATED
        body = response.json()
        assert body["tracked"] is True
        assert [body["status"], body["jobs"][0]["status"]] == ["queued", "queued"]
        mock_enqueue.assert_called_once()
        # First positional arg is the batch, second is the list of jobs.
        batch_arg, jobs_arg = mock_enqueue.call_args[0]
        assert batch_arg.total_files == 1
        assert len(jobs_arg) == 1

    def test_enqueue_not_called_when_disabled(
        self, client, sample_pdf, mock_ingest_settings
    ):
        """When enqueue is disabled (default), no enqueue is attempted.

        Nothing will process the files, so the response must not call them queued.
        """
        mock_ingest_settings.enqueue_enabled = False

        with (
            patch("rag_processor.api.ingest.detect_mime_type") as mock_detect,
            patch("rag_processor.api.ingest.enqueue_batch_jobs") as mock_enqueue,
        ):
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
            )

        assert response.status_code == status.HTTP_201_CREATED
        body = response.json()
        assert body["tracked"] is False
        assert [body["status"], body["jobs"][0]["status"]] == ["stored", "stored"]
        mock_enqueue.assert_not_called()

    def test_enqueue_failure_returns_503_and_rolls_back(
        self, client, sample_pdf, mock_ingest_settings, temp_upload_dir
    ):
        """A Redis/RQ failure rolls back uploads and returns 503."""
        from pathlib import Path

        mock_ingest_settings.enqueue_enabled = True

        with (
            patch("rag_processor.api.ingest.detect_mime_type") as mock_detect,
            patch(
                "rag_processor.api.ingest.enqueue_batch_jobs",
                side_effect=ConnectionError("redis down"),
            ),
        ):
            mock_detect.return_value = "application/pdf"

            response = client.post(
                "/api/v1/ingest",
                files=[("files", ("test.pdf", sample_pdf, "application/pdf"))],
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        # Upload directory for the batch must have been cleaned up on rollback.
        batch_dirs = [p for p in Path(temp_upload_dir).iterdir() if p.is_dir()]
        assert batch_dirs == []
        # So the message must not say that the upload was taken
        detail = response.json()["detail"]
        assert "accepted" not in detail
        assert "the files were not kept" in detail
        assert "again" in detail


class TestIngestHealth:
    """Tests for ingest health endpoint."""

    def test_ingest_health_returns_status(self, client, temp_upload_dir):
        """Test ingest health endpoint returns status."""
        with patch("rag_processor.api.ingest.settings") as mock:
            mock.upload_dir = temp_upload_dir

            response = client.get("/api/v1/ingest/health")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] == "healthy"
        assert "upload_dir" in data
