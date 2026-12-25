"""Real worker processes and signals: which of them stay on the roll of workers.

The roll is what the alert for a lost worker counts, so a worker that was told to
stop must leave it, and one that was killed must stay.
"""

from __future__ import annotations

import os
import signal
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from rq import Queue, Worker

from rag_processor.queue import roster
from tests.e2e.conftest import Process, _clean_environment, wait_for

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from tests.e2e.conftest import RedisAddress

pytestmark = pytest.mark.integration


@pytest.fixture
def own_redis(redis_address: RedisAddress) -> Iterator[RedisAddress]:
    """A database that the workers of the shared system do not take jobs from."""
    address = replace(redis_address, db=(redis_address.db + 1) % 16)
    with address.client() as client:
        if client.dbsize():
            pytest.fail(f"Redis database {address.db} is not empty", pytrace=False)
        yield address
        client.flushdb()


@pytest.fixture
def start(own_redis: RedisAddress, tmp_path: Path) -> Iterator[Callable[..., Process]]:
    """Start workers, and kill whatever is left of them afterwards."""
    env = _clean_environment() | {
        "RAG_PROCESSOR_REDIS_HOST": own_redis.host,
        "RAG_PROCESSOR_REDIS_PORT": str(own_redis.port),
        "RAG_PROCESSOR_REDIS_PASSWORD": own_redis.password,
        "RAG_PROCESSOR_REDIS_DB": str(own_redis.db),
    }
    started: list[Process] = []

    def start_worker(*arguments: str) -> Process:
        process = Process(
            f"worker-{len(started)}",
            ["-m", "rag_processor.queue.worker", *arguments],
            env,
            tmp_path / f"worker-{len(started)}.log",
        )
        started.append(process)
        return process

    yield start_worker
    for process in started:
        # The group holds the scheduler, which outlives a killed worker.
        with suppress(ProcessLookupError):
            os.killpg(process.popen.pid, signal.SIGKILL)
        process.popen.wait(5)


def _listed(address: RedisAddress) -> set[int]:
    """Return the process IDs on the roll."""
    with address.client() as client:
        entries = client.zrange(roster.ROSTER_KEY, 0, -1)
    members = [roster.Member.parse(entry.decode()) for entry in entries]
    return {member.pid for member in members if member is not None}


def _wait_until_listed(address: RedisAddress, process: Process) -> None:
    def listed() -> bool:
        process.check_running()
        return process.popen.pid in _listed(address)

    wait_for(f"{process.name} to sign on", listed)


def _wait_until_busy(address: RedisAddress, process: Process) -> None:
    def busy() -> bool:
        process.check_running()
        with address.client() as client:
            return any(
                w.pid == process.popen.pid and w.get_state() == "busy"
                for w in Worker.all(connection=client)
            )

    wait_for(f"{process.name} to take the job", busy)


def _children(process: Process) -> list[int]:
    pid = process.popen.pid
    return [
        int(child)
        for child in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    ]


def test_only_a_worker_that_was_not_told_to_stop_stays_listed(
    start: Callable[..., Process], own_redis: RedisAddress
) -> None:
    general = start()
    priority = start("--queues", "high")
    for process in (general, priority):
        _wait_until_listed(own_redis, process)

    os.kill(priority.popen.pid, signal.SIGKILL)
    priority.popen.wait(10)
    general.popen.send_signal(signal.SIGTERM)

    assert general.popen.wait(20) == 0, general.tail()
    assert _listed(own_redis) == {priority.popen.pid}


@pytest.mark.skipif(not Path("/proc/self/task").is_dir(), reason="needs Linux /proc")
def test_a_busy_worker_is_off_the_roll_before_it_is_killed(
    start: Callable[..., Process], own_redis: RedisAddress
) -> None:
    """As when Docker stops a container whose job outlasts the grace period."""
    worker = start("--queues", "high")
    _wait_until_listed(own_redis, worker)
    with own_redis.client() as client:
        Queue("high", connection=client).enqueue(time.sleep, 120)
    _wait_until_busy(own_redis, worker)
    # The process running the job has a group of its own, so note it now and
    # kill it whatever happens.
    children = _children(worker)

    try:
        worker.popen.send_signal(signal.SIGTERM)
        # At once, not at the next heartbeat, which is due after 30 seconds.
        wait_for("the worker to sign off", lambda: not _listed(own_redis), timeout=10)

        worker.check_running()
        worker.popen.kill()
        worker.popen.wait(10)
    finally:
        for child in children:
            with suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
    assert not _listed(own_redis)


def test_a_worker_that_finishes_its_job_and_stops_is_off_the_roll(
    start: Callable[..., Process], own_redis: RedisAddress
) -> None:
    worker = start("--queues", "high")
    _wait_until_listed(own_redis, worker)
    with own_redis.client() as client:
        Queue("high", connection=client).enqueue(time.sleep, 3)
    _wait_until_busy(own_redis, worker)

    worker.popen.send_signal(signal.SIGTERM)

    assert worker.popen.wait(30) == 0, worker.tail()
    assert not _listed(own_redis)


def test_a_new_process_takes_the_place_of_a_killed_one(
    start: Callable[..., Process], own_redis: RedisAddress
) -> None:
    first = start("--queues", "high")
    _wait_until_listed(own_redis, first)
    os.kill(first.popen.pid, signal.SIGKILL)
    first.popen.wait(10)

    second = start("--queues", "high")
    _wait_until_listed(own_redis, second)

    assert _listed(own_redis) == {second.popen.pid}
