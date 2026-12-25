"""Tests for the worker entrypoint and what it does when workers die."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import fakeredis
import pytest
import redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.retry import Retry
from rq import Queue, worker_registration
from rq.exceptions import AbandonedJobError
from rq.registry import StartedJobRegistry

from rag_processor.core.exceptions import ConfigurationError
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue import worker
from rag_processor.queue.redis_store import RedisStore, batch_events_key

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def entrypoint() -> Iterator[SimpleNamespace]:
    """`main()` without a Redis server, a real worker or new logging settings."""
    with (
        patch.object(worker, "PipelineWorker") as worker_class,
        patch.object(worker, "setup_logging") as setup,
        patch.object(worker, "get_redis_client") as client,
        patch.object(worker, "init_sentry", return_value=False) as sentry,
    ):
        yield SimpleNamespace(
            worker=worker_class, setup=setup, client=client, sentry=sentry
        )


def test_runs_all_queues_by_priority(entrypoint: SimpleNamespace) -> None:
    worker.main(["--burst"])

    # Recordings too: a worker started without arguments is all some people run.
    assert entrypoint.worker.call_args.args[0] == [
        "high",
        "recordings-high",
        "default",
        "recordings-default",
        "low",
        "recordings-low",
    ]
    entrypoint.worker.return_value.work.assert_called_once_with(
        burst=True, with_scheduler=True
    )
    entrypoint.setup.assert_called_once()
    entrypoint.sentry.assert_called_once_with("worker")


@pytest.mark.parametrize(
    ("given", "served"),
    [
        # A priority means its recordings too, as before they had a queue.
        (["--queues", "high"], ["high", "recordings-high"]),
        (
            ["--queues", "low", "high"],
            ["high", "recordings-high", "low", "recordings-low"],
        ),
        (
            ["--queues", "high", "default", "low"],
            [
                "high",
                "recordings-high",
                "default",
                "recordings-default",
                "low",
                "recordings-low",
            ],
        ),
        (["--no-recordings"], ["high", "default", "low"]),
        (["--queues", "low", "high", "--no-recordings"], ["high", "low"]),
    ],
)
def test_the_queues_can_be_chosen(
    entrypoint: SimpleNamespace, given: list[str], served: list[str]
) -> None:
    worker.main(given)

    assert entrypoint.worker.call_args.args[0] == served


@pytest.mark.parametrize("name", ["urgent", "recordings-default"])
def test_an_unknown_queue_is_refused(entrypoint: SimpleNamespace, name: str) -> None:
    with pytest.raises(SystemExit):
        worker.main(["--queues", name])

    entrypoint.worker.assert_not_called()


def test_the_worker_looks_for_abandoned_jobs(entrypoint: SimpleNamespace) -> None:
    worker.main([])

    options = entrypoint.worker.call_args.kwargs
    assert options["exception_handlers"] == [worker.on_job_failure]
    assert options["work_horse_killed_handler"] is worker.on_work_horse_killed
    assert options["maintenance_interval"] == worker.MAINTENANCE_INTERVAL_SECONDS


def test_does_not_start_with_a_broken_config(entrypoint: SimpleNamespace) -> None:
    with (
        patch.object(
            worker, "get_pipeline_config", side_effect=ConfigurationError("broken")
        ),
        pytest.raises(ConfigurationError),
    ):
        worker.main([])

    entrypoint.worker.assert_not_called()


class TestRedisOutage:
    """A worker has to outlive a Redis restart, and its job with it."""

    def test_both_pools_retry(self) -> None:
        clients = {decode: redis.Redis() for decode in (True, False)}
        with patch.object(
            worker,
            "get_redis_client",
            side_effect=lambda *, decode_responses: clients[decode_responses],
        ):
            worker._retry_redis_commands()

        for client in clients.values():
            retry = client.connection_pool.connection_kwargs["retry"]
            assert isinstance(retry, Retry)
            assert retry.get_retries() == worker.REDIS_RETRIES

    def test_the_retries_last_as_long_as_stated(self) -> None:
        client = redis.Redis()
        with patch.object(worker, "get_redis_client", return_value=client):
            worker._retry_redis_commands()

        backoff = client.connection_pool.connection_kwargs["retry"]._backoff
        waited = sum(backoff.compute(n) for n in range(1, worker.REDIS_RETRIES + 1))
        assert waited == worker.REDIS_OUTAGE_SECONDS

    @pytest.mark.parametrize("through_a_pipeline", [False, True])
    def test_a_worker_is_registered_again_after_a_long_outage(
        self, through_a_pipeline: bool
    ) -> None:
        connection = fakeredis.FakeRedis()
        runner = worker.PipelineWorker(["high", "default"], connection=connection)
        runner.register_birth()
        runner.set_state("idle")
        # The record expired during the outage, and another worker's maintenance
        # run took it off the lists.
        connection.delete(runner.key)
        for name in runner.queue_names():
            worker_registration.clean_worker_registry(
                Queue(name, connection=connection)
            )
        assert connection.smembers("rq:workers") == set()

        if through_a_pipeline:
            with connection.pipeline() as pipeline:
                runner.heartbeat(90, pipeline=pipeline)
                replies = pipeline.execute()
            # RQ reads the first reply to see that the record had expired.
            assert replies[0] == 1
        else:
            runner.heartbeat()

        member = {runner.key.encode()}
        for key in ("rq:workers", "rq:workers:high", "rq:workers:default"):
            assert connection.smembers(key) == member, key
        assert connection.hget(runner.key, "state") == b"idle"
        assert connection.hget(runner.key, "queues") == b"high,default"
        assert connection.hexists(runner.key, "birth")
        assert connection.hexists(runner.key, "hostname")
        assert connection.ttl(runner.key) > 0

    def test_a_running_job_outlasts_an_outage(self) -> None:
        """Else another worker would fail a job that is still running."""
        connection = fakeredis.FakeRedis()
        runner = worker.PipelineWorker(["default"], connection=connection)
        running = SimpleNamespace(timeout=7200)

        ttl = runner.get_heartbeat_ttl(running)  # type: ignore[arg-type]

        assert ttl > runner.job_monitoring_interval + worker.REDIS_OUTAGE_SECONDS


@pytest.fixture
def store() -> Iterator[RedisStore]:
    """The application's records, in memory."""
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake),
        patch.object(worker, "get_redis_store", return_value=fake),
    ):
        yield fake


def _processing_job(store: RedisStore) -> tuple[Batch, Job]:
    """Store a batch with one job that a worker has claimed."""
    batch = Batch(created_by_email="jane@example.com", total_files=1)
    store.save_batch(batch)
    job = Job(
        batch_id=batch.batch_id,
        filename="board minutes.pdf",
        file_path="/data/uploads/x.pdf",
        file_type="application/pdf",
        file_size_bytes=10,
        status=JobStatus.PROCESSING,
    )
    store.save_job(job)
    store.mark_active(job.job_id, time.time() + 7000)
    return batch, job


def _failures(event_redis: fakeredis.FakeRedis, batch: Batch) -> int:
    events = event_redis.lrange(batch_events_key(batch.batch_id), 0, -1)
    return sum('"job_failed"' in str(event) for event in events)


def _state(store: RedisStore, job: Job) -> tuple[str, str | None]:
    stored = store.get_job(job.job_id)
    assert stored is not None
    return stored.status.value, stored.error_code


class TestAWorkerThatDies:
    def _start_in_rq(
        self, connection: fakeredis.FakeRedis, job: Job
    ) -> tuple[str, StartedJobRegistry]:
        """Put the job where RQ keeps it while a worker runs it."""
        queue = Queue("default", connection=connection)
        rq_job = queue.enqueue(
            jobs_module.process_job_task, str(job.job_id), job_timeout=7200
        )
        worker.PipelineWorker([queue], connection=connection).prepare_execution(rq_job)
        return rq_job.id, StartedJobRegistry("default", connection=connection)

    def test_its_job_is_failed_by_the_next_maintenance_run(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, job = _processing_job(store)
        connection = fakeredis.FakeRedis()
        _, registry = self._start_in_rq(connection, job)

        # No heartbeat since: the worker is gone.
        registry.cleanup(
            time.time() + 10_000, exception_handlers=[worker.on_job_failure]
        )

        assert _state(store, job) == ("failed", "worker_lost")
        assert _failures(event_redis, batch) == 1
        saved = store.get_batch(batch.batch_id)
        assert saved is not None
        assert saved.status == BatchStatus.FAILED

    def test_a_job_is_left_alone_while_its_heartbeat_lasts(
        self, store: RedisStore
    ) -> None:
        _, job = _processing_job(store)
        connection = fakeredis.FakeRedis()
        _, registry = self._start_in_rq(connection, job)

        # RQ's own heartbeat lasts 90 seconds; the margin covers an outage.
        registry.cleanup(
            time.time() + 90 + worker.HEARTBEAT_MARGIN_SECONDS - 10,
            exception_handlers=[worker.on_job_failure],
        )

        assert _state(store, job) == ("processing", None)

    @pytest.mark.parametrize("error", [AbandonedJobError, RedisConnectionError])
    def test_a_job_rq_gives_up_on_is_failed(
        self, store: RedisStore, error: type[Exception]
    ) -> None:
        _, job = _processing_job(store)
        rq_job = SimpleNamespace(id="r1", args=(str(job.job_id),), retries_left=None)

        assert worker.on_job_failure(rq_job, error, error(), None) is True  # type: ignore[arg-type]

        assert _state(store, job) == ("failed", "worker_lost")

    def test_a_job_that_will_run_again_is_left_alone(self, store: RedisStore) -> None:
        _, job = _processing_job(store)
        rq_job = SimpleNamespace(id="r1", args=(str(job.job_id),), retries_left=2)

        worker.on_job_failure(rq_job, AbandonedJobError, AbandonedJobError(), None)  # type: ignore[arg-type]

        assert _state(store, job) == ("processing", None)

    def test_a_finished_job_keeps_its_outcome(self, store: RedisStore) -> None:
        _, job = _processing_job(store)
        store.update_job_status(job.job_id, status=JobStatus.COMPLETED.value)
        rq_job = SimpleNamespace(id="r1", args=(str(job.job_id),), retries_left=None)

        worker.on_job_failure(rq_job, AbandonedJobError, AbandonedJobError(), None)  # type: ignore[arg-type]

        assert _state(store, job) == ("completed", None)

    @pytest.mark.parametrize("handler", ["killed", "gave up"])
    def test_a_redis_error_does_not_stop_the_worker(self, handler: str) -> None:
        rq_job = SimpleNamespace(id="r1", args=("job-1",), retries_left=None)
        with patch.object(
            worker, "fail_lost_job", side_effect=RedisConnectionError("down")
        ):
            if handler == "killed":
                worker.on_work_horse_killed(rq_job, 1, 9, None)  # type: ignore[arg-type]
            else:
                worker.on_job_failure(rq_job, ValueError, ValueError(), None)  # type: ignore[arg-type]

    def test_an_rq_job_without_arguments_is_ignored(self) -> None:
        rq_job = SimpleNamespace(id="r1", args=(), retries_left=None)
        with patch.object(worker, "fail_lost_job") as fail:
            worker.on_job_failure(rq_job, ValueError, ValueError(), None)  # type: ignore[arg-type]

        fail.assert_not_called()


def test_killed_job_is_failed_at_once() -> None:
    with patch.object(worker, "fail_lost_job") as fail:
        worker.on_work_horse_killed(
            SimpleNamespace(id="r1", args=("job-1",)),  # type: ignore[arg-type]
            1,
            9,
            None,
        )

    fail.assert_called_once_with("job-1", None)


class TestSeveralWorkers:
    """Only one of them may record what became of a job."""

    def test_racing_reports_of_a_lost_job_fail_it_once(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        batch, job = _processing_job(store)

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(jobs_module.fail_lost_job, [str(job.job_id)] * 32))

        assert results.count(True) == 1
        assert _failures(event_redis, batch) == 1

    def test_sweepers_racing_count_each_overdue_job_once(
        self, store: RedisStore, event_redis: fakeredis.FakeRedis
    ) -> None:
        jobs = [_processing_job(store) for _ in range(6)]
        for _, job in jobs:
            store.mark_active(job.job_id, time.time() - 1)

        with ThreadPoolExecutor(4) as pool:
            counts = list(pool.map(lambda _: jobs_module.fail_stale_jobs(), range(8)))

        assert sum(counts) == len(jobs)
        assert [_failures(event_redis, batch) for batch, _ in jobs] == [1] * len(jobs)


class TestWhatIsKeptOutOfReports:
    def test_the_file_name_and_the_uploader(self, store: RedisStore) -> None:
        _, job = _processing_job(store)
        rq_job = SimpleNamespace(args=(str(job.job_id),))

        assert worker._personal_values(rq_job) == (  # type: ignore[arg-type]
            "board minutes.pdf",
            "board minutes",
            "jane@example.com",
        )

    @pytest.mark.parametrize("args", [(), ("no-such-job",)])
    def test_nothing_for_an_unknown_job(
        self, store: RedisStore, args: tuple[str, ...]
    ) -> None:
        assert worker._personal_values(SimpleNamespace(args=args)) == ()  # type: ignore[arg-type]

    def test_nothing_without_redis(self) -> None:
        with patch.object(
            worker, "get_redis_store", side_effect=RedisConnectionError("down")
        ):
            assert worker._personal_values(SimpleNamespace(args=("j",))) == ()  # type: ignore[arg-type]
