"""Tests for queue module.

Tests Redis store, queue client, and job operations using fakeredis.
"""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import fakeredis
import pytest
from rq import Queue

from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import (
    FileClassification,
    Job,
    JobStatus,
    Pipeline,
    Priority,
)
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue.client import (
    ALL_QUEUES,
    PRIORITY_QUEUE_MAP,
    QUEUE_DEFAULT,
    QUEUE_HIGH,
    QUEUE_LOW,
    QueueClient,
    queue_name,
    queues_for,
)
from rag_processor.queue.redis_store import (
    BATCH_JOBS_KEY_PREFIX,
    BATCH_KEY_PREFIX,
    JOB_KEY_PREFIX,
    RedisStore,
)

# =============================================================================
# RedisStore Tests
# =============================================================================


class TestRedisStore:
    """Tests for RedisStore class."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.fake_redis = fakeredis.FakeRedis(decode_responses=True)
        self.store = RedisStore(redis_client=self.fake_redis)

    def test_save_and_get_batch(self) -> None:
        """Test saving and retrieving a batch."""
        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=3,
        )

        self.store.save_batch(batch)
        loaded = self.store.get_batch(batch.batch_id)

        assert loaded is not None
        assert loaded.batch_id == batch.batch_id
        assert loaded.created_by_email == "test@example.com"
        assert loaded.total_files == 3
        assert loaded.status == BatchStatus.QUEUED

    def test_get_batch_not_found(self) -> None:
        """Test getting a non-existent batch."""
        loaded = self.store.get_batch(uuid4())
        assert loaded is None

    def test_update_batch_status(self) -> None:
        """Test updating batch status fields."""
        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=5,
        )
        self.store.save_batch(batch)

        self.store.update_batch_status(
            batch.batch_id,
            completed_files=3,
            failed_files=1,
            status=BatchStatus.PROCESSING.value,
        )

        loaded = self.store.get_batch(batch.batch_id)
        assert loaded is not None
        assert loaded.completed_files == 3
        assert loaded.failed_files == 1
        assert loaded.status == BatchStatus.PROCESSING

    def test_save_and_get_job(self) -> None:
        """Test saving and retrieving a job."""
        batch_id = uuid4()
        job = Job(
            batch_id=batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            classification=FileClassification.BORN_DIGITAL_PDF,
            routed_to=Pipeline.DOC_PROCESSING,
        )

        self.store.save_job(job)
        loaded = self.store.get_job(job.job_id)

        assert loaded is not None
        assert loaded.job_id == job.job_id
        assert loaded.batch_id == batch_id
        assert loaded.filename == "test.pdf"
        assert loaded.classification == FileClassification.BORN_DIGITAL_PDF
        assert loaded.routed_to == Pipeline.DOC_PROCESSING

    def test_get_job_not_found(self) -> None:
        """Test getting a non-existent job."""
        loaded = self.store.get_job(uuid4())
        assert loaded is None

    def test_partial_records_read_as_not_found(self) -> None:
        """A record that lost fields is ignored instead of breaking reads."""
        job_id, batch_id = uuid4(), uuid4()
        self.store._redis.hset(f"job:{job_id}", "status", "failed")
        self.store._redis.hset(f"batch:{batch_id}", "status", "failed")

        assert self.store.get_job(job_id) is None
        assert self.store.get_batch(batch_id) is None

    def test_update_job_status(self) -> None:
        """Test updating job status fields."""
        batch_id = uuid4()
        job = Job(
            batch_id=batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        self.store.save_job(job)

        self.store.update_job_status(
            job.job_id,
            status=JobStatus.PROCESSING.value,
            started_at="2024-01-01T10:00:00Z",
        )

        loaded = self.store.get_job(job.job_id)
        assert loaded is not None
        assert loaded.status == JobStatus.PROCESSING
        assert loaded.started_at is not None

    def test_update_job_status_with_error(self) -> None:
        """Test updating job status with error message."""
        batch_id = uuid4()
        job = Job(
            batch_id=batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        self.store.save_job(job)

        self.store.update_job_status(
            job.job_id,
            status=JobStatus.FAILED.value,
            error_message="Pipeline timeout",
            retry_count=3,
        )

        loaded = self.store.get_job(job.job_id)
        assert loaded is not None
        assert loaded.status == JobStatus.FAILED
        assert loaded.error_message == "Pipeline timeout"
        assert loaded.retry_count == 3

    def test_get_batch_jobs(self) -> None:
        """Test getting all jobs for a batch."""
        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=3,
        )
        self.store.save_batch(batch)

        # Create jobs
        jobs = []
        for i in range(3):
            job = Job(
                batch_id=batch.batch_id,
                filename=f"file{i}.pdf",
                file_path=f"/data/uploads/file{i}.pdf",
                file_type="application/pdf",
                file_size_bytes=1024,
            )
            self.store.save_job(job)
            jobs.append(job)

        # Get jobs
        loaded_jobs = self.store.get_batch_jobs(batch.batch_id)
        assert len(loaded_jobs) == 3

        job_ids = {job.job_id for job in jobs}
        loaded_ids = {job.job_id for job in loaded_jobs}
        assert job_ids == loaded_ids

    def test_delete_batch(self) -> None:
        """Test deleting a batch and its jobs."""
        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=2,
        )
        self.store.save_batch(batch)

        # Create jobs
        job1 = Job(
            batch_id=batch.batch_id,
            filename="file1.pdf",
            file_path="/data/uploads/file1.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="file2.pdf",
            file_path="/data/uploads/file2.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        # Delete batch
        self.store.delete_batch(batch.batch_id)

        # Verify deletion
        assert self.store.get_batch(batch.batch_id) is None
        assert self.store.get_job(job1.job_id) is None
        assert self.store.get_job(job2.job_id) is None
        assert len(self.store.get_batch_jobs(batch.batch_id)) == 0

    def test_ping(self) -> None:
        """Test Redis ping."""
        assert self.store.ping() is True

    def test_batch_key_format(self) -> None:
        """Test batch key format in Redis."""
        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=1,
        )
        self.store.save_batch(batch)

        key = f"{BATCH_KEY_PREFIX}{batch.batch_id}"
        assert self.fake_redis.exists(key) == 1

    def test_job_key_format(self) -> None:
        """Test job key format in Redis."""
        batch_id = uuid4()
        job = Job(
            batch_id=batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        self.store.save_job(job)

        key = f"{JOB_KEY_PREFIX}{job.job_id}"
        assert self.fake_redis.exists(key) == 1

    def test_batch_jobs_set_key_format(self) -> None:
        """Test batch jobs set key format in Redis."""
        batch_id = uuid4()
        job = Job(
            batch_id=batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        self.store.save_job(job)

        key = f"{BATCH_JOBS_KEY_PREFIX}{batch_id}"
        assert self.fake_redis.exists(key) == 1
        assert str(job.job_id) in self.fake_redis.smembers(key)


# =============================================================================
# QueueClient Tests
# =============================================================================


class TestQueueClient:
    """Tests for QueueClient class."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        # Note: fakeredis doesn't fully support RQ, so we test what we can
        self.fake_redis = fakeredis.FakeRedis()
        self.client = QueueClient(redis_client=self.fake_redis)

    def test_queue_creation(self) -> None:
        """Test that the queues of documents and recordings are created."""
        assert set(self.client._queues) == set(ALL_QUEUES)
        assert set(ALL_QUEUES) == {
            "high",
            "default",
            "low",
            "recordings-high",
            "recordings-default",
            "recordings-low",
        }

    @pytest.mark.parametrize(
        ("priority", "recording", "name"),
        [
            (Priority.HIGH, False, "high"),
            (Priority.NORMAL, False, "default"),
            (Priority.LOW, False, "low"),
            (Priority.HIGH, True, "recordings-high"),
            (Priority.NORMAL, True, "recordings-default"),
            (Priority.LOW, True, "recordings-low"),
        ],
    )
    def test_each_priority_and_kind_has_a_queue(
        self, priority: Priority, recording: bool, name: str
    ) -> None:
        assert queue_name(priority, recording=recording) == name
        assert self.client.get_queue(priority, recording=recording).name == name
        job = self.client.enqueue(
            _dummy_task, 1, priority=priority, recording=recording
        )
        assert job.origin == name

    def test_the_worker_takes_by_priority_then_documents_first(self) -> None:
        """Priority comes first, so a high recording beats a normal document."""
        assert queues_for() == [
            "high",
            "recordings-high",
            "default",
            "recordings-default",
            "low",
            "recordings-low",
        ]
        assert queues_for(["low", "default"], recordings=False) == ["default", "low"]

    def test_get_queue_by_priority(self) -> None:
        """Test getting queue by priority."""
        high_queue = self.client.get_queue(Priority.HIGH)
        assert isinstance(high_queue, Queue)
        assert high_queue.name == QUEUE_HIGH

        normal_queue = self.client.get_queue(Priority.NORMAL)
        assert isinstance(normal_queue, Queue)
        assert normal_queue.name == QUEUE_DEFAULT

        low_queue = self.client.get_queue(Priority.LOW)
        assert isinstance(low_queue, Queue)
        assert low_queue.name == QUEUE_LOW

    def test_get_queue_lengths_empty(self) -> None:
        """Test getting queue lengths when empty."""
        lengths = self.client.get_queue_lengths()

        assert set(lengths) == set(ALL_QUEUES)
        assert all(length == 0 for length in lengths.values())

    def test_priority_queue_mapping(self) -> None:
        """Test priority to queue name mapping."""
        assert PRIORITY_QUEUE_MAP[Priority.HIGH] == QUEUE_HIGH
        assert PRIORITY_QUEUE_MAP[Priority.NORMAL] == QUEUE_DEFAULT
        assert PRIORITY_QUEUE_MAP[Priority.LOW] == QUEUE_LOW

    def test_ping(self) -> None:
        """Test Redis ping via queue client."""
        assert self.client.ping() is True


# =============================================================================
# Integration Tests
# =============================================================================


class TestQueueIntegration:
    """Integration tests for queue operations."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.fake_redis = fakeredis.FakeRedis(decode_responses=True)
        self.store = RedisStore(redis_client=self.fake_redis)

    def test_batch_and_jobs_workflow(self) -> None:
        """Test complete workflow of batch and jobs."""
        # Create batch
        batch = Batch(
            created_by_email="user@example.com",
            created_by_user_id="user-abc",
            total_files=2,
        )
        self.store.save_batch(batch)

        # Create jobs
        job1 = Job(
            batch_id=batch.batch_id,
            filename="doc1.pdf",
            file_path="/uploads/doc1.pdf",
            file_type="application/pdf",
            file_size_bytes=5000,
            classification=FileClassification.SCANNED_PDF,
            routed_to=Pipeline.OCR,
            priority=Priority.HIGH,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="audio.mp3",
            file_path="/uploads/audio.mp3",
            file_type="audio/mpeg",
            file_size_bytes=10000,
            classification=FileClassification.AUDIO,
            routed_to=Pipeline.TRANSCRIPTION,
            priority=Priority.NORMAL,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        # Mark job1 as processing
        self.store.update_job_status(
            job1.job_id,
            status=JobStatus.PROCESSING.value,
            started_at="2024-01-01T10:00:00Z",
        )

        # Update batch progress
        self.store.update_batch_status(
            batch.batch_id,
            status=BatchStatus.PROCESSING.value,
        )

        # Mark job1 as completed
        self.store.update_job_status(
            job1.job_id,
            status=JobStatus.COMPLETED.value,
            completed_at="2024-01-01T10:01:00Z",
        )
        self.store.update_batch_status(
            batch.batch_id,
            completed_files=1,
        )

        # Verify state
        loaded_batch = self.store.get_batch(batch.batch_id)
        assert loaded_batch is not None
        assert loaded_batch.completed_files == 1
        assert loaded_batch.status == BatchStatus.PROCESSING

        loaded_job1 = self.store.get_job(job1.job_id)
        assert loaded_job1 is not None
        assert loaded_job1.status == JobStatus.COMPLETED

        loaded_job2 = self.store.get_job(job2.job_id)
        assert loaded_job2 is not None
        assert loaded_job2.status == JobStatus.QUEUED  # Still queued

    def test_job_failure_workflow(self) -> None:
        """Test job failure and retry workflow."""
        batch = Batch(
            created_by_email="user@example.com",
            created_by_user_id="user-abc",
            total_files=1,
        )
        self.store.save_batch(batch)

        job = Job(
            batch_id=batch.batch_id,
            filename="doc.pdf",
            file_path="/uploads/doc.pdf",
            file_type="application/pdf",
            file_size_bytes=1000,
        )
        self.store.save_job(job)

        # First attempt fails
        self.store.update_job_status(
            job.job_id,
            status=JobStatus.FAILED.value,
            error_message="OCR service unavailable",
            retry_count=1,
        )

        loaded = self.store.get_job(job.job_id)
        assert loaded is not None
        assert loaded.status == JobStatus.FAILED
        assert loaded.retry_count == 1
        assert loaded.can_retry() is True

        # Retry succeeds
        self.store.update_job_status(
            job.job_id,
            status=JobStatus.PROCESSING.value,
            error_message="",
            retry_count=2,
        )
        self.store.update_job_status(
            job.job_id,
            status=JobStatus.COMPLETED.value,
        )

        final = self.store.get_job(job.job_id)
        assert final is not None
        assert final.status == JobStatus.COMPLETED
        assert final.retry_count == 2


# =============================================================================
# Job Functions Tests
# =============================================================================


class TestJobFunctions:
    """Tests for job submission and status functions."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.fake_redis = fakeredis.FakeRedis(decode_responses=True)
        self.store = RedisStore(redis_client=self.fake_redis)

    def test_get_job_status_found(self) -> None:
        """Test getting status of existing job."""
        from unittest.mock import patch

        batch_id = uuid4()
        job = Job(
            batch_id=batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            classification=FileClassification.BORN_DIGITAL_PDF,
            routed_to=Pipeline.DOC_PROCESSING,
        )
        self.store.save_job(job)

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import get_job_status

            result = get_job_status(job.job_id)

        assert result is not None
        assert result.job_id == job.job_id
        assert result.filename == "test.pdf"

    def test_get_job_status_not_found(self) -> None:
        """Test getting status of non-existent job."""
        from unittest.mock import patch

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import get_job_status

            result = get_job_status(uuid4())

        assert result is None

    def test_get_batch_status_found(self) -> None:
        """Test getting status of existing batch with jobs."""
        from unittest.mock import patch

        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=2,
        )
        self.store.save_batch(batch)

        job1 = Job(
            batch_id=batch.batch_id,
            filename="file1.pdf",
            file_path="/data/uploads/file1.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="file2.pdf",
            file_path="/data/uploads/file2.pdf",
            file_type="application/pdf",
            file_size_bytes=2048,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import get_batch_status

            result_batch, result_jobs = get_batch_status(batch.batch_id)

        assert result_batch is not None
        assert result_batch.batch_id == batch.batch_id
        assert len(result_jobs) == 2

    def test_get_batch_status_not_found(self) -> None:
        """Test getting status of non-existent batch."""
        from unittest.mock import patch

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import get_batch_status

            result_batch, result_jobs = get_batch_status(uuid4())

        assert result_batch is None
        assert result_jobs == []

    def test_update_batch_progress_all_completed(self) -> None:
        """Test batch progress update when all jobs complete."""
        from unittest.mock import patch

        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=2,
        )
        self.store.save_batch(batch)

        job1 = Job(
            batch_id=batch.batch_id,
            filename="file1.pdf",
            file_path="/data/uploads/file1.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            status=JobStatus.COMPLETED,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="file2.pdf",
            file_path="/data/uploads/file2.pdf",
            file_type="application/pdf",
            file_size_bytes=2048,
            status=JobStatus.COMPLETED,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import update_batch_progress

            update_batch_progress(batch.batch_id)

        updated_batch = self.store.get_batch(batch.batch_id)
        assert updated_batch is not None
        assert updated_batch.status == BatchStatus.COMPLETED
        assert updated_batch.completed_files == 2
        assert updated_batch.failed_files == 0

    def test_update_batch_progress_all_failed(self) -> None:
        """Test batch progress update when all jobs fail."""
        from unittest.mock import patch

        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=2,
        )
        self.store.save_batch(batch)

        job1 = Job(
            batch_id=batch.batch_id,
            filename="file1.pdf",
            file_path="/data/uploads/file1.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            status=JobStatus.FAILED,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="file2.pdf",
            file_path="/data/uploads/file2.pdf",
            file_type="application/pdf",
            file_size_bytes=2048,
            status=JobStatus.FAILED,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import update_batch_progress

            update_batch_progress(batch.batch_id)

        updated_batch = self.store.get_batch(batch.batch_id)
        assert updated_batch is not None
        assert updated_batch.status == BatchStatus.FAILED
        assert updated_batch.completed_files == 0
        assert updated_batch.failed_files == 2

    def test_update_batch_progress_partial(self) -> None:
        """Test batch progress update with mixed results."""
        from unittest.mock import patch

        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=2,
        )
        self.store.save_batch(batch)

        job1 = Job(
            batch_id=batch.batch_id,
            filename="file1.pdf",
            file_path="/data/uploads/file1.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            status=JobStatus.COMPLETED,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="file2.pdf",
            file_path="/data/uploads/file2.pdf",
            file_type="application/pdf",
            file_size_bytes=2048,
            status=JobStatus.FAILED,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import update_batch_progress

            update_batch_progress(batch.batch_id)

        updated_batch = self.store.get_batch(batch.batch_id)
        assert updated_batch is not None
        assert updated_batch.status == BatchStatus.PARTIAL
        assert updated_batch.completed_files == 1
        assert updated_batch.failed_files == 1

    def test_update_batch_progress_processing(self) -> None:
        """Test batch progress update while processing."""
        from unittest.mock import patch

        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=2,
        )
        self.store.save_batch(batch)

        job1 = Job(
            batch_id=batch.batch_id,
            filename="file1.pdf",
            file_path="/data/uploads/file1.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            status=JobStatus.PROCESSING,
        )
        job2 = Job(
            batch_id=batch.batch_id,
            filename="file2.pdf",
            file_path="/data/uploads/file2.pdf",
            file_type="application/pdf",
            file_size_bytes=2048,
            status=JobStatus.QUEUED,
        )
        self.store.save_job(job1)
        self.store.save_job(job2)

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import update_batch_progress

            update_batch_progress(batch.batch_id)

        updated_batch = self.store.get_batch(batch.batch_id)
        assert updated_batch is not None
        assert updated_batch.status == BatchStatus.PROCESSING

    def test_update_batch_progress_not_found(self) -> None:
        """Test batch progress update for non-existent batch."""
        from unittest.mock import patch

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import update_batch_progress

            # Should not raise, just log warning
            update_batch_progress(uuid4())

    def test_process_job_task_success(self) -> None:
        """Test processing a job task successfully."""
        from unittest.mock import patch

        batch = Batch(
            created_by_email="test@example.com",
            created_by_user_id="user-123",
            total_files=1,
        )
        self.store.save_batch(batch)

        job = Job(
            batch_id=batch.batch_id,
            filename="test.pdf",
            file_path="/data/uploads/test.pdf",
            file_type="application/pdf",
            file_size_bytes=1024,
            classification=FileClassification.BORN_DIGITAL_PDF,
            routed_to=Pipeline.DOC_PROCESSING,
        )
        self.store.save_job(job)

        with (
            patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store),
            patch(
                "rag_processor.queue.jobs.run_pipeline",
                return_value=PipelineResult("t/results"),
            ),
        ):
            from rag_processor.queue.jobs import process_job_task

            result = process_job_task(str(job.job_id))

        assert result["status"] == "completed"
        assert result["job_id"] == str(job.job_id)

        # Verify job was marked as completed
        updated_job = self.store.get_job(job.job_id)
        assert updated_job is not None
        assert updated_job.status == JobStatus.COMPLETED

    def test_process_job_task_not_found(self) -> None:
        """Test processing a non-existent job."""
        from unittest.mock import patch

        with patch("rag_processor.queue.jobs.get_redis_store", return_value=self.store):
            from rag_processor.queue.jobs import process_job_task

            result = process_job_task(str(uuid4()))

        assert result["status"] == "error"
        assert "not found" in result["error"].lower()


# =============================================================================
# QueueClient Extended Tests
# =============================================================================


def _dummy_task(x: int) -> int:
    return x * 2


class TestQueueClientExtended:
    """Extended tests for QueueClient including enqueue functionality."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.fake_redis = fakeredis.FakeRedis()
        self.client = QueueClient(redis_client=self.fake_redis)

    def test_enqueue_with_timeout(self) -> None:
        """The timeout reaches the RQ job."""
        job = self.client.enqueue(
            _dummy_task, 42, priority=Priority.HIGH, job_timeout=300
        )

        assert job.timeout == 300
        assert job.origin == "high"

    def test_enqueue_with_retry(self) -> None:
        """A retry count is turned into an RQ retry policy."""
        job = self.client.enqueue(_dummy_task, 42, priority=Priority.NORMAL, retry=3)

        assert job.retries_left == 3
        assert job.origin == "default"

    def test_enqueue_low_priority(self) -> None:
        """Low priority jobs go to the low queue."""
        job = self.client.enqueue(_dummy_task, 1, priority=Priority.LOW)

        assert job.origin == "low"

    def test_clear_all_queues(self) -> None:
        """Clearing empties every queue and returns the total removed."""
        # Queue.empty() runs a Lua script, which fakeredis does not support.
        with patch("rq.Queue.empty", side_effect=[2, 0, 1, 0, 0, 4]) as mock_empty:
            assert self.client.clear_all_queues() == 7

        assert mock_empty.call_count == len(ALL_QUEUES)

    def test_ping_failure(self) -> None:
        """Test ping when Redis is unavailable."""
        from unittest.mock import MagicMock

        mock_redis = MagicMock()
        mock_redis.ping.side_effect = Exception("Connection refused")

        client = QueueClient(redis_client=mock_redis)
        # The ping method catches ConnectionError but not generic Exception
        # Let's test with the actual implementation
        import redis

        mock_redis.ping.side_effect = redis.ConnectionError("Connection refused")
        assert client.ping() is False
