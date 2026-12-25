"""Periodic housekeeping: recover lost jobs, report lost workers, remove old files.

The gateway runs this loop rather than the worker: a crashed or missing worker
is exactly the case it has to notice.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from redis.exceptions import RedisError

from rag_processor.queue.jobs import fail_stale_jobs, fail_unstarted_jobs
from rag_processor.queue.retention import prune_batch_lists, remove_expired_files
from rag_processor.queue.roster import LostWorkerReporter
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)

# Retention is counted in days, so looking once an hour is plenty.
CLEANUP_INTERVAL_SECONDS = 3600


class StaleJobSweeper:
    """Recovers lost jobs on a fixed interval, and cleans up hourly.

    Args:
        interval_seconds (float): Seconds between runs.
    """

    def __init__(self, interval_seconds: float) -> None:
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._report_lost_workers = LostWorkerReporter()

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
        next_cleanup = 0.0
        while True:
            await self._attempt(
                fail_stale_jobs, "Stale job sweep", "Recovered stale jobs"
            )
            await self._attempt(
                fail_unstarted_jobs, "Unstarted job sweep", "Recovered unstarted jobs"
            )
            await self._attempt(
                self._report_lost_workers,
                "Worker check",
                "Reported lost workers",
                routine=True,
            )
            if time.monotonic() >= next_cleanup:
                next_cleanup = time.monotonic() + CLEANUP_INTERVAL_SECONDS
                await self._attempt(
                    remove_expired_files, "File cleanup", "Deleted expired files"
                )
                await self._attempt(
                    prune_batch_lists,
                    "Batch list cleanup",
                    "Removed expired batches from batch lists",
                    routine=True,
                )
            await asyncio.sleep(self._interval)

    async def _attempt(
        self,
        task: Callable[[], int],
        name: str,
        done_message: str,
        *,
        routine: bool = False,
    ) -> None:
        """Run one housekeeping task off the event loop and report on it.

        Args:
            task (Callable[[], int]): Returns how many things it dealt with.
            name (str): What to call the task if it fails.
            done_message (str): What to log if it dealt with anything.
            routine (bool): Whether dealing with something is nothing to warn
                about.
        """
        try:
            count = await asyncio.to_thread(task)
        except (RedisError, OSError) as exc:
            logger.warning("Housekeeping failed; will retry", task=name, error=str(exc))
        except Exception:
            # Nothing restarts this loop, so an error must not end it.
            logger.exception("Housekeeping hit an unexpected error", task=name)
        else:
            if count:
                log = logger.info if routine else logger.warning
                log(done_message, count=count)
