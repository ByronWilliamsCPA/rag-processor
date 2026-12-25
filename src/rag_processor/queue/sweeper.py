"""Periodic recovery of jobs whose worker died.

The gateway runs this loop rather than the worker: a crashed or missing worker
is exactly the case it has to notice.
"""

from __future__ import annotations

import asyncio

from redis.exceptions import RedisError

from rag_processor.queue.jobs import fail_stale_jobs
from rag_processor.utils.logging import get_logger

logger = get_logger(__name__)


class StaleJobSweeper:
    """Runs :func:`fail_stale_jobs` on a fixed interval.

    Args:
        interval_seconds (float): Seconds between runs.
    """

    def __init__(self, interval_seconds: float) -> None:
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the loop. The first run happens immediately."""
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop the loop and wait for it to end."""
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        """Sweep until cancelled, whatever a single run does."""
        while True:
            try:
                recovered = await asyncio.to_thread(fail_stale_jobs)
            except (RedisError, OSError) as exc:
                logger.warning("Stale job sweep failed; will retry", error=str(exc))
            except Exception:
                # Nothing restarts this task, so an error must not end it.
                logger.exception("Stale job sweep hit an unexpected error")
            else:
                if recovered:
                    logger.warning("Recovered stale jobs", count=recovered)
            await asyncio.sleep(self._interval)
