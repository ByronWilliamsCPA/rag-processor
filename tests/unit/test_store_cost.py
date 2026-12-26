"""The store's cost does not grow with the square of a batch's size.

Writing a batch job by job renews the expiry of every earlier record each time,
and reading records one at a time takes long enough for the batch to change.
These tests hold the round trips constant, and check that doing so changes
nothing about what is stored.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import fakeredis
import pytest
from fastapi.testclient import TestClient
from redis.client import Pipeline
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import OutOfMemoryError, ResponseError
from rq import Worker

from rag_processor.core.config import settings
from rag_processor.main import app
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
from rag_processor.models.job import Pipeline as ProcessingPipeline
from rag_processor.models.job_warnings import JobWarning
from rag_processor.queue import estimate as estimate_module
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.client import QueueClient
from rag_processor.queue.estimate import MIN_RUNS, estimate_time_remaining
from rag_processor.queue.redis_store import (
    ACTIVE_JOBS_KEY,
    SCAN_CHUNK_SIZE,
    RedisStore,
)
from tests.unit.round_trips import round_trips

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

OWNER = "dev@localhost"
GONE = None


@pytest.fixture
def store() -> RedisStore:
    """An in-memory store."""
    client = fakeredis.FakeRedis(decode_responses=True)
    client.ping()  # Connected, so that no handshake is counted
    return RedisStore(redis_client=client)


def _new_batch(*statuses: JobStatus) -> tuple[Batch, list[Job]]:
    batch = Batch(created_by_email=OWNER, total_files=len(statuses))
    jobs = [
        Job(
            batch_id=batch.batch_id,
            filename=f"file-{number}.pdf",
            file_path=f"/data/uploads/file-{number}.pdf",
            file_type="application/pdf",
            file_size_bytes=10,
            status=status,
        )
        for number, status in enumerate(statuses)
    ]
    return batch, jobs


def _contents(store: RedisStore) -> dict[str, Any]:
    """Return everything in Redis, without the expiry."""
    redis = store._redis
    read: dict[str, Callable[[str], Any]] = {
        "hash": redis.hgetall,
        "set": redis.smembers,
        "zset": lambda key: redis.zrange(key, 0, -1, withscores=True),
    }
    return {key: read[redis.type(key)](key) for key in redis.scan_iter()}


def _create(store: RedisStore, size: int) -> Batch:
    batch, jobs = _new_batch(*[JobStatus.COMPLETED] * size)
    store.create_batch(batch, jobs)
    return batch


def _creating(store: RedisStore, size: int) -> Callable[[], object]:
    batch, jobs = _new_batch(*[JobStatus.QUEUED] * size)
    return lambda: store.create_batch(batch, jobs)


def _recounting(store: RedisStore, size: int) -> Callable[[], object]:
    batch = _create(store, size)
    return lambda: store.refresh_batch_progress(batch.batch_id)


def _deleting(store: RedisStore, size: int) -> Callable[[], object]:
    batch = _create(store, size)
    return lambda: store.delete_batch(batch.batch_id)


def _scanning(store: RedisStore, size: int) -> Callable[[], object]:
    _create(store, size)
    return store.recorded_folders


@pytest.mark.parametrize("prepare", [_creating, _recounting, _deleting, _scanning])
def test_round_trips_do_not_grow_with_the_number_of_files(
    store: RedisStore, prepare: Callable[[RedisStore, int], Callable[[], object]]
) -> None:
    taken = []
    for size in (2, SCAN_CHUNK_SIZE // 2):
        store._redis.flushdb()
        operation = prepare(store, size)
        with round_trips() as sent:
            operation()
        taken.append(sent[0])

    assert taken[0] == taken[1], taken


def test_a_recount_does_not_start_over_when_other_records_are_written(
    store: RedisStore,
) -> None:
    """Every write renews the batch's expiry, which used to restart recounts."""
    batch, jobs = _new_batch(JobStatus.COMPLETED, JobStatus.PROCESSING)
    store.create_batch(batch, jobs)
    with round_trips() as undisturbed:
        store.refresh_batch_progress(batch.batch_id)

    def write(number: int) -> None:
        if number < 20:
            store.update_job_status(jobs[1].job_id, retry_count=number)

    with round_trips(write) as disturbed:
        store.refresh_batch_progress(batch.batch_id)

    assert disturbed == undisturbed


def test_creating_a_batch_stores_what_saving_record_by_record_does(
    store: RedisStore,
) -> None:
    batch, jobs = _new_batch(JobStatus.QUEUED, JobStatus.QUEUED, JobStatus.QUEUED)
    store.save_batch(batch)
    for job in jobs:
        store.save_job(job)
    one_by_one = _contents(store)
    store._redis.flushdb()

    store.create_batch(batch, jobs)

    assert _contents(store) == one_by_one


def test_a_batch_without_jobs_can_be_created_counted_and_deleted(
    store: RedisStore,
) -> None:
    batch = Batch(created_by_email=OWNER)

    store.create_batch(batch, [])
    progress = store.refresh_batch_progress(batch.batch_id)

    assert progress is not None
    assert progress.status is BatchStatus.QUEUED
    store.delete_batch(batch.batch_id)
    assert store._redis.keys() == []


def test_deleting_a_batch_leaves_nothing_of_it(store: RedisStore) -> None:
    kept = _create(store, 1)
    before = _contents(store)
    batch, jobs = _new_batch(JobStatus.PROCESSING, JobStatus.QUEUED)
    store.create_batch(batch, jobs)
    store.mark_active(jobs[0].job_id, deadline=1.0)

    store.delete_batch(batch.batch_id)

    assert _contents(store) == before
    assert store._redis.zrange(ACTIVE_JOBS_KEY, 0, -1) == []
    assert store.get_batch(kept.batch_id) is not None


def test_a_batch_can_be_deleted_when_redis_is_out_of_memory(
    store: RedisStore,
) -> None:
    """Redis then refuses every transaction, but a rollback still has to work."""
    batch = _create(store, 2)
    refusal = OutOfMemoryError("command not allowed when used memory > 'maxmemory'")

    with patch.object(Pipeline, "_execute_transaction", side_effect=refusal):
        store.delete_batch(batch.batch_id)

    assert store._redis.keys() == []


def test_a_scan_of_more_records_than_one_read_holds_misses_none(
    store: RedisStore,
) -> None:
    batches = [_create(store, SCAN_CHUNK_SIZE) for _ in range(2)]

    recorded = store.recorded_folders()

    assert {str(batch.batch_id) for batch in batches} <= recorded.referenced
    # Each job names the folder of its run
    assert len(recorded.referenced) == 2 + 2 * SCAN_CHUNK_SIZE


@pytest.mark.parametrize(("files", "ahead", "workers"), [(1, 1, 1), (90, 100, 8)])
@pytest.mark.parametrize(
    "pipeline", [ProcessingPipeline.OCR, ProcessingPipeline.TRANSCRIPTION]
)
def test_estimating_takes_four_round_trips_whatever_is_queued(
    files: int, ahead: int, workers: int, pipeline: ProcessingPipeline
) -> None:
    """The status page asks for the estimate with every request."""
    server = fakeredis.FakeServer()
    store = RedisStore(fakeredis.FakeRedis(server=server, decode_responses=True))
    raw = fakeredis.FakeRedis(server=server)
    client = QueueClient(redis_client=raw)
    for number in range(workers):
        queues = list(client.queue_lists())
        Worker(queues, connection=raw, name=str(number)).register_birth()
    for _ in range(MIN_RUNS):
        store.record_run_time(ProcessingPipeline.OCR.value, "application/pdf", 10, 1.0)
        # Recordings go by their length, kept on their records
        store.record_recording_time(
            ProcessingPipeline.TRANSCRIPTION.value, "application/pdf", 60, 1.0
        )
    with (
        patch.object(jobs_module, "get_redis_store", return_value=store),
        patch.object(jobs_module, "get_queue_client", return_value=client),
    ):
        for size in (ahead, files):
            batch, jobs = _new_batch(*[JobStatus.QUEUED] * size)
            for job in jobs:
                job.routed_to = pipeline
                job.duration_seconds = 60
            if jobs:
                jobs_module.enqueue_batch_jobs(batch, jobs)

    with round_trips() as sent:
        found = estimate_time_remaining(batch, jobs, store, client.queue_lists())

    assert found is not None
    # The queues, the workers, the other jobs' records, and the past run times
    assert sent[0] == 4


def test_many_hashes_are_read_at_once_with_gaps_left_as_none(
    store: RedisStore,
) -> None:
    store._redis.hset("one", mapping={"a": "1", "b": "2"})
    store._redis.hset("three", mapping={"b": "3"})

    with round_trips() as sent:
        rows = store.get_hash_fields(["one", "two", "three"], ("a", "b"))
        none = store.get_hash_fields([], ("a", "b"))

    assert rows == [["1", "2"], [None, None], [None, "3"]]
    assert none == []
    assert sent[0] == 1


@pytest.mark.parametrize("files", [6, 60])
def test_runs_are_readied_once_for_each_kind_however_many_files_wait(
    files: int,
) -> None:
    """Predicting is done for every file that waits, on every status request."""
    server = fakeredis.FakeServer()
    store = RedisStore(fakeredis.FakeRedis(server=server, decode_responses=True))
    raw = fakeredis.FakeRedis(server=server)
    client = QueueClient(redis_client=raw)
    Worker(list(client.queue_lists()), connection=raw, name="one").register_birth()
    for _ in range(MIN_RUNS):
        store.record_run_time(ProcessingPipeline.OCR.value, "application/pdf", 10, 1.0)
    batch, jobs = _new_batch(*[JobStatus.QUEUED] * files)
    for job in jobs:
        job.routed_to = ProcessingPipeline.OCR
    with (
        patch.object(jobs_module, "get_redis_store", return_value=store),
        patch.object(jobs_module, "get_queue_client", return_value=client),
    ):
        jobs_module.enqueue_batch_jobs(batch, jobs)

    with patch.object(
        estimate_module, "_comparable", wraps=estimate_module._comparable
    ) as readied:
        found = estimate_time_remaining(batch, jobs, store, client.queue_lists())

    assert found is not None
    assert readied.call_count == 1


# --- Status of a batch -----------------------------------------------------

Q, P, C, F = (
    JobStatus.QUEUED,
    JobStatus.PROCESSING,
    JobStatus.COMPLETED,
    JobStatus.FAILED,
)


@pytest.mark.parametrize(
    ("files", "status", "completed", "failed"),
    [
        ([], "queued", 0, 0),
        ([Q], "queued", 0, 0),
        ([Q, Q], "queued", 0, 0),
        ([P, Q], "processing", 0, 0),
        ([C, Q], "processing", 1, 0),
        ([F, Q], "processing", 0, 1),
        ([C, P], "processing", 1, 0),
        ([C], "completed", 1, 0),
        ([C, C], "completed", 2, 0),
        ([F, F], "failed", 0, 2),
        ([C, F], "partial", 1, 1),
        # A file without a record counts as failed
        ([GONE], "failed", 0, 1),
        ([C, GONE], "partial", 1, 1),
        ([Q, GONE], "processing", 0, 1),
    ],
)
def test_status_of_a_recounted_batch(
    store: RedisStore,
    files: list[JobStatus | None],
    status: str,
    completed: int,
    failed: int,
) -> None:
    batch, jobs = _new_batch(*(file or JobStatus.QUEUED for file in files))
    store.create_batch(batch, jobs)
    for job, file in zip(jobs, files, strict=True):
        if file is GONE:
            store._redis.delete(f"job:{job.job_id}")

    progress = store.refresh_batch_progress(batch.batch_id)

    assert progress is not None
    assert (progress.status, progress.completed, progress.failed, progress.total) == (
        status,
        completed,
        failed,
        len(files),
    )
    assert progress.previous_status is BatchStatus.QUEUED
    stored = store._redis.hgetall(f"batch:{batch.batch_id}")
    assert (stored["status"], stored["completed_files"], stored["failed_files"]) == (
        status,
        str(completed),
        str(failed),
    )


def test_a_recount_counts_the_files_with_warnings(store: RedisStore) -> None:
    batch, jobs = _new_batch(JobStatus.COMPLETED, JobStatus.COMPLETED)
    jobs[0].warnings = [
        JobWarning(
            code="pages_truncated", message="1 page", suggested_action="Split it"
        )
    ]
    store.create_batch(batch, jobs)

    store.refresh_batch_progress(batch.batch_id)

    stored = store.get_batch(batch.batch_id)
    assert stored is not None
    assert stored.warning_files == 1


# --- An upload that cannot be saved ------------------------------------------


@pytest.fixture
def queue() -> MagicMock:
    """The job queue of the uploads."""
    return MagicMock()


@pytest.fixture
def upload(
    store: RedisStore,
    queue: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[], Any]]:
    """Upload two files to an API that stores them in the given store."""
    monkeypatch.setattr(settings, "enqueue_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    files = [("files", ("a.txt", b"first\n")), ("files", ("b.txt", b"second\n"))]
    with (
        patch.object(jobs_module, "get_redis_store", return_value=store),
        patch.object(jobs_module, "get_queue_client", return_value=queue),
    ):
        yield lambda: TestClient(app).post("/api/v1/ingest", files=files)


def _refused(_pipe: Pipeline) -> None:
    """Redis turns the whole transaction down, as when it is out of memory."""
    msg = "OOM command not allowed"
    raise ResponseError(msg)


def _reply_lost(pipe: Pipeline, execute: Callable[..., Any] = Pipeline.execute) -> None:
    """Redis stores everything, and the connection drops before it says so."""
    execute(pipe)
    msg = "connection reset"
    raise RedisConnectionError(msg)


@pytest.mark.parametrize("failure", [_refused, _reply_lost])
def test_an_upload_that_cannot_be_saved_leaves_nothing_behind(
    store: RedisStore,
    queue: MagicMock,
    upload: Callable[[], Any],
    tmp_path: Path,
    failure: Callable[[Pipeline], None],
) -> None:
    execute = Pipeline.execute
    saves = 0

    def fail_the_save(pipe: Pipeline, *args: Any, **kwargs: Any) -> Any:
        nonlocal saves
        if any(command[0][0] == "HSET" for command in pipe.command_stack):
            saves += 1
            return failure(pipe)
        return execute(pipe, *args, **kwargs)

    with patch.object(Pipeline, "execute", fail_the_save):
        response = upload()

    assert saves == 1
    assert response.status_code == 503, response.text
    assert list(tmp_path.iterdir()) == []
    assert store._redis.keys() == []
    # Jobs are queued only as part of the transaction that saves them.
    assert all(c.kwargs["pipeline"] is not None for c in queue.enqueue.call_args_list)


def test_an_upload_that_fails_at_any_step_leaves_nothing_behind(
    store: RedisStore, upload: Callable[[], Any], tmp_path: Path
) -> None:
    """Redis refuses one round trip of the upload, each of them in turn."""
    refused = 0
    for step in range(1, 100):
        store._redis.flushdb()

        def refuse(number: int, step: int = step) -> None:
            if number == step:
                msg = "refused"
                raise ResponseError(msg)

        before = set(tmp_path.iterdir())
        with round_trips(refuse) as sent:
            response = upload()
        if sent[0] < step:  # The upload has fewer steps than this
            break
        if response.status_code == 201:  # Only an announcement was lost
            assert len(store._redis.keys("job:*")) == 2, f"step {step}"
            continue
        refused += 1
        assert response.status_code == 503, f"step {step}: {response.text}"
        assert set(tmp_path.iterdir()) == before, f"step {step}"
        assert store._redis.keys() == [], f"step {step}"
    assert step > 1
    assert refused
