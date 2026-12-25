"""A result that is missing something must say so.

Prepare-Doc reads only the first pages of a long PDF and reports how many it left
out in `pages_truncated`. Such a job has a result worth downloading, but the user
must be told in the API, and the stored result must say it too.
"""

from __future__ import annotations

import json
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import PipelineConfig, PipelineConfiguration
from rag_processor.main import app
from rag_processor.models.batch import Batch
from rag_processor.models.job import Job, JobStatus, Pipeline
from rag_processor.models.job_warnings import load_warnings
from rag_processor.pipelines import run_pipeline
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.redis_store import RedisStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

OWNER = "dev@localhost"


def _doc_response(**result: Any) -> httpx.Response:
    return httpx.Response(200, json={"status": "completed", "result": result})


@pytest.fixture(autouse=True)
def _service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Configure Prepare-Doc and a result directory."""
    monkeypatch.setattr(settings, "result_dir", str(tmp_path / "results"))
    doc = PipelineConfig(name="Prepare-Doc", url="http://doc")
    config = PipelineConfiguration(
        pipelines={Pipeline.OCR: doc, Pipeline.DOC_PROCESSING: doc}
    )
    with patch(
        "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
    ):
        yield


@pytest.fixture
def store() -> Iterator[RedisStore]:
    """In-memory store used by the job functions and the API."""
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake),
        patch("rag_processor.api.batch.get_redis_store", return_value=fake),
    ):
        yield fake


def _queued_job(store: RedisStore, tmp_path: Path) -> tuple[Batch, Job]:
    source = tmp_path / "stored-upload"
    source.write_bytes(b"%PDF-1.7")
    batch = Batch(created_by_email=OWNER, total_files=1)
    store.save_batch(batch)
    job = Job(
        batch_id=batch.batch_id,
        filename="long report.pdf",
        file_path=str(source),
        file_type="application/pdf",
        file_size_bytes=8,
        routed_to=Pipeline.DOC_PROCESSING,
    )
    store.save_job(job)
    return batch, job


def _process(job: Job, response: httpx.Response) -> None:
    """Run the job as the worker does, with the service answering `response`."""
    transport = httpx.MockTransport(lambda _request: response)
    with patch.object(
        jobs_module, "run_pipeline", partial(run_pipeline, transport=transport)
    ):
        assert jobs_module.process_job_task(str(job.job_id))["status"] == "completed"


def test_missing_pages_are_stored_with_the_job(
    store: RedisStore, tmp_path: Path
) -> None:
    _, job = _queued_job(store, tmp_path)

    _process(job, _doc_response(num_pages=100, pages_truncated=30))

    stored = store.get_job(job.job_id)
    assert stored is not None
    assert stored.status is JobStatus.COMPLETED
    (warning,) = stored.warnings
    assert warning.code == "pages_truncated"
    assert warning.message == (
        "Only the first 100 of 130 pages were processed. "
        "The other 30 page(s) are not in the result."
    )
    assert (warning.pages_processed, warning.pages_missing) == (100, 30)


def test_the_stored_result_says_so_and_stays_downloadable(
    store: RedisStore, tmp_path: Path
) -> None:
    _, job = _queued_job(store, tmp_path)
    _process(job, _doc_response(num_pages=100, pages_truncated=30, document_id="d"))

    response = TestClient(app).get(f"/api/v1/batch/job/{job.job_id}/result")

    assert response.status_code == 200
    document = response.json()
    assert document["document_id"] == "d"
    (warning,) = document["gateway_warnings"]
    assert warning["code"] == "pages_truncated"
    assert warning["pages_missing"] == 30


def test_the_api_reports_missing_pages(store: RedisStore, tmp_path: Path) -> None:
    batch, job = _queued_job(store, tmp_path)
    _process(job, _doc_response(num_pages=100, pages_truncated=30))
    client = TestClient(app)

    single = client.get(f"/api/v1/batch/job/{job.job_id}").json()
    listed = client.get(f"/api/v1/batch/{batch.batch_id}").json()
    history = client.get("/api/v1/batch").json()

    for body in (single, listed["jobs"][0]):
        assert body["status"] == "completed"
        assert body["has_result"] is True
        assert [w["code"] for w in body["warnings"]] == ["pages_truncated"]
        assert "30 page(s) are not in the result" in body["warnings"][0]["message"]
    assert listed["warning_files"] == 1
    assert history["batches"][0]["warning_files"] == 1


@pytest.mark.parametrize(
    "result",
    [
        {"num_pages": 3, "pages_truncated": 0},
        {"num_pages": 3},
        {"num_pages": 3, "pages_truncated": None},
    ],
)
def test_a_complete_document_has_no_warnings(
    store: RedisStore, tmp_path: Path, result: dict[str, Any]
) -> None:
    batch, job = _queued_job(store, tmp_path)

    _process(job, _doc_response(**result))

    stored = store.get_job(job.job_id)
    assert stored is not None
    assert stored.warnings == []
    files = list((tmp_path / "results").rglob("result.json"))
    assert json.loads(files[0].read_text(encoding="utf-8")) == result
    body = TestClient(app).get(f"/api/v1/batch/{batch.batch_id}").json()
    assert body["warning_files"] == 0
    assert body["jobs"][0]["warnings"] == []


def test_missing_pages_are_reported_without_a_page_count(
    store: RedisStore, tmp_path: Path
) -> None:
    _, job = _queued_job(store, tmp_path)

    _process(job, _doc_response(pages_truncated=5))

    stored = store.get_job(job.job_id)
    assert stored is not None
    assert stored.warnings[0].message == (
        "5 page(s) at the end of the document were not processed."
    )


def test_records_written_before_warnings_existed_still_load(
    store: RedisStore, tmp_path: Path
) -> None:
    batch, job = _queued_job(store, tmp_path)
    record = job.to_redis_dict()
    del record["warnings"]
    batch_record = batch.to_redis_dict()
    del batch_record["warning_files"]

    assert Job.from_redis_dict(record).warnings == []
    assert Batch.from_redis_dict(batch_record).warning_files == 0
    assert load_warnings("") == []
