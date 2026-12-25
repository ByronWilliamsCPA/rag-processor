"""Tests for how a job moves from queued to finished.

Covers the guarantees the status page relies on: a batch always reaches a final
status, every change is announced, and nothing stays in `processing` forever.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import fakeredis
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from rq.timeouts import JobTimeoutException

from rag_processor.core.config import settings
from rag_processor.main import app
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
from rag_processor.models.job_errors import (
    JobErrorCode,
    describe_job_error,
    suggested_action_for,
)
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.redis_store import (
    ACTIVE_JOBS_KEY,
    BatchProgress,
    RedisStore,
    batch_events_key,
    batch_sequence_key,
)
from rag_processor.queue.sweeper import StaleJobSweeper
from tests.unit.round_trips import round_trips

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RedisStore]:
    """In-memory store that the job functions use, with a pipeline that succeeds."""
    monkeypatch.setattr(settings, "result_dir", str(tmp_path))
    fake_store = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake_store),
        patch.object(
            jobs_module, "run_pipeline", return_value=PipelineResult("trace/results")
        ),
    ):
        yield fake_store


def _save_batch(store: RedisStore, *statuses: JobStatus) -> tuple[Batch, list[Job]]:
    """Store a batch with one job per given status."""
    batch = Batch(created_by_email="a@b.c", total_files=len(statuses))
    store.save_batch(batch)
    jobs = [
        Job(
            batch_id=batch.batch_id,
            filename=f"file-{i}.pdf",
            file_path=f"/data/uploads/file-{i}.pdf",
            file_type="application/pdf",
            file_size_bytes=10,
            status=status,
        )
        for i, status in enumerate(statuses)
    ]
    for job in jobs:
        store.save_job(job)
    return batch, jobs


def _events(event_redis: fakeredis.FakeRedis, batch: Batch) -> list[dict[str, Any]]:
    """Return the batch's published events, oldest first."""
    raw = event_redis.lrange(batch_events_key(batch.batch_id), 0, -1)
    return [json.loads(item) for item in reversed(raw)]


class TestBatchProgressRace:
    """Two workers finishing together must not leave the batch unfinished."""

    def test_late_recount_does_not_overwrite_final_status(
        self, store: RedisStore
    ) -> None:
        """Worker 2 finishes completely before any one step of worker 1's recount."""
        for step in range(1, 100):
            batch, (_, second) = _save_batch(
                store, JobStatus.COMPLETED, JobStatus.PROCESSING
            )
            others: list[BatchProgress | None] = []

            def finish_second_job(
                number: int,
                step: int = step,
                batch: Batch = batch,
                second: Job = second,
                others: list[BatchProgress | None] = others,
            ) -> None:
                if number == step:
                    store.update_job_status(second.job_id, status="completed")
                    others.append(store.refresh_batch_progress(batch.batch_id))

            with round_trips(finish_second_job):
                mine = store.refresh_batch_progress(batch.batch_id)

            if not others:  # The recount has fewer steps than this
                break
            stored = store.get_batch(batch.batch_id)
            assert stored is not None
            assert (stored.status, stored.completed_files) == (
                BatchStatus.COMPLETED,
                2,
            ), f"interrupted before step {step}"
            (other,) = others
            assert mine is not None
            assert other is not None
            assert [mine.just_finished, other.just_finished].count(True) == 1
        assert step > 1

    def test_a_job_added_while_recounting_is_counted(self, store: RedisStore) -> None:
        batch, (job,) = _save_batch(store, JobStatus.COMPLETED)
        added = job.model_copy(update={"job_id": uuid4(), "status": JobStatus.FAILED})

        def add_job(number: int) -> None:
            if number == 2:  # After the job list was read
                store.save_job(added)

        with round_trips(add_job):
            progress = store.refresh_batch_progress(batch.batch_id)

        assert progress is not None
        assert (progress.status, progress.total) == (BatchStatus.PARTIAL, 2)

    def test_a_batch_deleted_while_recounting_is_not_recreated(
        self, store: RedisStore
    ) -> None:
        batch, _ = _save_batch(store, JobStatus.COMPLETED)

        def delete(number: int) -> None:
            if number == 2:
                store.delete_batch(batch.batch_id)

        with round_trips(delete):
            assert store.refresh_batch_progress(batch.batch_id) is None

        assert store._redis.keys() == []

    def test_only_the_finishing_recount_reports_just_finished(
        self, store: RedisStore
    ) -> None:
        batch, _ = _save_batch(store, JobStatus.COMPLETED)

        first = store.refresh_batch_progress(batch.batch_id)
        second = store.refresh_batch_progress(batch.batch_id)

        assert first is not None
        assert first.just_finished
        assert second is not None
        assert not second.just_finished

    def test_unknown_batch_is_not_created(self, store: RedisStore) -> None:
        assert store.refresh_batch_progress("missing") is None
        assert store.get_batch("missing") is None


class TestJobStatusCompareAndSet:
    """Status writes apply only from the state the caller expects."""

    def test_rejects_unexpected_state(self, store: RedisStore) -> None:
        _, (job,) = _save_batch(store, JobStatus.FAILED)

        updated = store.update_job_status(
            job.job_id, status="completed", expected_status=(JobStatus.PROCESSING,)
        )

        assert not updated
        stored = store.get_job(job.job_id)
        assert stored is not None
        assert stored.status is JobStatus.FAILED

    def test_never_recreates_a_deleted_job(self, store: RedisStore) -> None:
        batch, (job,) = _save_batch(store, JobStatus.PROCESSING)
        store.delete_batch(batch.batch_id)

        assert not store.update_job_status(job.job_id, status="completed")
        assert store._redis.exists(f"job:{job.job_id}") == 0


class TestRetention:
    """Records expire, so Redis does not grow without bound."""

    def test_every_key_expires(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, (job,) = _save_batch(store, JobStatus.QUEUED)
        jobs_module.process_job_task(str(job.job_id))

        week = 7 * 24 * 3600
        for key in (
            f"batch:{batch.batch_id}",
            f"batch_jobs:{batch.batch_id}",
            f"job:{job.job_id}",
        ):
            assert 0 < store._redis.ttl(key) <= week, key
        assert 0 < event_redis.ttl(batch_events_key(batch.batch_id)) <= week
        assert 0 < event_redis.ttl(batch_sequence_key(batch.batch_id)) <= week

    def test_deleting_a_batch_removes_the_event_keys(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, (job,) = _save_batch(store, JobStatus.QUEUED)
        jobs_module.process_job_task(str(job.job_id))

        # The store and the publisher use separate fake servers in this test.
        with patch.object(store, "_redis", event_redis):
            store.delete_batch(batch.batch_id)

        assert not event_redis.exists(
            batch_events_key(batch.batch_id), batch_sequence_key(batch.batch_id)
        )

    def test_zero_days_keeps_records_forever(
        self, store: RedisStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "job_retention_days", 0)

        batch, _ = _save_batch(store, JobStatus.QUEUED)

        assert store._redis.ttl(f"batch:{batch.batch_id}") == -1


class TestEvents:
    """Every status change is announced once, after it was stored."""

    def test_enqueue_announces_batch_and_jobs(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch = Batch(created_by_email="a@b.c", total_files=1)
        job = Job(
            batch_id=batch.batch_id,
            filename="a.pdf",
            file_path="/x",
            file_type="application/pdf",
            file_size_bytes=1,
        )
        with patch.object(jobs_module, "get_queue_client", return_value=MagicMock()):
            jobs_module.enqueue_batch_jobs(batch, [job])

        events = _events(event_redis, batch)
        assert [e["event_type"] for e in events] == ["batch_created", "job_queued"]
        assert events[1]["job_id"] == str(job.job_id)
        assert store.get_job(job.job_id) is not None

    def test_successful_job(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, (job,) = _save_batch(store, JobStatus.QUEUED)

        jobs_module.process_job_task(str(job.job_id))

        events = _events(event_redis, batch)
        assert [e["event_type"] for e in events] == [
            "job_processing",
            "job_completed",
            "batch_completed",
        ]
        assert events[-1]["data"] == {
            "completed_files": 1,
            "failed_files": 0,
            "total_files": 1,
        }

    def test_partly_failed_batch(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, (_, job) = _save_batch(store, JobStatus.COMPLETED, JobStatus.QUEUED)

        with patch.object(jobs_module, "run_pipeline", side_effect=OSError("disk")):
            jobs_module.process_job_task(str(job.job_id))

        failed, finished = _events(event_redis, batch)[-2:]
        assert failed["event_type"] == "job_failed"
        assert failed["data"]["error_code"] == "internal_error"
        assert "disk" not in failed["message"]
        assert finished["event_type"] == "batch_completed"
        assert finished["status"] == "partial"

    def test_fully_failed_batch(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, (job,) = _save_batch(store, JobStatus.QUEUED)

        with patch.object(jobs_module, "run_pipeline", side_effect=OSError("disk")):
            jobs_module.process_job_task(str(job.job_id))

        assert _events(event_redis, batch)[-1]["event_type"] == "batch_failed"

    def test_job_completes_when_publishing_fails(self, store: RedisStore) -> None:
        _, (job,) = _save_batch(store, JobStatus.QUEUED)

        with patch.object(
            jobs_module, "publish_event", side_effect=RedisConnectionError("down")
        ):
            result = jobs_module.process_job_task(str(job.job_id))

        assert result["status"] == "completed"


class TestClaim:
    """A job runs at most once at a time."""

    @pytest.mark.parametrize(
        "status", [JobStatus.PROCESSING, JobStatus.COMPLETED, JobStatus.FAILED]
    )
    def test_job_that_is_not_queued_is_skipped(
        self, store: RedisStore, status: JobStatus
    ) -> None:
        _, (job,) = _save_batch(store, status)

        with patch.object(jobs_module, "run_pipeline") as run:
            result = jobs_module.process_job_task(str(job.job_id))

        assert result["status"] == "skipped"
        run.assert_not_called()

    def test_result_is_ignored_after_job_was_failed(
        self, store: RedisStore, tmp_path: Path
    ) -> None:
        _, (job,) = _save_batch(store, JobStatus.QUEUED)

        results = tmp_path / "trace" / "results"

        def swept_while_running(_job: Job) -> PipelineResult:
            results.mkdir(parents=True)
            store.update_job_status(job.job_id, status="failed")
            return PipelineResult("trace/results")

        with patch.object(jobs_module, "run_pipeline", swept_while_running):
            result = jobs_module.process_job_task(str(job.job_id))

        assert result["status"] == "skipped"
        stored = store.get_job(job.job_id)
        assert stored is not None
        assert stored.status is JobStatus.FAILED
        assert not results.exists()

    def test_timeout_has_its_own_code(self, store: RedisStore) -> None:
        _, (job,) = _save_batch(store, JobStatus.QUEUED)

        with patch.object(
            jobs_module, "run_pipeline", side_effect=JobTimeoutException("600s")
        ):
            jobs_module.process_job_task(str(job.job_id))

        stored = store.get_job(job.job_id)
        assert stored is not None
        assert stored.error_code == "timeout"
        assert stored.completed_at is not None


class TestStaleJobs:
    """A job whose worker died is failed instead of running forever."""

    def _kill_worker_during(self, store: RedisStore, job: Job) -> None:
        # SystemExit is not an Exception, so nothing in the task handles it,
        # just as nothing runs after a real kill.
        with (
            patch.object(jobs_module, "run_pipeline", side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            jobs_module.process_job_task(str(job.job_id))
        assert store._redis.zscore(ACTIVE_JOBS_KEY, str(job.job_id)) is not None

    def test_lost_job_is_failed_after_its_deadline(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, (job,) = _save_batch(store, JobStatus.QUEUED)
        self._kill_worker_during(store, job)

        assert jobs_module.fail_stale_jobs() == 0, "deadline has not passed"
        limit = jobs_module._job_timeout(job) + jobs_module.LOST_JOB_GRACE_SECONDS
        later = time.time() + limit + 1
        with patch.object(jobs_module.time, "time", return_value=later):
            assert jobs_module.fail_stale_jobs() == 1
            assert jobs_module.fail_stale_jobs() == 0, "already handled"

        stored = store.get_job(job.job_id)
        assert stored is not None
        assert stored.status is JobStatus.FAILED
        assert stored.error_code == "worker_lost"
        stored_batch = store.get_batch(batch.batch_id)
        assert stored_batch is not None
        assert stored_batch.status is BatchStatus.FAILED
        assert _events(event_redis, batch)[-1]["event_type"] == "batch_failed"

    def test_finished_and_deleted_jobs_are_only_forgotten(
        self, store: RedisStore
    ) -> None:
        _, (job,) = _save_batch(store, JobStatus.COMPLETED)
        store.mark_active(job.job_id, 0)
        store.mark_active("deleted-job", 0)

        assert jobs_module.fail_stale_jobs() == 0

        stored = store.get_job(job.job_id)
        assert stored is not None
        assert stored.status is JobStatus.COMPLETED
        assert store._redis.zcard(ACTIVE_JOBS_KEY) == 0

    def test_unreadable_record_does_not_block_the_others(
        self, store: RedisStore
    ) -> None:
        _, (broken, lost) = _save_batch(
            store, JobStatus.PROCESSING, JobStatus.PROCESSING
        )
        store._redis.hset(f"job:{broken.job_id}", "status", "not-a-status")
        store.mark_active(broken.job_id, 0)
        store.mark_active(lost.job_id, 1)

        assert jobs_module.fail_stale_jobs() == 1

        stored = store.get_job(lost.job_id)
        assert stored is not None
        assert stored.status is JobStatus.FAILED

    @pytest.mark.parametrize(
        "outcome", [[PipelineResult("trace/results")], OSError("disk")]
    )
    def test_finished_job_is_no_longer_active(
        self, store: RedisStore, outcome: Exception | list[PipelineResult]
    ) -> None:
        _, (job,) = _save_batch(store, JobStatus.QUEUED)

        with patch.object(jobs_module, "run_pipeline", side_effect=outcome):
            jobs_module.process_job_task(str(job.job_id))

        assert store._redis.zcard(ACTIVE_JOBS_KEY) == 0


class TestStaleJobSweeper:
    """The sweeper keeps running whatever a single run does."""

    @pytest.mark.asyncio
    async def test_survives_errors_and_stops(self) -> None:
        third_run = asyncio.Event()
        loop = asyncio.get_running_loop()
        outcomes = iter([RedisConnectionError("down"), ValueError("bad record")])

        def sweep() -> int:
            error = next(outcomes, None)
            if error is not None:
                raise error
            loop.call_soon_threadsafe(third_run.set)
            return 1

        with patch("rag_processor.queue.sweeper.LostWorkerReporter") as reporter:
            reporter.return_value.return_value = 0
            sweeper = StaleJobSweeper(interval_seconds=0)
        with patch("rag_processor.queue.sweeper.fail_stale_jobs", side_effect=sweep):
            sweeper.start()
            await asyncio.wait_for(third_run.wait(), timeout=5)
            await sweeper.stop()

        assert sweeper._task is None

    @pytest.mark.asyncio
    async def test_stop_without_start(self) -> None:
        await StaleJobSweeper(interval_seconds=1).stop()


class TestJobApi:
    """What the API tells the user about a job."""

    def test_failed_job_explains_itself(self, store: RedisStore) -> None:
        batch, (job,) = _save_batch(store, JobStatus.QUEUED)
        with patch.object(jobs_module, "run_pipeline", side_effect=OSError("disk")):
            jobs_module.process_job_task(str(job.job_id))
        batch.created_by_email = "dev@localhost"
        store.save_batch(batch)

        response = TestClient(app).get(f"/api/v1/batch/job/{job.job_id}")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "failed"
        assert body["error_code"] == "internal_error"
        assert (
            body["error_message"] == "Something went wrong while processing this file."
        )
        assert body["suggested_action"].startswith("Try again.")

    def test_jobs_are_listed_in_upload_order(self, store: RedisStore) -> None:
        batch, jobs = _save_batch(store, *[JobStatus.QUEUED] * 5)

        stored = store.get_batch_jobs(batch.batch_id)

        assert [job.filename for job in stored] == [job.filename for job in jobs]

    @pytest.mark.parametrize("enabled", [True, False])
    def test_upload_says_whether_it_will_be_processed(
        self,
        store: RedisStore,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        enabled: bool,
    ) -> None:
        monkeypatch.setattr(settings, "enqueue_enabled", enabled)
        monkeypatch.setattr(settings, "upload_dir", str(tmp_path))

        with patch.object(jobs_module, "get_queue_client", return_value=MagicMock()):
            response = TestClient(app).post(
                "/api/v1/ingest", files={"files": ("note.txt", b"hello", "text/plain")}
            )

        assert response.status_code == 201, response.text
        body = response.json()
        assert body["tracked"] is enabled
        assert ("will not be processed" in body["message"]) is not enabled
        assert (store.get_batch(body["batch_id"]) is not None) is enabled


class TestErrorCatalog:
    """Every failure code has text for the user."""

    @pytest.mark.parametrize("code", list(JobErrorCode))
    def test_every_code_is_described(self, code: JobErrorCode) -> None:
        info = describe_job_error(code)

        assert info.message
        assert suggested_action_for(code.value) == info.suggested_action

    @pytest.mark.parametrize("code", list(JobErrorCode))
    def test_nothing_asks_for_an_id_the_user_cannot_see(
        self, code: JobErrorCode
    ) -> None:
        """The web page shows the Batch ID and file names, never a job ID."""
        info = describe_job_error(code)

        assert "job id" not in f"{info.message} {info.suggested_action}".lower()

    @pytest.mark.parametrize("code", [None, "", "code-from-a-newer-version"])
    def test_unknown_code_has_no_action(self, code: str | None) -> None:
        assert suggested_action_for(code) is None
