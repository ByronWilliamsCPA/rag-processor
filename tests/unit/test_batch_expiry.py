"""A batch's records expire together, and missing ones are never "completed"."""

from __future__ import annotations

import io
import json
import zipfile
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import fakeredis
import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.main import app
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.redis_store import RedisStore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

OWNER = "dev@localhost"
# What a record that is about to expire has left.
ALMOST_EXPIRED = 100


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[RedisStore]:
    """In-memory store used by the job functions and the API."""
    monkeypatch.setattr(settings, "enqueue_enabled", True)
    monkeypatch.setattr(settings, "result_dir", str(tmp_path))
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake),
        patch.object(jobs_module, "get_queue_client", return_value=MagicMock()),
        patch("rag_processor.api.batch.get_redis_store", return_value=fake),
    ):
        yield fake


def _new_batch(*statuses: JobStatus) -> tuple[Batch, list[Job]]:
    """Build a batch with one job per given status."""
    batch = Batch(created_by_email=OWNER, total_files=len(statuses))
    jobs = [
        Job(
            batch_id=batch.batch_id,
            filename=f"file-{number}.pdf",
            file_path=f"/data/uploads/file-{number}.pdf",
            file_type="application/pdf",
            file_size_bytes=10,
            status=status,
            error_code="timeout" if status is JobStatus.FAILED else None,
            result_path="run/result" if status is JobStatus.COMPLETED else None,
        )
        for number, status in enumerate(statuses)
    ]
    return batch, jobs


def _save_batch(store: RedisStore, *statuses: JobStatus) -> tuple[Batch, list[Job]]:
    """Store a batch job by job, counted as the worker would."""
    batch, jobs = _new_batch(*statuses)
    store.save_batch(batch)
    for job in jobs:
        store.save_job(job)
    store.refresh_batch_progress(batch.batch_id)
    return batch, jobs


def _expire(store: RedisStore, job: Job) -> None:
    """Do what Redis does once a job record's retention has passed."""
    store._redis.delete(f"job:{job.job_id}")


def _age_all_records(store: RedisStore) -> None:
    for key in list(store._redis.scan_iter()):
        store._redis.expire(key, ALMOST_EXPIRED)


WRITES: list[Any] = [
    pytest.param(lambda s, b, _j: s.save_batch(b), id="save_batch"),
    pytest.param(lambda s, _b, j: s.save_job(j[0]), id="save_job"),
    pytest.param(
        lambda s, b, _j: s.update_batch_status(b.batch_id, status="processing"),
        id="update_batch_status",
    ),
    pytest.param(
        lambda s, b, _j: s.refresh_batch_progress(b.batch_id),
        id="refresh_batch_progress",
    ),
    # What a worker does when it claims or finishes a long job
    pytest.param(
        lambda s, _b, j: s.update_job_status(j[2].job_id, status="processing"),
        id="update_job_status",
    ),
    pytest.param(
        lambda s, _b, j: s.requeue_failed_job(j[1].job_id, uuid4()),
        id="requeue_failed_job",
    ),
]


@pytest.mark.parametrize("write", WRITES)
def test_every_write_renews_all_records_of_a_batch(
    store: RedisStore, write: Callable[[RedisStore, Batch, list[Job]], object]
) -> None:
    batch, jobs = _save_batch(
        store, JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.QUEUED
    )
    _age_all_records(store)

    write(store, batch, jobs)

    keys = [
        f"batch:{batch.batch_id}",
        f"batch_jobs:{batch.batch_id}",
        f"user_batches:{OWNER}",
        *(f"job:{job.job_id}" for job in jobs),
    ]
    ttls = {key: store._redis.ttl(key) for key in keys}
    assert min(ttls.values()) > ALMOST_EXPIRED, ttls


def test_a_created_batch_has_one_expiry_for_everything(store: RedisStore) -> None:
    batch, jobs = _new_batch(JobStatus.QUEUED, JobStatus.QUEUED, JobStatus.QUEUED)

    store.create_batch(batch, jobs)

    ttls = {key: store._redis.pttl(key) for key in store._redis.scan_iter()}
    assert len(ttls) == 3 + len(jobs)  # batch, job list, user's list, the jobs
    assert max(ttls.values()) - min(ttls.values()) <= 5, ttls
    assert min(ttls.values()) > 1000 * ALMOST_EXPIRED, ttls


def test_retention_turned_off_creates_records_without_expiry(
    store: RedisStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "job_retention_days", 0)
    batch, jobs = _new_batch(JobStatus.QUEUED, JobStatus.FAILED)

    store.create_batch(batch, jobs)
    store.refresh_batch_progress(batch.batch_id)

    assert {store._redis.ttl(key) for key in store._redis.scan_iter()} == {-1}


def test_retention_turned_off_sets_no_expiry(
    store: RedisStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "job_retention_days", 0)

    _, (job,) = _save_batch(store, JobStatus.FAILED)
    store.requeue_failed_job(job.job_id, uuid4())

    assert {store._redis.ttl(key) for key in store._redis.scan_iter()} == {-1}


def test_a_recount_with_a_missing_record_is_not_completed(store: RedisStore) -> None:
    batch, (_, gone) = _save_batch(store, JobStatus.COMPLETED, JobStatus.COMPLETED)
    _expire(store, gone)

    progress = store.refresh_batch_progress(batch.batch_id)

    assert progress is not None
    assert progress.status is BatchStatus.PARTIAL
    assert (progress.completed, progress.failed, progress.total) == (1, 1, 2)


def test_a_batch_with_no_records_left_has_failed(store: RedisStore) -> None:
    batch, (job,) = _save_batch(store, JobStatus.COMPLETED)
    _expire(store, job)

    progress = store.refresh_batch_progress(batch.batch_id)

    assert progress is not None
    assert progress.status is BatchStatus.FAILED


def test_a_retry_after_other_records_expired_does_not_complete_the_batch(
    store: RedisStore,
) -> None:
    batch, (first, second, failed) = _save_batch(
        store, JobStatus.COMPLETED, JobStatus.COMPLETED, JobStatus.FAILED
    )
    _expire(store, first)
    _expire(store, second)
    client = TestClient(app)

    assert client.post(f"/api/v1/batch/job/{failed.job_id}/retry").status_code == 202
    with patch.object(
        jobs_module, "run_pipeline", return_value=PipelineResult("trace/results")
    ):
        jobs_module.process_job_task(str(failed.job_id))

    body = client.get(f"/api/v1/batch/{batch.batch_id}").json()
    assert body["status"] == "partial"
    assert (body["total_files"], body["completed_files"], body["failed_files"]) == (
        3,
        1,
        2,
    )


def test_a_completed_batch_is_not_reported_completed_once_a_record_is_gone(
    store: RedisStore, tmp_path: Path
) -> None:
    """Records written before they expired together can still go one by one."""
    batch, (kept, gone) = _save_batch(store, JobStatus.COMPLETED, JobStatus.COMPLETED)
    (tmp_path / "run" / "result").mkdir(parents=True)
    (tmp_path / "run" / "result" / "result.json").write_text("{}")
    client = TestClient(app)
    assert client.get(f"/api/v1/batch/{batch.batch_id}").json()["status"] == "completed"

    _expire(store, gone)

    detail = client.get(f"/api/v1/batch/{batch.batch_id}").json()
    assert detail["status"] == "partial"
    assert [job["job_id"] for job in detail["jobs"]] == [str(kept.job_id)]
    assert (detail["completed_files"], detail["failed_files"]) == (1, 1)
    (listed,) = client.get("/api/v1/batch").json()["batches"]
    assert listed["status"] == "partial"
    completed = client.get("/api/v1/batch", params={"status": "completed"}).json()
    assert completed["batches"] == []
    archive = client.get(f"/api/v1/batch/{batch.batch_id}/results").content
    with zipfile.ZipFile(io.BytesIO(archive)) as contents:
        assert json.loads(contents.read("metadata.json"))["status"] == "partial"
