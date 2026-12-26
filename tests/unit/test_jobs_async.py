"""Tests for async wrappers and worker failure handling in queue/jobs.py."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import fakeredis
import pytest

from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import (
    FileClassification,
    Job,
    JobStatus,
    Pipeline,
)
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue.redis_store import RedisStore


def _job(batch_id) -> Job:
    return Job(
        batch_id=batch_id,
        filename="x.pdf",
        file_path="/data/uploads/x.pdf",
        file_type="application/pdf",
        file_size_bytes=10,
        classification=FileClassification.BORN_DIGITAL_PDF,
        routed_to=Pipeline.DOC_PROCESSING,
    )


class TestAsyncWrappers:
    """The async wrappers must offload to a thread and return the value."""

    @pytest.mark.asyncio
    async def test_get_batch_status_async_returns_value(self) -> None:
        batch = Batch(created_by_email="a@b.c", status=BatchStatus.QUEUED)
        with patch(
            "rag_processor.queue.jobs.get_batch_status",
            return_value=(batch, []),
        ):
            from rag_processor.queue.jobs import get_batch_status_async

            result_batch, jobs = await get_batch_status_async(batch.batch_id)

        assert result_batch is batch
        assert jobs == []

    @pytest.mark.asyncio
    async def test_get_job_status_async_returns_value(self) -> None:
        job = _job(uuid4())
        with patch("rag_processor.queue.jobs.get_job_status", return_value=job):
            from rag_processor.queue.jobs import get_job_status_async

            result = await get_job_status_async(job.job_id)

        assert result is job


class TestEnqueueBatchJobsRollback:
    """enqueue_batch_jobs must be all-or-nothing on partial enqueue failure."""

    def setup_method(self) -> None:
        self.fake_redis = fakeredis.FakeRedis(decode_responses=True)
        self.store = RedisStore(redis_client=self.fake_redis)

    def test_partial_enqueue_failure_cancels_and_rolls_back(self) -> None:
        batch = Batch(created_by_email="a@b.c", total_files=2)
        job1 = _job(batch.batch_id)
        job2 = _job(batch.batch_id)

        # First enqueue succeeds and returns a cancellable RQ job; the second
        # raises, which must trigger rollback of the first.
        rq_job1 = MagicMock()
        mock_client = MagicMock()
        mock_client.enqueue.side_effect = [rq_job1, ConnectionError("redis down")]

        from rag_processor.queue.jobs import enqueue_batch_jobs

        with (
            patch(
                "rag_processor.queue.jobs.get_redis_store",
                return_value=self.store,
            ),
            patch(
                "rag_processor.queue.jobs.get_queue_client",
                return_value=mock_client,
            ),
            pytest.raises(ConnectionError),
        ):
            enqueue_batch_jobs(batch, [job1, job2])

        # The already-enqueued RQ job must have been cancelled and removed.
        rq_job1.cancel.assert_called_once()
        rq_job1.delete.assert_called_once()

        # Redis state for the batch and its jobs must be gone (no orphans).
        assert self.store.get_batch(batch.batch_id) is None
        assert self.store.get_job(job1.job_id) is None
        assert self.store.get_job(job2.job_id) is None

    def test_successful_enqueue_returns_rq_ids(self) -> None:
        batch = Batch(created_by_email="a@b.c", total_files=1)
        job = _job(batch.batch_id)

        rq_job = MagicMock()
        rq_job.id = "rq-1"
        mock_client = MagicMock()
        mock_client.enqueue.return_value = rq_job

        with (
            patch(
                "rag_processor.queue.jobs.get_redis_store",
                return_value=self.store,
            ),
            patch(
                "rag_processor.queue.jobs.get_queue_client",
                return_value=mock_client,
            ),
        ):
            from rag_processor.queue.jobs import enqueue_batch_jobs

            ids = enqueue_batch_jobs(batch, [job])

        assert ids == ["rq-1"]
        assert self.store.get_batch(batch.batch_id) is not None
        assert self.store.get_job(job.job_id) is not None


class TestEnqueueOneJob:
    """enqueue_job routes by kind like enqueue_batch_jobs."""

    @pytest.mark.parametrize(
        ("routed_to", "queue"),
        [
            (Pipeline.DOC_PROCESSING, "default"),
            (Pipeline.TRANSCRIPTION, "recordings-default"),
        ],
    )
    def test_a_recording_goes_to_a_queue_for_recordings(
        self, routed_to: Pipeline, queue: str
    ) -> None:
        from rag_processor.queue.client import QueueClient
        from rag_processor.queue.jobs import enqueue_job

        server = fakeredis.FakeServer()
        client = QueueClient(redis_client=fakeredis.FakeRedis(server=server))
        store = RedisStore(
            redis_client=fakeredis.FakeRedis(server=server, decode_responses=True)
        )
        job = _job(uuid4()).model_copy(update={"routed_to": routed_to})

        with (
            patch("rag_processor.queue.jobs.get_redis_store", return_value=store),
            patch("rag_processor.queue.jobs.get_queue_client", return_value=client),
        ):
            enqueue_job(job)

        lengths = client.get_queue_lengths()
        assert {name for name, length in lengths.items() if length} == {queue}


class TestProcessJobTaskFailure:
    """process_job_task must record pipeline failures against the job/batch."""

    def setup_method(self) -> None:
        self.fake_redis = fakeredis.FakeRedis(decode_responses=True)
        self.store = RedisStore(redis_client=self.fake_redis)

    def test_pipeline_failure_marks_job_failed(self) -> None:
        batch = Batch(created_by_email="a@b.c", total_files=1)
        job = _job(batch.batch_id)
        self.store.save_batch(batch)
        self.store.save_job(job)

        with (
            patch(
                "rag_processor.queue.jobs.get_redis_store",
                return_value=self.store,
            ),
            patch(
                "rag_processor.queue.jobs.run_pipeline",
                side_effect=RuntimeError("pipeline boom"),
            ),
        ):
            from rag_processor.queue.jobs import process_job_task

            result = process_job_task(str(job.job_id))

        assert result["status"] == "failed"
        assert "pipeline boom" in result["error"]

        stored = self.store.get_job(job.job_id)
        assert stored is not None
        assert stored.status == JobStatus.FAILED
        # The raw exception goes to the logs, not to the user.
        assert stored.error_code == "internal_error"
        assert stored.error_message is not None
        assert "boom" not in stored.error_message

        # Batch must reflect the failure, not remain stuck in PROCESSING.
        stored_batch = self.store.get_batch(batch.batch_id)
        assert stored_batch is not None
        assert stored_batch.status == BatchStatus.FAILED

    def test_pipeline_success_marks_job_completed(self) -> None:
        batch = Batch(created_by_email="a@b.c", total_files=1)
        job = _job(batch.batch_id)
        self.store.save_batch(batch)
        self.store.save_job(job)

        with (
            patch(
                "rag_processor.queue.jobs.get_redis_store",
                return_value=self.store,
            ),
            patch(
                "rag_processor.queue.jobs.run_pipeline",
                return_value=PipelineResult("trace/01-preprocessed"),
            ),
        ):
            from rag_processor.queue.jobs import process_job_task

            result = process_job_task(str(job.job_id))

        assert result["status"] == "completed"
        stored = self.store.get_job(job.job_id)
        assert stored is not None
        assert stored.status == JobStatus.COMPLETED
        assert stored.result_path == "trace/01-preprocessed"

    def test_skips_when_parent_batch_missing(self) -> None:
        # Orphan-race guard: a job whose parent batch was deleted (e.g. by
        # enqueue rollback) must not be processed or have status written.
        job = _job(uuid4())  # batch_id points at a batch we never save
        self.store.save_job(job)

        with patch(
            "rag_processor.queue.jobs.get_redis_store",
            return_value=self.store,
        ):
            from rag_processor.queue.jobs import process_job_task

            result = process_job_task(str(job.job_id))

        assert result["status"] == "skipped"
        # Job status must remain QUEUED — the worker wrote nothing.
        stored = self.store.get_job(job.job_id)
        assert stored is not None
        assert stored.status == JobStatus.QUEUED

    def test_failure_recording_survives_redis_error(self) -> None:
        # If recording the failure itself raises (e.g. Redis down), the worker
        # must not crash — it returns the failure result cleanly.
        from unittest.mock import MagicMock

        batch = Batch(created_by_email="a@b.c", total_files=1)
        job = _job(batch.batch_id)
        self.store.save_batch(batch)
        self.store.save_job(job)

        # Wrap the real store so only the failure-recording update (status=FAILED)
        # raises, while the earlier mark-processing update still works.
        failing_store = MagicMock(wraps=self.store)

        def _update(job_id_arg: str, **kwargs: Any) -> bool:
            if kwargs.get("status") == JobStatus.FAILED.value:
                msg = "redis down"
                raise ConnectionError(msg)
            return self.store.update_job_status(job_id_arg, **kwargs)

        failing_store.update_job_status.side_effect = _update

        with (
            patch(
                "rag_processor.queue.jobs.get_redis_store",
                return_value=failing_store,
            ),
            patch(
                "rag_processor.queue.jobs.run_pipeline",
                side_effect=RuntimeError("pipeline boom"),
            ),
        ):
            from rag_processor.queue.jobs import process_job_task

            # Must not raise despite update_job_status failing.
            result = process_job_task(str(job.job_id))

        assert result["status"] == "failed"
        assert "pipeline boom" in result["error"]
