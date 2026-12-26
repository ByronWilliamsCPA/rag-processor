"""The roll of workers: a worker that stops without being told to is noticed."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import fakeredis
import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Queue
from rq.exceptions import StopRequested
from rq.timeouts import HorseMonitorTimeoutException

from rag_processor import metrics
from rag_processor.core.config import settings
from rag_processor.core.sentry import _log_summary
from rag_processor.main import create_app
from rag_processor.queue import roster, worker
from rag_processor.queue.client import queues_for

if TYPE_CHECKING:
    from collections.abc import Iterator

# The lists that `worker`, `worker --queues high` and `worker --no-recordings` get
GENERAL = queues_for()
PRIORITY = queues_for(["high"])
DOCUMENTS = queues_for(recordings=False)

# As they are written on the roll
G, P, D = (",".join(queues) for queues in (GENERAL, PRIORITY, DOCUMENTS))


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def text(server: fakeredis.FakeServer) -> fakeredis.FakeRedis:
    """A client that decodes, as the gateway's does."""
    return fakeredis.FakeRedis(server=server, decode_responses=True)


@pytest.fixture
def gateway(text: fakeredis.FakeRedis) -> Iterator[TestClient]:
    for collector in list(metrics.REGISTRY._collector_to_names):
        if isinstance(collector, metrics.QueueCollector):
            collector._client = None
    with (
        patch.object(settings, "enqueue_enabled", new=True),
        patch.object(metrics, "_redis_client", return_value=text),
    ):
        yield TestClient(create_app())
    for collector in list(metrics.REGISTRY._collector_to_names):
        if isinstance(collector, metrics.QueueCollector):
            collector._client = None


def _start(
    server: fakeredis.FakeServer,
    host: str,
    queues: list[str],
    *,
    pid: int = 1,
    on_roll: bool = True,
) -> worker.PipelineWorker:
    """Start a worker as the one process of a container."""
    with (
        patch.object(worker.socket, "gethostname", return_value=host),
        patch.object(worker.os, "getpid", return_value=pid),
    ):
        runner = worker.PipelineWorker(
            queues, connection=fakeredis.FakeRedis(server=server), on_roll=on_roll
        )
    runner.register_birth()
    runner.heartbeat()
    return runner


def _tell_to_stop(runner: worker.PipelineWorker) -> None:
    """Do what SIGTERM does to a worker, without stopping the test run."""
    signals = (signal.SIGINT, signal.SIGTERM)
    handlers = [signal.getsignal(number) for number in signals]
    try:
        # How an idle worker leaves its loop.
        with suppress(StopRequested):
            runner.request_stop(signal.SIGTERM, None)
    finally:
        for number, handler in zip(signals, handlers, strict=True):
            signal.signal(number, handler)


class _StoppedWhileLogging(logging.Handler):
    """Deliver a stop while a line is being written, as SIGTERM can.

    Like the handlers in use, it reports whatever is raised inside `emit` as a
    logging error and carries on, so the stop's exception goes no further.
    """

    def __init__(
        self,
        runner: worker.PipelineWorker,
        occurrence: int,
        line: str = "cleaning registries",
    ) -> None:
        super().__init__()
        self.runner = runner
        self.occurrence = occurrence
        self.line = line
        self.runs = 0

    def emit(self, record: logging.LogRecord) -> None:
        if self.line not in record.getMessage():
            return
        self.runs += 1
        if self.runs == self.occurrence:
            with suppress(Exception):
                self.runner.request_stop(signal.SIGTERM, None)


def _roll(text: fakeredis.FakeRedis) -> list[str]:
    return text.zrange(roster.ROSTER_KEY, 0, -1)


def _fall_silent(text: fakeredis.FakeRedis, entry: str, seconds: float = 600) -> None:
    text.zadd(roster.ROSTER_KEY, {entry: time.time() - seconds}, xx=True)


def _metric(client: TestClient, name: str) -> dict[str, float]:
    """Return a metric's values by its one label."""
    return {
        next(iter(sample.labels.values())): sample.value
        for family in text_string_to_metric_families(client.get("/metrics").text)
        for sample in family.samples
        if sample.name == name
    }


class TestSigningOnAndOff:
    def test_a_worker_signs_on_with_its_heartbeat(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        _start(server, "box", GENERAL)
        _start(server, "fast", PRIORITY)

        assert sorted(_roll(text)) == [f"{G}@box:1", f"{P}@fast:1"]
        # Not a key that can expire: that would forget the lost worker.
        assert text.ttl(roster.ROSTER_KEY) == -1

    @pytest.mark.parametrize("state", ["idle", "busy"])
    def test_a_worker_told_to_stop_signs_off_at_once(
        self,
        server: fakeredis.FakeServer,
        text: fakeredis.FakeRedis,
        state: str,
    ) -> None:
        """A busy one may be killed before its job ends, as on scaling down."""
        runner = _start(server, "box", GENERAL)
        runner.set_state(state)

        _tell_to_stop(runner)

        assert _roll(text) == []
        # The heartbeats sent while its job finishes do not sign it on again.
        runner.heartbeat()
        with runner.connection.pipeline() as pipe:
            runner.heartbeat(90, pipeline=pipe)
            pipe.execute()
        assert _roll(text) == []

    def test_a_heartbeat_under_way_when_the_stop_came_is_undone(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        runner = _start(server, "box", GENERAL)
        with runner.connection.pipeline() as pipe:
            runner.heartbeat(90, pipeline=pipe)
            _tell_to_stop(runner)
            pipe.execute()
        assert _roll(text) == [f"{G}@box:1"]

        runner.heartbeat()

        assert _roll(text) == []

    def test_a_heartbeat_that_lands_after_the_stop_is_undone_at_once(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        """A busy worker may be killed before it sends another."""
        runner = _start(server, "box", GENERAL)
        runner.set_state("busy")
        _tell_to_stop(runner)

        def late_sign_on(self: worker.PipelineWorker, _job: object) -> None:
            roster.sign_on(self.connection, self._member)

        with patch.object(worker.Worker, "maintain_heartbeats", late_sign_on):
            runner.maintain_heartbeats(MagicMock())

        assert _roll(text) == []

    def test_the_process_that_runs_a_job_leaves_the_roll_alone(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        runner = _start(server, "box", GENERAL)
        text.delete(roster.ROSTER_KEY)
        runner._is_horse = True

        runner.heartbeat()

        assert _roll(text) == []

    def test_a_worker_that_will_exit_is_not_expected_to_stay(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        _start(server, "box", GENERAL, on_roll=False)

        assert _roll(text) == []

    def test_being_told_to_stop_without_redis_is_no_error(
        self, server: fakeredis.FakeServer
    ) -> None:
        runner = _start(server, "box", GENERAL)

        with patch.object(roster, "sign_off", side_effect=RedisConnectionError):
            _tell_to_stop(runner)

    def test_the_stop_is_noted_even_if_signing_off_is_interrupted(
        self, server: fakeredis.FakeServer
    ) -> None:
        """While Redis is away, RQ's job monitor timer goes off inside it."""
        runner = _start(server, "box", GENERAL)
        runner.set_state("busy")

        with (
            patch.object(
                roster, "sign_off", side_effect=HorseMonitorTimeoutException("late")
            ),
            pytest.raises(HorseMonitorTimeoutException),
        ):
            _tell_to_stop(runner)

        # What ends the work loop once the job is done.
        assert runner._stop_requested

    def test_a_restarted_container_takes_its_old_place(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        _start(server, "box", GENERAL)
        _fall_silent(text, f"{G}@box:1")

        _start(server, "box", GENERAL)

        assert _roll(text) == [f"{G}@box:1"]
        assert time.time() - text.zscore(roster.ROSTER_KEY, _roll(text)[0]) < 60

    def test_a_restarted_process_replaces_its_dead_predecessor(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        """Without a container, a restarted worker has a new process ID."""
        finished = subprocess.Popen([sys.executable, "-c", ""])
        finished.wait()
        dead = finished.pid
        kept = [
            f"{G}@box:{os.getppid()}",  # still running
            f"{P}@box:{dead}",  # other queues
            f"{G}@other:{dead}",  # another machine
        ]
        for entry in [f"{G}@box:{dead}", *kept]:
            text.zadd(roster.ROSTER_KEY, {entry: time.time()})

        _start(server, "box", GENERAL, pid=os.getpid())

        assert sorted(_roll(text)) == sorted([*kept, f"{G}@box:{os.getpid()}"])

    def test_one_new_process_replaces_only_one_of_two_dead_ones(
        self, server: fakeredis.FakeServer, text: fakeredis.FakeRedis
    ) -> None:
        dead = []
        for _ in range(2):
            finished = subprocess.Popen([sys.executable, "-c", ""])
            finished.wait()
            dead.append(f"{G}@box:{finished.pid}")
        for entry in dead:
            text.zadd(roster.ROSTER_KEY, {entry: time.time() - 600})

        _start(server, "box", GENERAL, pid=os.getpid())
        still_missing = [entry for entry in _roll(text) if entry in dead]
        _start(server, "box", GENERAL, pid=os.getppid())

        assert len(still_missing) == 1
        assert not set(dead) & set(_roll(text))


class TestAStopThatArrivesWhileLogging:
    # RQ runs maintenance once before it first looks for a job, and again in the
    # loop that waits for one.
    @pytest.mark.parametrize("maintenance_run", [1, 2])
    def test_the_worker_takes_no_more_jobs(
        self, server: fakeredis.FakeServer, maintenance_run: int
    ) -> None:
        connection = fakeredis.FakeRedis(server=server)
        queue = Queue("default", connection=connection)
        queue.enqueue(print, "waiting")
        runner = worker.PipelineWorker(
            ["default"],
            connection=connection,
            on_roll=False,
            maintenance_interval=-1,
        )
        runner.execute_job = MagicMock()
        handler = _StoppedWhileLogging(runner, maintenance_run)
        signals = (signal.SIGINT, signal.SIGTERM)
        handlers = [signal.getsignal(number) for number in signals]
        runner.log.addHandler(handler)
        try:
            runner.work(burst=True, logging_level="INFO")
        finally:
            runner.log.removeHandler(handler)
            for number, previous in zip(signals, handlers, strict=True):
                signal.signal(number, previous)

        assert handler.runs >= maintenance_run
        runner.execute_job.assert_not_called()
        assert len(queue) == 1

    def test_a_job_already_taken_is_the_last(
        self, server: fakeredis.FakeServer
    ) -> None:
        # No maintenance is due after the first job, so only the noted request
        # keeps the worker from the second.
        connection = fakeredis.FakeRedis(server=server)
        queue = Queue("default", connection=connection)
        for _ in range(2):
            queue.enqueue(print, "waiting")
        runner = worker.PipelineWorker(
            ["default"], connection=connection, on_roll=False
        )
        runner.execute_job = MagicMock()
        handler = _StoppedWhileLogging(runner, 1, line="print('waiting')")
        signals = (signal.SIGINT, signal.SIGTERM)
        handlers = [signal.getsignal(number) for number in signals]
        runner.log.addHandler(handler)
        try:
            runner.work(burst=True, logging_level="INFO")
        finally:
            runner.log.removeHandler(handler)
            for number, previous in zip(signals, handlers, strict=True):
                signal.signal(number, previous)

        assert handler.runs >= 1
        runner.execute_job.assert_called_once()
        assert len(queue) == 1


class TestTheMetric:
    @pytest.mark.parametrize(
        ("queues", "host"),
        [(GENERAL, "a"), (PRIORITY, "a-priority"), (DOCUMENTS, "a-documents")],
        ids=["general", "priority", "documents"],
    )
    def test_a_lost_worker_counts_while_others_carry_on(
        self,
        server: fakeredis.FakeServer,
        text: fakeredis.FakeRedis,
        gateway: TestClient,
        queues: list[str],
        host: str,
    ) -> None:
        for name in ("a", "b"):
            _start(server, name, GENERAL)
            _start(server, f"{name}-priority", PRIORITY)
            _start(server, f"{name}-documents", DOCUMENTS)
        _fall_silent(text, f"{','.join(queues)}@{host}:1")

        lost = _metric(gateway, "rag_processor_workers_lost")

        assert lost == {G: 0, P: 0, D: 0} | {",".join(queues): 1}
        # The queues still have workers, so the alert for that says nothing.
        assert min(_metric(gateway, "rag_processor_queue_workers").values()) >= 1

    def test_not_lost_until_silent_for_long_enough(
        self,
        server: fakeredis.FakeServer,
        text: fakeredis.FakeRedis,
        gateway: TestClient,
    ) -> None:
        _start(server, "box", GENERAL)
        _fall_silent(text, f"{G}@box:1", roster.WORKER_ALIVE_SECONDS - 10)

        lost = _metric(gateway, "rag_processor_workers_lost")

        assert lost == {G: 0}

    def test_scaling_up_and_down_loses_nothing(
        self,
        server: fakeredis.FakeServer,
        text: fakeredis.FakeRedis,
        gateway: TestClient,
    ) -> None:
        runners = [_start(server, host, GENERAL) for host in "abc"]
        for runner in runners[1:]:
            _tell_to_stop(runner)
        for entry in _roll(text):
            _fall_silent(text, entry, 30)

        assert _metric(gateway, "rag_processor_workers_lost") == {G: 0}

    def test_text_that_is_no_entry_is_ignored(
        self, text: fakeredis.FakeRedis, gateway: TestClient
    ) -> None:
        for entry in ("urgent@box:1", "high@box", "nonsense"):
            text.zadd(roster.ROSTER_KEY, {entry: 0})

        assert _metric(gateway, "rag_processor_workers_lost") == {}


class TestTheReport:
    """The gateway logs a lost worker once, which also reaches error reporting."""

    @pytest.fixture
    def now(self) -> list[float]:
        return [1000.0]

    @pytest.fixture
    def log(self, text: fakeredis.FakeRedis) -> Iterator[MagicMock]:
        with (
            patch.object(roster, "get_redis_client", return_value=text),
            patch.object(roster, "logger") as logger,
        ):
            yield logger

    def _lose(self, text: fakeredis.FakeRedis, entry: str) -> None:
        text.zadd(roster.ROSTER_KEY, {entry: time.time() - 600})

    def test_reported_once_after_it_has_been_seen_lost_for_a_while(
        self, text: fakeredis.FakeRedis, log: MagicMock, now: list[float]
    ) -> None:
        self._lose(text, f"{P}@fast:1")
        report = roster.LostWorkerReporter(clock=lambda: now[0])

        assert report() == 0
        now[0] += roster.REPORT_AFTER_SECONDS - 1
        assert report() == 0
        now[0] += 1
        assert report() == 1
        now[0] += 3600
        assert report() == 0

        log.error.assert_called_once_with(
            "A worker stopped and did not come back", queues=P, host="fast"
        )

    def test_two_gateways_report_it_once(
        self, text: fakeredis.FakeRedis, log: MagicMock, now: list[float]
    ) -> None:
        self._lose(text, f"{P}@fast:1")
        gateways = [roster.LostWorkerReporter(clock=lambda: now[0]) for _ in range(2)]
        for report in gateways:
            report()
        now[0] += roster.REPORT_AFTER_SECONDS

        assert sum(report() for report in gateways) == 1

    def test_a_worker_that_returns_in_time_is_not_reported(
        self,
        server: fakeredis.FakeServer,
        text: fakeredis.FakeRedis,
        log: MagicMock,
        now: list[float],
    ) -> None:
        report = roster.LostWorkerReporter(clock=lambda: now[0])
        self._lose(text, f"{G}@box:1")
        report()
        _start(server, "box", GENERAL)
        now[0] += roster.REPORT_AFTER_SECONDS

        assert report() == 0
        log.error.assert_not_called()

    def test_lost_again_after_coming_back_is_reported_again(
        self,
        server: fakeredis.FakeServer,
        text: fakeredis.FakeRedis,
        log: MagicMock,
        now: list[float],
    ) -> None:
        report = roster.LostWorkerReporter(clock=lambda: now[0])

        def lose_and_wait() -> int:
            self._lose(text, f"{G}@box:1")
            report()
            now[0] += roster.REPORT_AFTER_SECONDS
            return report()

        assert lose_and_wait() == 1
        _start(server, "box", GENERAL)
        report()
        assert lose_and_wait() == 1

    def test_an_outage_starts_the_wait_again(
        self, text: fakeredis.FakeRedis, log: MagicMock, now: list[float]
    ) -> None:
        """Workers have to hear from Redis again before they can report."""
        report = roster.LostWorkerReporter(clock=lambda: now[0])
        self._lose(text, f"{P}@fast:1")
        report()
        with (
            patch.object(text, "zrangebyscore", side_effect=RedisConnectionError),
            pytest.raises(RedisConnectionError),
        ):
            report()
        now[0] += roster.REPORT_AFTER_SECONDS

        assert report() == 0

    def test_the_report_keeps_the_queues(self) -> None:
        line = f"A worker stopped and did not come back queues={G} host=x"

        assert _log_summary(line) == (
            f"A worker stopped and did not come back queues={G}"
        )


class TestTheCommand:
    def test_lists_the_workers_and_forgets_only_the_lost(
        self,
        text: fakeredis.FakeRedis,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        text.zadd(roster.ROSTER_KEY, {f"{P}@fast:1": time.time() - 600})
        text.zadd(roster.ROSTER_KEY, {f"{G}@box:1": time.time()})
        with patch.object(roster, "get_redis_client", return_value=text):
            roster.main([])
            listed = capsys.readouterr().out.splitlines()
            roster.main(["--forget-lost"])
            forgotten = capsys.readouterr().out.splitlines()

        assert [line.split()[:2] for line in listed] == [
            ["lost", P],
            ["running", G],
        ]
        assert [line.split()[0] for line in forgotten] == ["forgotten", "running"]
        assert _roll(text) == [f"{G}@box:1"]
