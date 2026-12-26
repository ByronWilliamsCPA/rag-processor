"""Tests for jobs that leave their queue without ever starting.

A worker that stops right after taking a job leaves it in no queue and no
registry, and nothing would start it. Such a job must end up failed and
retryable, while a job that the queue still has is never touched, however long it
has waited.

The queues here are real RQ queues and workers on an in-memory Redis.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import fakeredis
import pytest
from redis.client import Pipeline
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from rq import Queue, SimpleWorker
from rq.registry import DeferredJobRegistry, StartedJobRegistry

from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus, Priority
from rag_processor.models.job import Pipeline as Route
from rag_processor.models.job_errors import JobErrorCode, is_retryable
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue import sweeper as sweeper_module
from rag_processor.queue import worker as worker_module
from rag_processor.queue.client import (
    ALL_QUEUES,
    PRIORITY_QUEUE_MAP,
    RECORDING_QUEUES,
    QueueClient,
    parse_run_id,
    run_id,
)
from rag_processor.queue.redis_store import (
    ACTIVE_JOBS_KEY,
    WAITING_JOBS_KEY,
    RedisStore,
    batch_events_key,
)
from tests.unit.round_trips import round_trips

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from rq.job import Job as RQJob

GRACE = jobs_module.UNSTARTED_GRACE_SECONDS
A_YEAR = 365 * 86_400


class System:
    """The application's records and RQ's queues, on one in-memory Redis."""

    def __init__(self) -> None:
        server = fakeredis.FakeServer()
        self.redis = fakeredis.FakeRedis(server=server, decode_responses=True)
        self.raw = fakeredis.FakeRedis(server=server)  # RQ needs bytes
        self.store = RedisStore(redis_client=self.redis)
        self.client = QueueClient(redis_client=self.raw)
        self.pipeline = MagicMock(return_value=PipelineResult("trace/results"))
        self.ahead = 0.0  # Seconds the recovery pass thinks have gone by

    def queues(self, *names: str) -> list[Queue]:
        return [Queue(name, connection=self.raw) for name in names or ALL_QUEUES]

    def upload(
        self,
        *names: str,
        priority: Priority = Priority.NORMAL,
        routed_to: Route = Route.DOC_PROCESSING,
    ) -> tuple[Batch, list[Job]]:
        batch = Batch(created_by_email="a@b.c", total_files=len(names))
        jobs = [
            Job(
                batch_id=batch.batch_id,
                filename=name,
                file_path=f"/data/uploads/{name}",
                file_type="application/pdf",
                file_size_bytes=10,
                priority=priority,
                routed_to=routed_to,
            )
            for name in names
        ]
        jobs_module.enqueue_batch_jobs(batch, jobs)
        return batch, jobs

    def take(self, *queues: str) -> tuple[RQJob, Queue]:
        """Take the next job off the queues as a worker does, and no more."""
        # fakeredis has no INFO, so RQ would think it too old to move a job to
        # the intermediate list, as it does for a worker of a single queue.
        with patch("rq.queue.get_version", return_value=(7, 0, 0)):
            taken = Queue.dequeue_any(self.queues(*queues), None, connection=self.raw)
        assert taken is not None
        return taken

    def worker(self, queue: Queue) -> SimpleWorker:
        return SimpleWorker(
            [queue],
            connection=self.raw,
            exception_handlers=[worker_module.on_job_failure],
        )

    def run(self, rq_job: RQJob, queue: Queue) -> None:
        """Carry on with a taken job: RQ records it as started and runs it."""
        self.worker(queue).execute_job(rq_job, queue)

    def sweep(self, after: float = 0) -> int:
        self.ahead += after
        return jobs_module.fail_unstarted_jobs()

    def state(self, job: Job) -> tuple[str, str | None]:
        stored = self.store.get_job(job.job_id)
        assert stored is not None
        return stored.status.value, stored.error_code

    def batch_status(self, batch: Batch) -> BatchStatus:
        stored = self.store.get_batch(batch.batch_id)
        assert stored is not None
        return stored.status

    def watched(self) -> dict[str, float]:
        return self.store.get_waiting_runs()

    def queued_entries(self) -> int:
        return sum(len(queue) for queue in self.queues())


@pytest.fixture
def system(monkeypatch: pytest.MonkeyPatch) -> Iterator[System]:
    system = System()
    # Only the clock the sweeper reads moves: the records must not expire with it.
    monkeypatch.setattr(system.store, "server_time", lambda: time.time() + system.ahead)
    with (
        patch.object(jobs_module, "get_redis_store", return_value=system.store),
        patch.object(jobs_module, "get_queue_client", return_value=system.client),
        patch.object(jobs_module, "run_pipeline", system.pipeline),
    ):
        yield system


def _run(job: Job) -> str:
    return run_id(job.job_id, job.trace_id)


def _events(event_redis: fakeredis.FakeRedis, batch: Batch) -> list[str]:
    raw = event_redis.lrange(batch_events_key(batch.batch_id), 0, -1)
    return [json.loads(item)["event_type"] for item in reversed(raw)]


# --- A job that is lost ------------------------------------------------------


def test_a_job_lost_after_it_was_taken_is_failed_and_can_be_retried(
    system: System, event_redis: fakeredis.FakeRedis
) -> None:
    batch, (job,) = system.upload("lost.pdf")
    system.take()  # ... and the worker is gone

    assert system.sweep() == 0, "one look is not enough"
    assert system.sweep(after=GRACE - 5) == 0, "too soon"
    assert system.state(job) == ("queued", None)
    assert system.sweep(after=10) == 1
    assert system.sweep(after=A_YEAR) == 0

    assert system.state(job) == ("failed", "not_started")
    assert is_retryable(JobErrorCode.NOT_STARTED.value)
    assert system.batch_status(batch) is BatchStatus.FAILED
    assert _events(event_redis, batch)[-2:] == ["job_failed", "batch_failed"]
    assert system.watched() == {}

    assert jobs_module.retry_failed_job(job.job_id) is not None
    assert system.sweep() == 0
    assert system.sweep(after=A_YEAR) == 0, "it is on the queue again"
    system.run(*system.take())
    assert system.state(job) == ("completed", None)


def test_a_job_rq_takes_off_a_single_queue_workers_list_is_failed(
    system: System,
) -> None:
    """RQ's own cleanup drops such a job without telling the application."""
    _, (job,) = system.upload("stuck.pdf")
    rq_job, queue = system.take("default")
    assert system.raw.llen(queue.intermediate_queue_key) == 1

    queue.intermediate_queue.cleanup(system.worker(queue), queue)
    system.raw.set(
        queue.intermediate_queue.get_first_seen_key(rq_job.id),
        time.time() - 3600,
    )
    queue.intermediate_queue.cleanup(system.worker(queue), queue)

    assert system.raw.llen(queue.intermediate_queue_key) == 0
    assert system.state(job) == ("queued", None)
    system.sweep()
    assert system.sweep(after=GRACE + 1) == 1
    assert system.state(job) == ("failed", "not_started")


def test_a_job_whose_record_is_gone_is_forgotten(system: System) -> None:
    _, (job,) = system.upload("gone.pdf")
    system.take()
    system.redis.delete(f"job:{job.job_id}")

    assert system.sweep(after=A_YEAR) == 0
    assert system.watched() == {}


def test_a_failure_that_was_interrupted_is_finished(system: System) -> None:
    batch, (job,) = system.upload("half.pdf")
    system.take()
    system.store.update_job_status(job.job_id, status="failed")

    assert system.sweep() == 0

    assert system.batch_status(batch) is BatchStatus.FAILED
    assert system.watched() == {}


# --- A job that must not be touched ------------------------------------------


def _waiting(_system: System) -> None:
    """Nobody has taken it: a long backlog, or no worker yet."""


def _taken_by_a_single_queue_worker(system: System) -> None:
    system.take(*(name for name in ALL_QUEUES if system.queues(name)[0].count))


def _running(system: System) -> None:
    rq_job, queue = system.take()
    system.worker(queue).prepare_execution(rq_job)


def _waiting_for_a_retry_delay(system: System) -> None:
    rq_job, queue = system.take()
    queue.schedule_job(rq_job, datetime.now(tz=UTC) + timedelta(days=1))


def _waiting_for_another_job(system: System) -> None:
    rq_job, queue = system.take()
    DeferredJobRegistry(queue=queue).add(rq_job, ttl=-1)


@pytest.mark.parametrize(
    "put",
    [
        _waiting,
        _taken_by_a_single_queue_worker,
        _running,
        _waiting_for_a_retry_delay,
        _waiting_for_another_job,
    ],
)
@pytest.mark.parametrize("routed_to", [Route.DOC_PROCESSING, Route.TRANSCRIPTION])
@pytest.mark.parametrize("priority", list(Priority))
def test_a_job_the_queue_has_is_never_failed(
    system: System,
    put: Callable[[System], None],
    priority: Priority,
    routed_to: Route,
) -> None:
    """Whichever of the queues it waits in: the sweeper must know them all."""
    batch, jobs = system.upload(
        *(f"file-{i}.pdf" for i in range(5)), priority=priority, routed_to=routed_to
    )
    name = PRIORITY_QUEUE_MAP[priority]
    if routed_to is Route.TRANSCRIPTION:
        name = RECORDING_QUEUES[name]
    assert [queue.name for queue in system.queues() if queue.count] == [name]
    put(system)

    for _ in range(3):
        assert system.sweep(after=A_YEAR) == 0

    assert [system.state(job) for job in jobs] == [("queued", None)] * 5
    assert system.batch_status(batch) is BatchStatus.QUEUED
    assert set(system.watched().values()) == {0}


def test_a_lost_recording_is_retried_on_a_queue_for_recordings(
    system: System,
) -> None:
    _, (job,) = system.upload("talk.wav", routed_to=Route.TRANSCRIPTION)
    _, queue = system.take()
    assert queue.name == "recordings-default"
    assert system.sweep() == 0
    assert system.sweep(after=GRACE + 1) == 1

    assert jobs_module.retry_failed_job(job.job_id) is not None

    assert [queue.name for queue in system.queues() if queue.count] == [
        "recordings-default"
    ]
    assert system.sweep(after=A_YEAR) == 0
    assert system.state(job) == ("queued", None)


def test_a_job_that_turns_up_again_starts_over(system: System) -> None:
    """The grace period counts only while the job stays missing."""
    _, (job,) = system.upload("back.pdf")
    rq_job, queue = system.take()
    system.sweep()
    assert system.watched()[_run(job)] > 0

    queue.push_job_id(rq_job.id)
    assert system.sweep(after=A_YEAR) == 0

    assert system.watched() == {_run(job): 0}


def test_a_job_queued_again_by_an_earlier_release_is_not_judged(
    system: System,
) -> None:
    """During an upgrade: its retry is a new run that the set does not name."""
    _, (job,) = system.upload("mixed.pdf")
    system.take()
    system.store.update_job_status(job.job_id, status="failed")
    assert system.store.requeue_failed_job(job.job_id, uuid4())
    system.queues("default")[0].enqueue("os.getcwd")  # Under a random ID

    assert system.sweep(after=A_YEAR) == 0
    assert system.sweep(after=A_YEAR) == 0

    assert system.state(job) == ("queued", None)
    assert system.watched() == {}


def test_records_that_were_never_tracked_are_left_alone(system: System) -> None:
    """As left by an earlier release, whose queue entries have random IDs."""
    batch = Batch(created_by_email="a@b.c", total_files=1)
    job = Job(
        batch_id=batch.batch_id,
        filename="old.pdf",
        file_path="/data/uploads/old.pdf",
        file_type="application/pdf",
        file_size_bytes=10,
    )
    system.store.save_batch(batch)
    system.store.save_job(job)

    assert system.sweep(after=A_YEAR) == 0
    assert system.sweep(after=A_YEAR) == 0
    assert system.state(job) == ("queued", None)


# --- Races -------------------------------------------------------------------


def test_a_stalled_worker_that_wakes_during_the_check_runs_the_job_once_or_never(
    system: System, event_redis: fakeredis.FakeRedis
) -> None:
    """The worker resumes before any one step of the pass that would fail it."""
    outcomes = set()
    for step in range(1, 100):
        system.redis.flushall()
        event_redis.flushall()
        system.pipeline.reset_mock()
        batch, (job,) = system.upload("race.pdf")
        taken = system.take()
        system.sweep()
        woke = []

        def wake(
            number: int,
            step: int = step,
            taken: Any = taken,
            woke: list[bool] = woke,
        ) -> None:
            if number == step:
                woke.append(True)
                system.run(*taken)

        system.ahead += GRACE + 1
        with round_trips(wake):
            failed = system.sweep()
        if not woke:  # The pass has fewer steps than this
            break

        status, _ = system.state(job)
        ran = system.pipeline.call_count
        outcomes.add(status)
        assert (status, ran, failed) in {("completed", 1, 0), ("failed", 0, 1)}
        assert ("job_failed" in _events(event_redis, batch)) is (status == "failed")
        assert system.batch_status(batch).value == status
        assert system.watched() == {}
    assert outcomes == {"completed", "failed"}


def test_a_worker_taking_the_job_during_the_pass_does_not_get_it_failed(
    system: System,
) -> None:
    for take_at in range(1, 10):
        for record_at in range(take_at, take_at + 4):
            system.redis.flushall()
            _, (job,) = system.upload("taken.pdf")
            taken: list[tuple[RQJob, Queue]] = []
            recorded = []

            def act(
                number: int,
                take_at: int = take_at,
                record_at: int = record_at,
                taken: list[tuple[RQJob, Queue]] = taken,
                recorded: list[bool] = recorded,
            ) -> None:
                if number == take_at:
                    taken.append(system.take())
                if number == record_at and taken:
                    rq_job, queue = taken[0]
                    system.worker(queue).prepare_execution(rq_job)
                    recorded.append(True)

            with round_trips(act):
                assert system.sweep() == 0
            if taken and not recorded:
                act(record_at)

            assert system.sweep(after=GRACE + 1) == 0
            assert system.state(job) == ("queued", None), (take_at, record_at)


def test_a_worker_claiming_during_the_pass_keeps_its_deadline(
    system: System,
) -> None:
    """The deadline is what finds the job if that worker dies too."""
    claims = 0
    for claim_at in range(1, 100):
        system.redis.flushall()
        _, (job,) = system.upload("claim.pdf")
        system.take()
        system.sweep()
        claimed: list[bool] = []

        def claim(
            number: int,
            claim_at: int = claim_at,
            job: Job = job,
            claimed: list[bool] = claimed,
        ) -> None:
            # What process_job_task does, up to where it starts to work
            if number == claim_at:
                system.store.mark_active(job.job_id, time.time() + 600)
                claimed.append(
                    system.store.update_job_status(
                        job.job_id,
                        status="processing",
                        expected_status=(JobStatus.QUEUED,),
                    )
                )

        system.ahead += GRACE + 1
        with round_trips(claim):
            system.sweep()
        if not claimed:
            break

        if claimed[0]:
            claims += 1
            assert system.state(job) == ("processing", None), claim_at
            assert system.redis.zscore(ACTIVE_JOBS_KEY, str(job.job_id)), claim_at
    assert claims


def test_a_late_delivery_of_the_old_run_does_not_run_the_retry(
    system: System,
) -> None:
    _, (job,) = system.upload("late.pdf")
    stalled = system.take()
    system.sweep()
    assert system.sweep(after=GRACE + 1) == 1
    assert jobs_module.retry_failed_job(job.job_id) is not None

    system.run(*stalled)

    system.pipeline.assert_not_called()
    assert system.state(job) == ("queued", None)
    system.run(*system.take())
    system.pipeline.assert_called_once()
    assert system.state(job) == ("completed", None)


@pytest.mark.parametrize("noticed", ["abandoned", "killed"])
def test_a_late_word_about_the_old_run_leaves_the_retry_waiting(
    system: System, noticed: str
) -> None:
    """RQ can find a dead worker's job long after the user has retried it."""
    _, (job,) = system.upload("abandoned.pdf")
    rq_job, queue = system.take()
    system.worker(queue).prepare_execution(rq_job)
    jobs_module.fail_lost_job(str(job.job_id))  # The deadline passed
    assert jobs_module.retry_failed_job(job.job_id) is not None

    if noticed == "abandoned":
        StartedJobRegistry(queue=queue).cleanup(
            time.time() + A_YEAR, exception_handlers=[worker_module.on_job_failure]
        )
    else:
        worker_module.on_work_horse_killed(rq_job, 1, 9, None)

    assert system.state(job) == ("queued", None)
    assert system.queued_entries() == 1


def test_a_retry_drops_the_deadline_of_the_failed_run(system: System) -> None:
    _, (job,) = system.upload("deadline.pdf")
    system.take()
    system.store.update_job_status(job.job_id, status="failed")
    system.store.mark_active(job.job_id, 0)

    assert jobs_module.retry_failed_job(job.job_id) is not None

    assert system.redis.zcard(ACTIVE_JOBS_KEY) == 0
    assert jobs_module.fail_stale_jobs() == 0
    assert system.state(job) == ("queued", None)


def test_a_record_from_before_runs_had_an_id_can_still_be_claimed_and_failed(
    system: System,
) -> None:
    _, (first, second) = system.upload("one.pdf", "two.pdf")
    for job in (first, second):
        system.redis.hdel(f"job:{job.job_id}", "trace_id")

    jobs_module.process_job_task(str(first.job_id))
    assert jobs_module.fail_lost_job(str(second.job_id)) is True

    assert system.state(first) == ("completed", None)
    assert system.state(second) == ("failed", "worker_lost")


# --- Queueing ----------------------------------------------------------------


def _dies_at(call: int) -> Any:
    """End the process, as far as the code can tell, at the Nth enqueue."""
    enqueue = QueueClient.enqueue
    calls = []

    def dying(client: QueueClient, *args: Any, **kwargs: Any) -> Any:
        calls.append(True)
        if len(calls) == call:
            raise KeyboardInterrupt  # Not an Exception, so nothing cleans up
        return enqueue(client, *args, **kwargs)

    return patch.object(QueueClient, "enqueue", dying)


def test_a_process_that_dies_while_queueing_an_upload_leaves_no_half_of_it(
    system: System,
) -> None:
    with _dies_at(2), pytest.raises(KeyboardInterrupt):
        system.upload("one.pdf", "two.pdf", "three.pdf")

    assert system.redis.keys("job:*") == []
    assert system.queued_entries() == 0
    assert system.watched() == {}


def _failed_job(system: System) -> tuple[Batch, Job]:
    batch, (job,) = system.upload("again.pdf")
    system.take()
    system.store.update_job_status(job.job_id, status="failed", error_code="timeout")
    system.store.refresh_batch_progress(batch.batch_id)
    system.redis.delete(WAITING_JOBS_KEY)
    return batch, job


def test_a_process_that_dies_while_queueing_a_retry_leaves_the_job_failed(
    system: System,
) -> None:
    _, job = _failed_job(system)

    with _dies_at(1), pytest.raises(KeyboardInterrupt):
        jobs_module.retry_failed_job(job.job_id)

    assert system.state(job) == ("failed", "timeout")
    assert system.queued_entries() == 0


def test_a_retry_the_queue_refuses_keeps_the_reason_of_the_failure(
    system: System,
) -> None:
    _, job = _failed_job(system)

    with (
        patch.object(QueueClient, "enqueue", side_effect=RedisConnectionError("down")),
        pytest.raises(RedisConnectionError),
    ):
        jobs_module.retry_failed_job(job.job_id)

    stored = system.store.get_job(job.job_id)
    assert stored is not None
    assert (stored.status, stored.error_code) == (JobStatus.FAILED, "timeout")
    assert (stored.retry_count, stored.previous_attempts) == (0, [])


def test_only_a_failed_job_is_queued_again(system: System) -> None:
    _, (job,) = system.upload("waiting.pdf")

    assert jobs_module.retry_failed_job(job.job_id) is None
    assert jobs_module.retry_failed_job(uuid4()) is None
    assert system.queued_entries() == 1


@pytest.mark.parametrize("reply", ["refused", "lost"])
def test_an_upload_that_fails_to_save_leaves_nothing_on_a_queue(
    system: System, reply: str
) -> None:
    execute = Pipeline.execute

    def fail_the_save(pipe: Pipeline, *args: Any, **kwargs: Any) -> Any:
        if not any(command[0][0] == "RPUSH" for command in pipe.command_stack):
            return execute(pipe, *args, **kwargs)
        if reply == "lost":  # Redis stored it all, and then the line dropped
            execute(pipe, *args, **kwargs)
            msg = "connection reset"
            raise RedisConnectionError(msg)
        msg = "OOM command not allowed"
        raise ResponseError(msg)

    with (
        patch.object(Pipeline, "execute", fail_the_save),
        pytest.raises((ResponseError, RedisConnectionError)),
    ):
        system.upload("one.pdf", "two.pdf")

    assert system.queued_entries() == 0
    assert system.redis.keys("job:*") == []
    assert system.redis.keys("rq:job:*") == []
    assert system.watched() == {}


def test_queue_entries_name_the_job_and_the_run(system: System) -> None:
    _, (job,) = system.upload("named.pdf")

    rq_job, _ = system.take()

    assert rq_job.id == _run(job)
    assert parse_run_id(rq_job.id) == (str(job.job_id), str(job.trace_id))
    assert parse_run_id(str(uuid4()))[1] is None


def test_a_claim_and_a_delete_stop_the_watching(system: System) -> None:
    batch, (first, second) = system.upload("one.pdf", "two.pdf")
    assert set(system.watched()) == {_run(first), _run(second)}

    system.run(*system.take())
    assert set(system.watched()) == {_run(second)}

    system.store.delete_batch(batch.batch_id)
    assert system.watched() == {}


# --- Settings ----------------------------------------------------------------


def test_the_grace_period_outlasts_a_worker_waiting_for_redis() -> None:
    assert GRACE >= 3 * worker_module.REDIS_OUTAGE_SECONDS


def test_the_gateway_looks_for_jobs_that_never_started() -> None:
    async def run() -> None:
        looked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def look() -> int:
            loop.call_soon_threadsafe(looked.set)
            return 0

        with (
            patch.object(sweeper_module, "fail_stale_jobs", return_value=0),
            patch.object(sweeper_module, "fail_unstarted_jobs", side_effect=look),
            patch.object(sweeper_module, "remove_expired_files", return_value=0),
            patch.object(sweeper_module, "prune_batch_lists", return_value=0),
        ):
            sweeper = sweeper_module.StaleJobSweeper(interval_seconds=60)
            sweeper.start()
            await asyncio.wait_for(looked.wait(), timeout=5)
            await sweeper.stop()

    asyncio.run(run())
