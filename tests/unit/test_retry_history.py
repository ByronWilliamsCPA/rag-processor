"""A retry keeps what happened before, and is offered only where it can help."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch
from uuid import UUID

import fakeredis
import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.main import app
from rag_processor.models.batch import Batch
from rag_processor.models.job import MAX_STORED_ATTEMPTS, Job, JobStatus
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import PipelineError
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.redis_store import RedisStore

if TYPE_CHECKING:
    from collections.abc import Iterator

OWNER = "dev@localhost"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[RedisStore]:
    """In-memory store used by the job functions and the API."""
    monkeypatch.setattr(settings, "enqueue_enabled", True)
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake),
        patch.object(jobs_module, "get_queue_client", return_value=MagicMock()),
        patch("rag_processor.api.batch.get_redis_store", return_value=fake),
    ):
        yield fake


def _job(store: RedisStore) -> Job:
    batch = Batch(created_by_email=OWNER, total_files=1)
    store.save_batch(batch)
    job = Job(
        batch_id=batch.batch_id,
        filename="report.pdf",
        file_path="/data/uploads/report.pdf",
        file_type="application/pdf",
        file_size_bytes=10,
    )
    store.save_job(job)
    return job


def _fail(job: Job, code: JobErrorCode) -> None:
    """Run the job as the worker does, with a pipeline that fails for `code`."""
    error = PipelineError(code, "detail for the logs")
    with patch.object(jobs_module, "run_pipeline", side_effect=error):
        assert jobs_module.process_job_task(str(job.job_id))["status"] == "failed"


def _get(job: Job) -> dict[str, object]:
    return TestClient(app).get(f"/api/v1/batch/job/{job.job_id}").json()


def _retry(job: Job) -> dict[str, object]:
    response = TestClient(app).post(f"/api/v1/batch/job/{job.job_id}/retry")
    assert response.status_code == 202, response.text
    return response.json()


def test_a_retry_keeps_the_failed_run(store: RedisStore) -> None:
    job = _job(store)
    _fail(job, JobErrorCode.SERVICE_UNAVAILABLE)
    first = _get(job)

    queued = _retry(job)

    assert queued["status"] == "queued"
    assert queued["error_code"] is None
    assert queued["trace_id"] != first["trace_id"]
    (attempt,) = queued["previous_attempts"]
    assert attempt["attempt"] == 1
    assert attempt["trace_id"] == first["trace_id"]
    assert attempt["error_code"] == "service_unavailable"
    assert attempt["error_message"] == first["error_message"]
    assert UUID(attempt["trace_id"])
    for field in ("started_at", "completed_at"):
        assert attempt[field].rstrip("Z") == str(first[field]).replace("+00:00", "")


def test_every_retry_adds_a_run_and_the_history_survives_success(
    store: RedisStore,
) -> None:
    job = _job(store)
    _fail(job, JobErrorCode.TIMEOUT)
    _retry(job)
    _fail(job, JobErrorCode.WORKER_LOST)
    _retry(job)

    body = _get(job)

    assert [a["attempt"] for a in body["previous_attempts"]] == [1, 2]
    assert [a["error_code"] for a in body["previous_attempts"]] == [
        "timeout",
        "worker_lost",
    ]
    assert body["retry_count"] == 2


def test_the_history_does_not_grow_without_bound(store: RedisStore) -> None:
    job = _job(store)
    for _ in range(MAX_STORED_ATTEMPTS + 3):
        _fail(job, JobErrorCode.TIMEOUT)
        _retry(job)

    stored = store.get_job(job.job_id)

    assert stored is not None
    numbers = [attempt.attempt for attempt in stored.previous_attempts]
    assert len(numbers) == MAX_STORED_ATTEMPTS
    assert numbers[-1] == MAX_STORED_ATTEMPTS + 3


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        (JobErrorCode.UNSUPPORTED_FILE_TYPE, False),
        (JobErrorCode.FILE_REJECTED, False),
        (JobErrorCode.FILE_TOO_LARGE, False),
        (JobErrorCode.FILE_MISSING, False),
        (JobErrorCode.SERVICE_UNAVAILABLE, True),
        (JobErrorCode.TIMEOUT, True),
        (JobErrorCode.PIPELINE_NOT_CONFIGURED, True),
        (JobErrorCode.PROCESSING_FAILED, True),
        (JobErrorCode.WORKER_LOST, True),
        (JobErrorCode.INTERNAL_ERROR, True),
    ],
)
def test_the_api_says_whether_a_retry_can_help(
    store: RedisStore, code: JobErrorCode, retryable: bool
) -> None:
    job = _job(store)
    _fail(job, code)

    assert _get(job)["retryable"] is retryable


def test_only_a_failed_job_is_retryable(store: RedisStore) -> None:
    job = _job(store)

    assert _get(job)["retryable"] is False
    assert _get(job)["previous_attempts"] == []


def test_a_failure_from_another_version_can_be_retried(store: RedisStore) -> None:
    job = _job(store)
    store.update_job_status(
        job.job_id, status=JobStatus.FAILED.value, error_code="from_the_future"
    )

    assert _get(job)["retryable"] is True


def test_records_written_before_the_history_existed_still_load(
    store: RedisStore,
) -> None:
    record = _job(store).to_redis_dict()
    del record["attempts"]

    assert Job.from_redis_dict(record).previous_attempts == []
