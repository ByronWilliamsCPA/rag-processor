"""Files that the service behind them would refuse are refused at upload.

Ingest accepts 100 MB per file, Prepare-Doc 50 MB and Prepare-Audio 500 MB unless
configured otherwise. A 60 MB PDF was accepted and then always failed.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import load_pipeline_config
from rag_processor.main import app
from rag_processor.models.job import Job, Pipeline
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import PipelineError, run_pipeline
from rag_processor.pipelines.runner import size_limit
from rag_processor.queue import jobs as jobs_module
from tests.unit import file_samples as samples

if TYPE_CHECKING:
    from collections.abc import Iterator

    from httpx import Response

SHIPPED = Path(__file__).parents[2] / "config" / "pipelines.yaml"
MIB = 1024 * 1024
WAV = samples.wav()


@pytest.fixture(autouse=True)
def _processing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Turn processing on, with the shipped pipeline settings."""
    for name in ("PREPARE_DOC_MAX_FILE_SIZE_MB", "PREPARE_AUDIO_MAX_FILE_SIZE_MB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "enqueue_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    config = load_pipeline_config(SHIPPED)
    with (
        patch(
            "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
        ),
        patch("rag_processor.api.ingest.enqueue_batch_jobs", MagicMock()),
    ):
        yield


def _upload(*files: tuple[str, bytes, str]) -> Response:
    return TestClient(app).post(
        "/api/v1/ingest", files=[("files", file) for file in files]
    )


def _pdf(megabytes: float) -> tuple[str, bytes, str]:
    """Return a one-page text PDF of the given size.

    The bulk is a stream object that no page refers to, so the PDF is read as
    quickly as a small one. The offsets in the table are kept right.
    """
    content = samples.pdf_text("The quick brown fox jumps over the lazy dog.")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R"
            b" /Resources << /Font << /F1 4 0 R >> >> >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)),
    ]

    def build(padding: int) -> bytes:
        stream = b"<< /Length %d >>\nstream\n%s\nendstream" % (padding, b"x" * padding)
        body = b"%PDF-1.4\n"
        offsets: list[int] = []
        for number, obj in enumerate([*objects, stream], start=1):
            offsets.append(len(body))
            body += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
        table = len(body)
        body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1)
        body += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        return body + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (
            len(offsets) + 1,
            table,
        )

    size = int(megabytes * MIB)
    # The numbers in the file grow by a few digits with the padding.
    padding = size - len(build(0))
    padding += size - len(build(padding))
    result = build(padding)
    assert len(result) == size
    return ("big.pdf", result, "application/pdf")


def _limits() -> dict[str, object]:
    return TestClient(app).get("/api/v1/ingest/limits").json()


def test_shipped_limits_are_those_of_the_services() -> None:
    pipelines = load_pipeline_config(SHIPPED).pipelines

    assert pipelines[Pipeline.OCR].max_file_size_mb == 50
    assert pipelines[Pipeline.DOC_PROCESSING].max_file_size_mb == 50
    assert pipelines[Pipeline.TRANSCRIPTION].max_file_size_mb == 500


def test_document_over_the_service_limit_is_refused_with_the_limit() -> None:
    response = _upload(_pdf(50.2))

    assert response.status_code == 413
    assert response.json()["detail"]["errors"] == [
        (
            "big.pdf: This file is 50.2 MB. PDF and image files over 50 MB cannot be "
            "processed."
        )
    ]


def test_the_other_files_of_the_upload_are_accepted() -> None:
    response = _upload(_pdf(51), ("note.wav", WAV, "audio/wav"))

    assert response.status_code == 201, response.text
    body = response.json()
    assert [job["filename"] for job in body["jobs"]] == ["note.wav"]
    (rejected,) = body["rejected"]
    assert rejected["filename"] == "big.pdf"
    assert "over 50 MB" in rejected["reason"]
    assert not list(Path(settings.upload_dir).rglob("*.pdf"))


def test_a_file_of_exactly_the_limit_is_accepted() -> None:
    assert _upload(_pdf(50)).status_code == 201


def test_recordings_have_their_own_limit() -> None:
    content = WAV + b"\0" * (60 * MIB)

    response = _upload(("long.wav", content, "audio/wav"))

    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    "name", ["note.wav", 'Zo\u00eb\'s \u97f3\u58f0 "memo".wav' * 4]
)
def test_a_recording_that_fits_is_one_that_prepare_audio_takes(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The service compares the length of the whole request with its limit, so
    # the largest recording is a little smaller than the limit itself.
    monkeypatch.setenv("PREPARE_AUDIO_MAX_FILE_SIZE_MB", "1")
    monkeypatch.setenv("PREPARE_AUDIO_URL", "http://audio")
    monkeypatch.setattr(settings, "result_dir", str(tmp_path / "results"))
    config = load_pipeline_config(SHIPPED)
    lengths: list[int] = []

    def service(request: httpx.Request) -> httpx.Response:
        lengths.append(int(request.headers["content-length"]))
        return httpx.Response(413 if lengths[-1] > MIB else 401)

    def sent(size: int) -> JobErrorCode:
        """Run a recording of this size and return how the service took it."""
        source = tmp_path / "source"
        source.write_bytes(b"\0" * size)
        job = Job(
            batch_id="00000000-0000-0000-0000-000000000000",
            filename=name,
            file_path=str(source),
            file_type="audio/wav",
            file_size_bytes=size,
            routed_to=Pipeline.TRANSCRIPTION,
        )
        with pytest.raises(PipelineError) as caught:
            run_pipeline(job, transport=httpx.MockTransport(service))
        return caught.value.code

    with patch(
        "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
    ):
        limit = size_limit(Pipeline.TRANSCRIPTION, "audio/wav", name)
        assert limit is not None
        largest = limit.max_file_bytes
        assert MIB - 2048 < largest < MIB
        assert sent(largest) is not JobErrorCode.FILE_TOO_LARGE
        assert lengths[-1] == MIB
        assert sent(largest + 1) is JobErrorCode.FILE_TOO_LARGE

        fits = (name, WAV + b"\0" * (largest - len(WAV)), "audio/wav")
        assert _upload(fits).status_code == 201
        refused = _upload((name, fits[1] + b"\0", "audio/wav"))
        assert refused.status_code == 413
        (error,) = refused.json()["detail"]["errors"]
        assert "Audio and video files must be smaller than 1 MB" in error


def test_the_limit_follows_the_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PREPARE_DOC_MAX_FILE_SIZE_MB", "80")
    config = load_pipeline_config(SHIPPED)

    with patch(
        "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
    ):
        assert _upload(_pdf(60)).status_code == 201
        assert _upload(_pdf(81)).status_code == 413
        type_limits = _limits()["type_limits"]

    assert [limit["max_file_size_mb"] for limit in type_limits] == [80]


def test_nothing_is_refused_when_files_are_only_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "enqueue_enabled", False)

    assert _upload(_pdf(51)).status_code == 201
    assert _limits()["type_limits"] == []


def test_limits_are_reported_for_the_client() -> None:
    body = _limits()

    assert body["max_file_size_mb"] == 100
    assert body["max_files_per_upload"] == 100
    assert body["max_upload_total_mb"] == 500
    # Recordings may be 500 MB there, so only the upload's own limit applies.
    (documents,) = body["type_limits"]
    assert documents["label"] == "PDF and image files"
    assert documents["max_file_size_mb"] == 50
    assert {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"} <= set(
        documents["extensions"]
    )
    assert ".wav" not in documents["extensions"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            400,
            json={"status": "failed", "error": {"error": "file_too_large"}},
        ),
        httpx.Response(413, json={"detail": "File too large"}),
    ],
    ids=["prepare-doc", "prepare-audio"],
)
def test_a_service_that_finds_it_too_large_says_so(
    response: httpx.Response, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "result_dir", str(tmp_path / "results"))
    source = tmp_path / "source"
    source.write_bytes(b"x")
    job = Job(
        batch_id="00000000-0000-0000-0000-000000000000",
        filename="a.pdf",
        file_path=str(source),
        file_type="application/pdf",
        file_size_bytes=1,
        routed_to=Pipeline.OCR,
    )
    monkeypatch.setenv("PREPARE_DOC_URL", "http://doc")
    config = load_pipeline_config(SHIPPED)

    with (
        patch(
            "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
        ),
        pytest.raises(PipelineError) as caught,
    ):
        run_pipeline(job, transport=httpx.MockTransport(lambda _r: response))

    assert caught.value.code is JobErrorCode.FILE_TOO_LARGE
    assert jobs_module.describe_job_error(caught.value.code).message == (
        "The file is larger than the processing service accepts."
    )
