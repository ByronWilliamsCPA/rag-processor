"""Which workers ought to be running: `python -m rag_processor.queue.roster`.

A worker signs on with each heartbeat and signs off when it is told to stop. One
that falls silent without signing off, because it crashed, was killed or hangs,
stays on the roll and counts as lost, whether or not other workers carry on.

No number of workers is configured. Scaling up adds workers to the roll, and
scaling down tells workers to stop, so they sign off.

Run as a module to list the workers on the roll. `--forget-lost` removes those
that will not come back.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from redis.exceptions import RedisError

from rag_processor.core.redis import get_redis_client
from rag_processor.queue.client import QUEUE_DEFAULT, QUEUE_HIGH, QUEUE_LOW
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import redis

logger = get_logger(__name__)

# A sorted set of workers, scored by when each was last heard from. It has no
# expiry: a worker leaves it only by signing off or being forgotten.
ROSTER_KEY = "workers:roster"
# Lost workers that have been logged, so that one of several gateways says it once.
REPORTED_KEY = "workers:roster:reported"

# An idle worker reports every 45 seconds and a busy one every 30, so one that
# has been silent this long is gone.
WORKER_ALIVE_SECONDS = 90

# As long as the alert waits, so that workers coming back after an outage are not
# reported.
REPORT_AFTER_SECONDS = 300

_QUEUE_NAMES = frozenset({QUEUE_HIGH, QUEUE_DEFAULT, QUEUE_LOW})


@dataclass(frozen=True)
class Member:
    """One worker on the roll.

    Attributes:
        queues (str): The queues it serves, comma separated, highest first.
        host (str): Host name, which in a container is the container's ID.
        pid (int): Process ID. A restarted container has the same host name and
            process ID, so its worker takes its old place.
    """

    queues: str
    host: str
    pid: int

    @property
    def entry(self) -> str:
        """The worker as it is written in Redis.

        Returns:
            str: `queues@host:pid`.
        """
        return f"{self.queues}@{self.host}:{self.pid}"

    @classmethod
    def parse(cls, entry: str) -> Member | None:
        """Read a worker as written by `entry`.

        Args:
            entry (str): Text from the roll.

        Returns:
            Member | None: The worker, or None if the text is not one.
        """
        queues, _, rest = entry.partition("@")
        host, _, pid = rest.rpartition(":")
        if not set(queues.split(",")) <= _QUEUE_NAMES or not (host and pid.isdigit()):
            return None
        return cls(queues, host, int(pid))


def sign_on(connection: redis.Redis, member: Member) -> None:
    """Put a worker on the roll, or note that it is still there.

    Args:
        connection (redis.Redis): Client or pipeline.
        member (Member): The worker.
    """
    connection.zadd(ROSTER_KEY, {member.entry: time.time()})
    connection.srem(REPORTED_KEY, member.entry)


def sign_off(connection: redis.Redis, entry: str) -> None:
    """Take a worker off the roll.

    Args:
        connection (redis.Redis): Client or pipeline.
        entry (str): The worker, as written on the roll.
    """
    connection.zrem(ROSTER_KEY, entry)
    connection.srem(REPORTED_KEY, entry)


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # Signal 0 only checks.
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def drop_predecessor(connection: redis.Redis, member: Member) -> None:
    """Take off the roll the dead process that a new worker replaces.

    Outside a container a restarted worker has a new process ID, and its old
    entry would count as lost although the worker is back. A new worker takes
    one dead entry at most: of two that died, one is still missing until a
    second worker starts.

    Args:
        connection (redis.Redis): Client. It may return bytes.
        member (Member): The new worker.
    """
    for raw in cast("list[bytes | str]", connection.zrange(ROSTER_KEY, 0, -1)):
        old = Member.parse(raw.decode() if isinstance(raw, bytes) else raw)
        if (
            old is not None
            and (old.queues, old.host) == (member.queues, member.host)
            and old.pid != member.pid
            and old.pid > 0
            and not _process_exists(old.pid)
            # Says whether this worker was the one to take it, so that two
            # starting together take two.
            and connection.zrem(ROSTER_KEY, old.entry)
        ):
            connection.srem(REPORTED_KEY, old.entry)
            return


def count_lost(roll: Iterable[tuple[str, float]], now: float) -> dict[str, int]:
    """Count the lost workers by the queues they serve.

    Args:
        roll (Iterable[tuple[str, float]]): Each entry and when it was last heard
            from.
        now (float): The time to measure silence against.

    Returns:
        dict[str, int]: Lost workers by queues, with a zero for queues whose
        workers are all there.
    """
    lost: dict[str, int] = {}
    for entry, seen in roll:
        member = Member.parse(entry)
        if member is not None:
            silent = now - seen > WORKER_ALIVE_SECONDS
            lost[member.queues] = lost.get(member.queues, 0) + int(silent)
    return lost


class LostWorkerReporter:
    """Log each lost worker once, which also sends it to error reporting.

    A worker is logged once this process has seen it lost for a while, so that
    workers which were only cut off from Redis have time to report again.

    Args:
        clock (Callable[[], float]): Seconds that only ever increase.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lost_since: dict[str, float] = {}

    def __call__(self) -> int:
        """Look for lost workers.

        Returns:
            int: Workers logged by this call.

        Raises:
            RedisError: If the roll cannot be read.
        """
        client = get_redis_client(decode_responses=True)
        try:
            lost = cast(
                "list[str]",
                client.zrangebyscore(
                    ROSTER_KEY, "-inf", time.time() - WORKER_ALIVE_SECONDS
                ),
            )
        except RedisError:
            # What was seen before an outage says nothing about what comes after.
            self._lost_since.clear()
            raise
        now = self._clock()
        self._lost_since = {entry: self._lost_since.get(entry, now) for entry in lost}
        reported = 0
        for entry, since in self._lost_since.items():
            member = Member.parse(entry)
            if (
                member is not None
                and now - since >= REPORT_AFTER_SECONDS
                and client.sadd(REPORTED_KEY, entry)
            ):
                logger.error(
                    "A worker stopped and did not come back",
                    queues=member.queues,
                    host=member.host,
                )
                reported += 1
        return reported


def _forget_lost(client: redis.Redis, now: float) -> list[tuple[str, float]]:
    """Remove the silent workers in one step, so that one reporting now stays.

    Args:
        client (redis.Redis): Client that returns text.
        now (float): The time to measure silence against.

    Returns:
        list[tuple[str, float]]: The removed entries and when each was last
        heard from.
    """
    silent = ("-inf", f"({now - WORKER_ALIVE_SECONDS}")
    pipe = client.pipeline()
    pipe.zrangebyscore(ROSTER_KEY, *silent, withscores=True)
    pipe.zremrangebyscore(ROSTER_KEY, *silent)
    gone = cast("list[tuple[str, float]]", pipe.execute()[0])
    if gone:
        client.srem(REPORTED_KEY, *[entry for entry, _ in gone])
    return gone


def main(argv: list[str] | None = None) -> None:
    """List the workers on the roll, and forget the lost ones if asked.

    Args:
        argv (list[str] | None): Command line arguments. Defaults to `sys.argv`.
    """
    parser = argparse.ArgumentParser(description="List the expected workers.")
    parser.add_argument(
        "--forget-lost",
        action="store_true",
        help="remove the workers that have gone silent",
    )
    args = parser.parse_args(argv)

    client = get_redis_client(decode_responses=True)
    now = time.time()
    gone = _forget_lost(client, now) if args.forget_lost else []
    roll = cast(
        "list[tuple[str, float]]", client.zrange(ROSTER_KEY, 0, -1, withscores=True)
    )
    removed = [(entry, seen, "forgotten") for entry, seen in gone]
    kept = [
        (entry, seen, "lost" if now - seen > WORKER_ALIVE_SECONDS else "running")
        for entry, seen in roll
    ]
    for entry, seen, state in removed + kept:
        member = Member.parse(entry)
        if member is None:
            continue
        sys.stdout.write(
            f"{state:<9} {member.queues:<16} host {member.host} pid {member.pid},"
            f" last heard {max(0, int(now - seen))} s ago\n"
        )


if __name__ == "__main__":
    main()
