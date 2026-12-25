"""Tests for the job records when something goes wrong between two machines.

A reply that Redis sent and nobody got, a run that was given up and finishes all
the same, a second gateway acting on what it read a moment ago, and machines
whose clocks disagree.

The queues are real RQ queues on an in-memory Redis.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import fakeredis
import pytest
from fakeredis.commands_mixins import server_mixin
from redis.client import Pipeline
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Queue

from rag_processor.core.config import settings
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import PipelineError
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.client import QueueClient
from rag_processor.queue.redis_store import (
    ACTIVE_JOBS_KEY,
    RedisStore,
    batch_events_key,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_real_time = time.time


class System:
    """The application's records and RQ's queues, on one in-memory Redis."""

    def __init__(self, results: Path) -> None:
        server = fakeredis.FakeServer()
        self.redis = fakeredis.FakeRedis(server=server, decode_responses=True)
        self.raw = fakeredis.FakeRedis(server=server)  # RQ needs bytes
        self.store = RedisStore(redis_client=self.redis)
        self.client = QueueClient(redis_client=self.raw)
        self.results = results
        self.pipeline = MagicMock(side_effect=self.produce)

    def produce(self, job: Job) -> PipelineResult:
        """Write a result file as a pipeline does, and name its folder."""
        path = f"{job.trace_id}/results"
        folder = self.results / path
        folder.mkdir(parents=True)
        (folder / "result.txt").write_text("result")
        return PipelineResult(path)

    def upload(self) -> tuple[Batch, Job]:
        batch = Batch(created_by_email="a@b.c", total_files=1)
        job = Job(
            batch_id=batch.batch_id,
            filename="file.pdf",
            file_path="/data/uploads/file.pdf",
            file_type="application/pdf",
            file_size_bytes=10,
        )
        jobs_module.enqueue_batch_jobs(batch, [job])
        return batch, job

    def stored(self, job: Job) -> Job:
        found = self.store.get_job(job.job_id)
        assert found is not None
        return found

    def batch_status(self, batch: Batch) -> BatchStatus:
        stored = self.store.get_batch(batch.batch_id)
        assert stored is not None
        return stored.status

    def deadline(self, job: Job) -> float | None:
        return self.redis.zscore(ACTIVE_JOBS_KEY, str(job.job_id))

    def deadline_passes(self, job: Job) -> None:
        self.redis.zadd(ACTIVE_JOBS_KEY, {str(job.job_id): 0}, xx=True)

    def queued(self) -> int:
        return len(Queue("default", connection=self.raw))


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[System]:
    monkeypatch.setattr(settings, "result_dir", str(tmp_path))
    system = System(tmp_path)
    with (
        patch.object(jobs_module, "get_redis_store", return_value=system.store),
        patch.object(jobs_module, "get_queue_client", return_value=system.client),
        patch.object(jobs_module, "run_pipeline", system.pipeline),
    ):
        yield system


def _events(event_redis: fakeredis.FakeRedis, batch: Batch) -> list[str]:
    raw = event_redis.lrange(batch_events_key(batch.batch_id), 0, -1)
    return [json.loads(item)["event_type"] for item in reversed(raw)]


# --- A reply that is lost ----------------------------------------------------


@contextmanager
def lost_reply(word: str) -> Iterator[list[bool]]:
    """Lose the reply of the first transaction that sends `word`, after it ran.

    The error is raised where redis-py reads the answer to EXEC, so its own
    handling of a lost connection takes over from there.
    """
    real: Callable[..., Any] = Pipeline.parse_response
    lost: list[bool] = []

    def parse_response(
        pipe: Pipeline, connection: Any, command_name: str, **options: Any
    ) -> Any:
        reply = real(pipe, connection, command_name, **options)
        sent = {str(arg) for args, _ in pipe.command_stack for arg in args}
        # EXEC alone answers with a list; the queued commands answer "QUEUED"
        if not lost and isinstance(reply, list) and word in sent:
            lost.append(True)
            raise RedisConnectionError("reply lost")
        return reply

    with patch.object(Pipeline, "parse_response", parse_response):
        yield lost


def test_a_claim_whose_reply_is_lost_still_runs_the_job(system: System) -> None:
    batch, job = system.upload()

    with lost_reply("started_at") as lost:
        outcome = jobs_module.process_job_task(str(job.job_id))

    assert lost, "the fault was not reached"
    assert outcome["status"] == "completed"
    assert system.stored(job).status is JobStatus.COMPLETED
    assert system.batch_status(batch) is BatchStatus.COMPLETED


def test_a_completion_whose_reply_is_lost_keeps_the_results(system: System) -> None:
    batch, job = system.upload()

    with lost_reply("result_path") as lost:
        outcome = jobs_module.process_job_task(str(job.job_id))

    assert lost, "the fault was not reached"
    assert outcome["status"] == "completed"
    stored = system.stored(job)
    assert stored.status is JobStatus.COMPLETED
    assert stored.result_path is not None
    assert (system.results / stored.result_path / "result.txt").is_file()
    assert system.batch_status(batch) is BatchStatus.COMPLETED


def test_a_failure_whose_reply_is_lost_is_still_announced(
    system: System, event_redis: fakeredis.FakeRedis
) -> None:
    batch, job = system.upload()
    system.pipeline.side_effect = PipelineError(JobErrorCode.FILE_REJECTED, "bad")

    with lost_reply("error_code") as lost:
        jobs_module.process_job_task(str(job.job_id))

    assert lost, "the fault was not reached"
    assert _events(event_redis, batch).count("job_failed") == 1
    assert system.batch_status(batch) is BatchStatus.FAILED


def test_a_retry_whose_reply_is_lost_is_reported_as_queued(system: System) -> None:
    batch, job = system.upload()
    system.pipeline.side_effect = PipelineError(JobErrorCode.INTERNAL_ERROR, "no")
    jobs_module.process_job_task(str(job.job_id))
    system.raw.delete("rq:queue:default")

    with lost_reply("attempts") as lost:
        retried = jobs_module.retry_failed_job(job.job_id)

    assert lost, "the fault was not reached"
    assert retried is not None, "the API would answer 409: only failed jobs"
    assert retried.status is JobStatus.QUEUED
    assert retried.retry_count == 1
    assert system.queued() == 1
    assert system.batch_status(batch) is BatchStatus.QUEUED


# --- A run that was given up -------------------------------------------------


def _give_up_and_retry(system: System, job: Job) -> Job:
    """Fail the running job as lost, retry it, and let a worker claim the retry."""
    assert jobs_module.fail_lost_job(str(job.job_id))
    assert system.store.requeue_failed_job(job.job_id, uuid4())
    system.store.mark_active(job.job_id, time.time() + 1000)
    assert system.store.update_job_status(job.job_id, status="processing")
    return system.stored(job)


@pytest.mark.parametrize("ends_in", ["a result", "a failure"])
def test_a_run_that_was_given_up_cannot_end_the_retry(
    system: System, ends_in: str
) -> None:
    _, job = system.upload()
    retried: list[Job] = []

    def overtaken(claimed: Job) -> PipelineResult:
        retried.append(_give_up_and_retry(system, job))
        if ends_in == "a failure":
            raise PipelineError(JobErrorCode.INTERNAL_ERROR, "late")
        return system.produce(claimed)

    system.pipeline.side_effect = overtaken

    jobs_module.process_job_task(str(job.job_id))

    stored = system.stored(job)
    assert stored.status is JobStatus.PROCESSING
    assert stored.trace_id == retried[0].trace_id
    assert stored.result_path is None
    assert system.deadline(job) is not None, "the new run must keep its deadline"
    assert not (system.results / str(job.trace_id) / "results").exists()


def test_a_second_sweeper_does_not_fail_a_retry(system: System) -> None:
    _, job = system.upload()
    system.store.mark_active(job.job_id, 0)
    system.store.update_job_status(job.job_id, status="processing")
    read_list = system.store.get_overdue_jobs

    def then_others_act(now: float) -> list[str]:
        overdue = read_list(now)
        _give_up_and_retry(system, job)  # before this sweeper gets to the job
        return overdue

    with patch.object(system.store, "get_overdue_jobs", then_others_act):
        assert jobs_module.fail_stale_jobs() == 0

    assert system.stored(job).status is JobStatus.PROCESSING


def test_a_worker_that_dies_before_the_recount_is_made_up_for(system: System) -> None:
    batch, job = system.upload()
    recount = jobs_module.update_batch_progress

    def die_after_the_result(batch_id: Any) -> None:
        if system.stored(job).status is JobStatus.COMPLETED:
            raise SystemExit
        recount(batch_id)

    with (
        patch.object(jobs_module, "update_batch_progress", die_after_the_result),
        pytest.raises(SystemExit),
    ):
        jobs_module.process_job_task(str(job.job_id))
    assert system.batch_status(batch) is BatchStatus.PROCESSING

    system.deadline_passes(job)
    jobs_module.fail_stale_jobs()

    assert system.batch_status(batch) is BatchStatus.COMPLETED
    assert system.stored(job).status is JobStatus.COMPLETED
    assert system.deadline(job) is None


# --- Clocks that disagree ----------------------------------------------------


@pytest.fixture
def redis_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the fake Redis a clock of its own, apart from the machine's."""
    monkeypatch.setattr(server_mixin, "time", SimpleNamespace(time=_real_time))


@contextmanager
def machine_clock(offset: float) -> Iterator[None]:
    with patch("time.time", lambda: _real_time() + offset):
        yield


@pytest.mark.parametrize(("worker", "gateway"), [(0, 7200), (-7200, 0)])
def test_clocks_that_disagree_do_not_fail_a_running_job(
    system: System, redis_clock: None, worker: int, gateway: int
) -> None:
    _, job = system.upload()
    failed: list[int] = []

    def sweep_meanwhile(claimed: Job) -> PipelineResult:
        with machine_clock(gateway):
            failed.append(jobs_module.fail_stale_jobs())
        return system.produce(claimed)

    system.pipeline.side_effect = sweep_meanwhile

    with machine_clock(worker):
        jobs_module.process_job_task(str(job.job_id))

    assert failed == [0]
    assert system.stored(job).status is JobStatus.COMPLETED


def test_gateways_whose_clocks_disagree_share_the_grace_period(
    system: System, redis_clock: None
) -> None:
    _, job = system.upload()
    system.raw.lpop("rq:queue:default")  # a worker is just taking it

    assert jobs_module.fail_unstarted_jobs() == 0
    with machine_clock(jobs_module.UNSTARTED_GRACE_SECONDS * 2):
        assert jobs_module.fail_unstarted_jobs() == 0, "milliseconds have passed"

    assert system.stored(job).status is JobStatus.QUEUED
