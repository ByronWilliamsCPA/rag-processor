"""RQ Queue client for job submission.

Provides interface for enqueueing jobs to Redis queues.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import redis
from rq import Queue, Retry
from rq.registry import DeferredJobRegistry, ScheduledJobRegistry, StartedJobRegistry

from rag_processor.core.redis import get_redis_client
from rag_processor.models.job import Priority
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from uuid import UUID

logger = get_logger(__name__)

# The queue of each priority. A worker names the priorities it serves by these.
QUEUE_HIGH = "high"
QUEUE_DEFAULT = "default"
QUEUE_LOW = "low"
PRIORITY_QUEUES = (QUEUE_HIGH, QUEUE_DEFAULT, QUEUE_LOW)

# Recordings can keep a worker busy for hours, so each priority has a second queue
# for them, which a worker can leave alone (`worker --no-recordings`).
RECORDING_QUEUES = {
    QUEUE_HIGH: "recordings-high",
    QUEUE_DEFAULT: "recordings-default",
    QUEUE_LOW: "recordings-low",
}

# Priority to queue mapping
PRIORITY_QUEUE_MAP = {
    Priority.HIGH: QUEUE_HIGH,
    Priority.NORMAL: QUEUE_DEFAULT,
    Priority.LOW: QUEUE_LOW,
}


def queues_for(
    priorities: Collection[str] = PRIORITY_QUEUES, *, recordings: bool = True
) -> list[str]:
    """List the queues of some priorities, in the order a worker takes from them.

    Priority comes first. Within one, documents go before recordings, so that a
    waiting recording does not hold up a document.

    Args:
        priorities (Collection[str]): Names from `PRIORITY_QUEUES`, in any order.
        recordings (bool): Whether to include the queues for recordings.

    Returns:
        list[str]: Queue names.
    """
    return [
        name
        for queue in PRIORITY_QUEUES
        if queue in priorities
        for name in ((queue, RECORDING_QUEUES[queue]) if recordings else (queue,))
    ]


# Every queue there is.
# #CRITICAL: Data Integrity: whatever lists queues must take them from here. The
# sweeper fails a job that waits or runs in a queue it does not know as lost.
# #VERIFY: test_unstarted_jobs.py puts a job in each queue in every way RQ holds one.
# #EDGE: Concurrency: a gateway of an earlier release does not know the queues for
# recordings and would take a job in them for lost. While one of this release also
# runs, its sweeper clears that mark on every pass, long before the grace period.
# #VERIFY: docs/guides/operations.md, "Upgrading", covers going back a release.
ALL_QUEUES = tuple(queues_for())


def queue_name(priority: Priority, *, recording: bool = False) -> str:
    """Name the queue a job waits in.

    Args:
        priority (Priority): Priority of the job.
        recording (bool): Whether the job is a recording.

    Returns:
        str: Queue name.
    """
    name = PRIORITY_QUEUE_MAP.get(priority, QUEUE_DEFAULT)
    return RECORDING_QUEUES[name] if recording else name


def run_id(job_id: UUID | str, trace_id: UUID | str) -> str:
    """Name the RQ job that carries out one run of a job.

    The name lets the queue be asked whether it still holds a job, and lets a
    late delivery of an earlier run be told apart from the current one.

    Args:
        job_id (UUID | str): Job identifier.
        trace_id (UUID | str): Identifier of the run.

    Returns:
        str: The RQ job ID.
    """
    return f"{job_id}_{trace_id}"


def parse_run_id(rq_job_id: str) -> tuple[str, str | None]:
    """Take an RQ job ID apart.

    Args:
        rq_job_id (str): ID of an RQ job.

    Returns:
        tuple[str, str | None]: Job ID and run. The run is None for an ID that
            does not name one, as of jobs queued by an earlier release.
    """
    job_id, _, trace_id = rq_job_id.partition("_")
    return job_id, trace_id or None


@dataclass(frozen=True)
class HoldingKeys:
    """Where RQ keeps the ID of a job that it has yet to finish.

    Attributes:
        lists (tuple[str, ...]): Queues, and the lists a worker that takes from a
            single queue moves a job to.
        sorted_sets (tuple[str, ...]): Jobs that are running, scheduled for later
            or waiting for another job. A member of the running ones is
            `<job ID>:<execution ID>`, of the others the job ID.
    """

    lists: tuple[str, ...]
    sorted_sets: tuple[str, ...]


class QueueClient:
    """RQ-based queue client for job submission.

    Manages priority queues and job submission to Redis.

    Args:
        redis_client (redis.Redis | None): Optional Redis client. If not provided, creates
            one from settings.

    Example:
        client = QueueClient()
        rq_job = client.enqueue(process_job, job_id, priority=Priority.HIGH)
    """

    def __init__(self, redis_client: redis.Redis | None = None) -> None:
        if redis_client is not None:
            self._redis = redis_client
        else:
            # RQ requires raw (bytes) responses; use the shared raw pool.
            self._redis = get_redis_client(decode_responses=False)

        self._queues = {
            name: Queue(name, connection=self._redis) for name in ALL_QUEUES
        }

    def enqueue(
        self,
        func: Callable[..., Any],
        *args: Any,
        priority: Priority = Priority.NORMAL,
        recording: bool = False,
        job_timeout: int | None = None,
        retry: int | None = None,
        **kwargs: Any,
    ) -> Any:
        """Enqueue a job to the queue for its priority and kind.

        Args:
            func (Callable[..., Any]): Function to execute.
            *args (Any): Positional arguments for the function.
            priority (Priority): Job priority (determines queue).
            recording (bool): Whether the job is a recording (determines queue).
            job_timeout (int | None): Optional timeout in seconds.
            retry (int | None): Optional number of retries on failure.
            **kwargs (Any): Keyword arguments for the function, or RQ's own
                options such as `job_id` and `pipeline`.

        Returns:
            Any: RQ Job instance.
        """
        name = queue_name(priority, recording=recording)
        queue = self._queues[name]

        # Build job options
        job_kwargs: dict[str, Any] = {}
        if job_timeout is not None:
            job_kwargs["job_timeout"] = job_timeout
        if retry is not None:
            job_kwargs["retry"] = Retry(max=retry)

        rq_job = queue.enqueue(func, *args, **kwargs, **job_kwargs)

        logger.info(
            "Job enqueued",
            rq_job_id=rq_job.id,
            queue=name,
            priority=priority.value,
            func=func.__name__,
        )

        return rq_job

    def get_queue(
        self, priority: Priority = Priority.NORMAL, *, recording: bool = False
    ) -> Queue:
        """Get the queue for a given priority and kind of job.

        Args:
            priority (Priority): Queue priority.
            recording (bool): Whether to get the queue for recordings.

        Returns:
            Queue: RQ Queue instance.
        """
        return self._queues[queue_name(priority, recording=recording)]

    def holding_keys(self) -> HoldingKeys:
        """Name the Redis keys that hold the jobs of all queues.

        Returns:
            HoldingKeys: The keys.
        """
        queues = self._queues.values()  # Every one in ALL_QUEUES
        # #ASSUME: External Resources: RQ keeps a job that it has yet to finish
        # in one of these. Anywhere else, the sweeper would take it for lost.
        # #VERIFY: test_unstarted_jobs.py puts a job in each with RQ's own code.
        # After an RQ upgrade, check that RQ has not gained another place.
        return HoldingKeys(
            lists=tuple(
                key
                for queue in queues
                for key in (queue.key, queue.intermediate_queue_key)
            ),
            sorted_sets=tuple(
                registry(queue=queue).key
                for queue in queues
                for registry in (
                    StartedJobRegistry,
                    ScheduledJobRegistry,
                    DeferredJobRegistry,
                )
            ),
        )

    def queue_lists(self) -> dict[str, tuple[str, str]]:
        """Name the lists of jobs that wait for a worker.

        Returns:
            dict[str, tuple[str, str]]: By queue name, the list of jobs that a
                worker is taking off it, and the queue itself.
        """
        return {
            name: (queue.intermediate_queue_key, queue.key)
            for name, queue in self._queues.items()
        }

    def get_queue_lengths(self) -> dict[str, int]:
        """Get the length of all queues.

        Returns:
            dict[str, int]: Dictionary of queue name to job count.
        """
        return {name: len(queue) for name, queue in self._queues.items()}

    def clear_all_queues(self) -> int:
        """Clear all queues.

        Returns:
            int: Total number of jobs cleared.
        """
        total = 0
        for queue in self._queues.values():
            cleared = cast("int", queue.empty())
            total += cleared
        logger.warning("All queues cleared", total_jobs=total)
        return total

    def ping(self) -> bool:
        """Check Redis connection.

        Returns:
            bool: True if Redis is reachable.
        """
        try:
            return cast("bool", self._redis.ping())
        except redis.ConnectionError:
            return False


# Global client instance
_queue_client: QueueClient | None = None


def get_queue_client() -> QueueClient:
    """Get the global queue client instance.

    Returns:
        QueueClient: QueueClient singleton.
    """
    global _queue_client  # noqa: PLW0603 - Singleton pattern
    if _queue_client is None:
        _queue_client = QueueClient()
    return _queue_client
