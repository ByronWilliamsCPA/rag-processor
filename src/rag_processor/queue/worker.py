"""Worker process: `python -m rag_processor.queue.worker`.

Use this instead of `rq worker`. It applies the application's logging and error
reporting settings, refuses to start with a broken pipeline configuration, rides
out a short Redis outage, and reports a job at once when its process is killed or
another worker finds it abandoned. It keeps itself on the roll of workers, so
that one which stops without being told to is noticed (`queue/roster.py`).

Several workers can run side by side. Each takes one job at a time. A worker
serves documents and recordings of all priorities unless told otherwise: as a
transcription can take hours, keep at least one worker with `--no-recordings`,
so that recordings cannot occupy them all.
"""

from __future__ import annotations

import argparse
import os
import socket
from typing import TYPE_CHECKING, Any, cast

from redis.backoff import ExponentialBackoff
from redis.exceptions import RedisError
from redis.retry import Retry
from rq import Worker, worker_registration
from rq.exceptions import AbandonedJobError, StopRequested

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import get_pipeline_config
from rag_processor.core.redis import get_redis_client
from rag_processor.core.sentry import init_sentry, redacting
from rag_processor.queue import roster
from rag_processor.queue.client import PRIORITY_QUEUES, parse_run_id, queues_for
from rag_processor.queue.jobs import fail_lost_job
from rag_processor.queue.redis_store import get_redis_store
from rag_processor.utils.logging import get_logger, setup_logging

if TYPE_CHECKING:
    from resource import struct_rusage
    from types import FrameType, TracebackType

    from redis.client import Pipeline
    from rq.job import Job as RQJob
    from rq.queue import Queue

logger = get_logger(__name__)

# A Redis command is retried up to this many times, the pause doubling up to
# five seconds: about REDIS_OUTAGE_SECONDS in all, which covers a Redis restart.
REDIS_RETRIES = 20
REDIS_OUTAGE_SECONDS = 92

# An idle worker says it is alive every WORKER_TTL_SECONDS less 15, and RQ keeps
# its registration for this plus 60 seconds.
WORKER_TTL_SECONDS = 60

# How often an idle worker looks for jobs that a dead worker left behind.
MAINTENANCE_INTERVAL_SECONDS = 60

# #CRITICAL: Concurrency: a running job counts as abandoned once its heartbeat
# has expired, and it is then marked failed and its result discarded.
# #VERIFY: a heartbeat is due every 30 seconds and lasts 90 plus this margin,
# which is longer than the outage a worker survives, so a job that is still
# running keeps its heartbeat.
HEARTBEAT_MARGIN_SECONDS = REDIS_OUTAGE_SECONDS


def _job_id(rq_job: RQJob) -> str | None:
    """Return our job ID, the first argument of the RQ job.

    Args:
        rq_job (RQJob): The RQ job.

    Returns:
        str | None: The ID, or None if the job has no arguments.
    """
    return str(rq_job.args[0]) if rq_job.args else None


def _fail_lost(rq_job: RQJob) -> None:
    """Mark the job behind an RQ job failed, if nothing else has finished it.

    Args:
        rq_job (RQJob): The RQ job that cannot report a result any more.
    """
    try:
        job_id = _job_id(rq_job)
        if job_id is not None:
            fail_lost_job(job_id, parse_run_id(rq_job.id)[1])
    except (RedisError, KeyError, ValueError):
        # #EDGE: External Resources: an error here would stop the whole worker.
        # #VERIFY: the API's sweeper fails the job once its deadline passes.
        logger.exception("Could not mark a lost job failed", rq_job_id=rq_job.id)


def on_work_horse_killed(
    rq_job: RQJob, _pid: int, _status: int, _usage: struct_rusage | None
) -> None:
    """Mark a job failed when the process that ran it was killed.

    RQ calls this in the surviving parent process, for example after the kernel
    killed the child for using too much memory. RQ's own failure callbacks do not
    run in that case.

    Args:
        rq_job (RQJob): The RQ job. Its first argument is our job ID.
        _pid (int): Process ID of the child, unused.
        _status (int): Exit status of the child, unused.
        _usage (struct_rusage | None): Resource usage of the child, unused.
    """
    # RQ's own line about this is on a logger that error reporting ignores.
    logger.error(
        "The process running a job was killed", job_id=_job_id(rq_job) or "unknown"
    )
    _fail_lost(rq_job)


def on_job_failure(
    rq_job: RQJob,
    exc_type: type[BaseException],
    _exc_value: BaseException,
    _traceback: TracebackType | None,
) -> bool:
    """Mark a job failed when RQ gives up on it.

    The job function records its own outcome, so RQ only gets here when it could
    not: a worker died and another one found the job abandoned during its
    maintenance run, or an error escaped the job function. Without this the job
    would stay `queued` or `processing`.

    Args:
        rq_job (RQJob): The RQ job. Its first argument is our job ID.
        exc_type (type[BaseException]): Why RQ gave up.
        _exc_value (BaseException): The exception, unused.
        _traceback (TracebackType | None): The traceback, unused.

    Returns:
        bool: True, so RQ's other handlers run too.
    """
    # RQ will run a job that has retries left again.
    if not rq_job.retries_left:
        if issubclass(exc_type, AbandonedJobError):
            logger.error(
                "A job was abandoned by a worker that stopped",
                job_id=_job_id(rq_job) or "unknown",
            )
        _fail_lost(rq_job)
    return True


def _personal_values(rq_job: RQJob) -> tuple[str, ...]:
    """Collect what must not appear in an error report about a job.

    Args:
        rq_job (RQJob): The RQ job about to run.

    Returns:
        tuple[str, ...]: The file name, its stem and the uploader's e-mail
        address, as far as they can be read.
    """
    job_id = _job_id(rq_job)
    if job_id is None:
        return ()
    try:
        store = get_redis_store()
        job = store.get_job(job_id)
        if job is None:
            return ()
        batch = store.get_batch(job.batch_id)
    except (RedisError, KeyError, ValueError):
        return ()
    values = [job.filename, job.filename.rsplit(".", 1)[0]]
    if batch is not None:
        values.append(batch.created_by_email)
    return tuple(values)


class PipelineWorker(Worker):
    """An RQ worker with a heartbeat margin and redacted error reports.

    Args:
        *args (Any): As for `rq.Worker`.
        on_roll (bool): Whether this worker is expected to keep running, so that
            its silence counts as a loss.
        **kwargs (Any): As for `rq.Worker`.

    Attributes:
        reports_errors (bool): Whether this process sends error reports.
    """

    # Set by main(). Reading a job's personal values costs two Redis calls.
    reports_errors: bool = False

    def __init__(self, *args: Any, on_roll: bool = True, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_roll = on_roll
        self._told_to_stop = False
        self._member = roster.Member(
            ",".join(self.queue_names()), socket.gethostname(), os.getpid()
        )

    def register_birth(self) -> None:
        """Register with RQ, and take a dead predecessor off the roll."""
        super().register_birth()
        if self._on_roll:
            roster.drop_predecessor(self.connection, self._member)

    def request_stop(self, signum: int, frame: FrameType | None) -> None:
        """Stop after the current job, and sign off at once.

        # #CRITICAL: Timing: a busy worker may be killed before it exits, for
        # example by Docker after its grace period, and must not count as lost,
        # so it signs off here, in the signal handler.
        # #CRITICAL: Concurrency: only after RQ has noted the request. Signing
        # off retries while Redis is away, and the timer of RQ's job monitor can
        # raise inside that wait, which would lose the request: the worker would
        # carry on and take more jobs.
        # #VERIFY: tests/unit/test_roster.py; tests/e2e/test_worker_roll.py
        # stops real workers.
        # #CRITICAL: Timing: an idle worker leaves by an exception raised wherever
        # the signal lands. A log handler swallows it if that is while a line is
        # being written, and RQ itself notes no request for an idle worker, so it
        # would go on to take jobs until it is killed.
        # #VERIFY: the request is noted here; tests/unit/test_roster.py

        Args:
            signum (int): The signal.
            frame (FrameType | None): Where it arrived, unused.
        """
        self._told_to_stop = True
        self._stop_requested = True
        try:
            super().request_stop(signum, frame)
        finally:
            # An idle worker leaves the call above with StopRequested.
            self._sign_off()

    def run_maintenance_tasks(self) -> None:
        """Run RQ's maintenance, and stop here if a stop was lost during it.

        RQ looks for a noted request before it first waits for a job, but not
        when maintenance runs between two waits. Maintenance writes a line for
        every queue, which is where a signal to an idle worker can land.

        Raises:
            StopRequested: If the worker has been told to stop.
        """
        super().run_maintenance_tasks()
        if self._told_to_stop:
            raise StopRequested

    def maintain_heartbeats(self, job: RQJob) -> None:
        """Report on a running job, without undoing a stop.

        # #CRITICAL: Concurrency: RQ sends this heartbeat as a pipeline, so the
        # sign-on in it lands later than the check that allowed it. A stop that
        # arrives in between signs off first, so sign off again afterwards: the
        # process may be killed before the next heartbeat.
        # #VERIFY: tests/unit/test_roster.py

        Args:
            job (RQJob): The job being run.
        """
        super().maintain_heartbeats(job)
        if self._told_to_stop:
            self._sign_off()

    def _sign_off(self) -> None:
        if self._on_roll:
            try:
                roster.sign_off(self.connection, self._member.entry)
            except RedisError:
                logger.warning("Could not take this worker off the roll")

    def get_heartbeat_ttl(self, job: RQJob) -> int:
        """Give a running job longer before it counts as abandoned.

        Args:
            job (RQJob): The job being run.

        Returns:
            int: Seconds the next heartbeat stays valid.
        """
        return int(super().get_heartbeat_ttl(job)) + HEARTBEAT_MARGIN_SECONDS

    def heartbeat(
        self, timeout: int | None = None, pipeline: Pipeline | None = None
    ) -> None:
        """Keep this worker registered through a Redis outage it survives.

        # #CRITICAL: External Resources: an idle worker rides out an outage of
        # any length, but after a few minutes its registration has expired and
        # RQ never restores it. The worker would go on taking jobs while the
        # metrics count it as gone and the alert for a queue without workers
        # fires.
        # #VERIFY: every heartbeat registers the worker again. The commands come
        # after RQ's own, whose first reply maintain_heartbeats() reads.

        Args:
            timeout (int | None): Seconds the registration stays valid without
                another heartbeat, or None for RQ's default.
            pipeline (Pipeline | None): Redis pipeline to use.
        """
        valid = (timeout or self.worker_ttl + 60) + HEARTBEAT_MARGIN_SECONDS
        super().heartbeat(valid, pipeline)
        connection = self.connection if pipeline is None else pipeline
        worker_registration.register(self, pipeline)
        # A record that expired comes back with the heartbeat alone.
        if self.birth_date is not None:
            record = {**self.serialize(), "state": self.get_state()}
            for field, value in record.items():
                connection.hsetnx(self.key, field, value)
        # The process that runs a job calls this too; only the worker is listed.
        if self._on_roll and not self.is_horse:
            if self._told_to_stop:
                # A heartbeat under way when the stop arrived may have signed on.
                roster.sign_off(connection, self._member.entry)
            else:
                roster.sign_on(connection, self._member)

    def perform_job(self, job: RQJob, queue: Queue) -> bool:
        """Run a job, keeping its personal data out of error reports.

        Args:
            job (RQJob): The job.
            queue (Queue): The queue it came from.

        Returns:
            bool: True if the job function returned normally.
        """
        if not self.reports_errors:
            return super().perform_job(job, queue)
        with redacting(*_personal_values(job)):
            return super().perform_job(job, queue)


def _retry_redis_commands() -> None:
    """Make this process and the ones it forks ride out a Redis restart.

    # #CRITICAL: External Resources: without retries, one failed heartbeat while
    # Redis restarts stops the worker, and the job it was running is lost.
    # #VERIFY: applied to both shared pools before the worker is built, so the
    # job and scheduler processes inherit it.
    """
    retry = Retry(ExponentialBackoff(cap=5, base=0.5), REDIS_RETRIES)
    for decode in (True, False):
        get_redis_client(decode_responses=decode).connection_pool.set_retry(retry)


def main(argv: list[str] | None = None) -> None:
    """Run the worker until it is stopped.

    Args:
        argv (list[str] | None): Command line arguments. Defaults to `sys.argv`.
    """
    parser = argparse.ArgumentParser(description="Process uploaded files.")
    parser.add_argument(
        "--burst", action="store_true", help="exit once the queues are empty"
    )
    parser.add_argument(
        "--queues",
        nargs="+",
        choices=PRIORITY_QUEUES,
        default=list(PRIORITY_QUEUES),
        help="priorities to take jobs of (default: all, highest first)",
    )
    parser.add_argument(
        "--no-recordings",
        action="store_true",
        help="leave recordings to other workers, so that they never keep this one busy",
    )
    args = parser.parse_args(argv)

    setup_logging(
        level=settings.log_level,
        json_logs=settings.json_logs,
        include_timestamp=settings.include_timestamp,
    )
    PipelineWorker.reports_errors = init_sentry("worker")
    for pipeline, config in get_pipeline_config().pipelines.items():
        if not config.url:
            logger.warning(
                "Pipeline has no URL; its jobs will fail",
                pipeline=pipeline.value,
                service=config.name,
            )

    _retry_redis_commands()
    worker = PipelineWorker(
        # Highest priority first, whatever order they were named in.
        queues_for(
            cast("list[str]", args.queues),
            recordings=not cast("bool", args.no_recordings),
        ),
        # RQ stores pickled bytes, so responses must not be decoded.
        connection=get_redis_client(decode_responses=False),
        work_horse_killed_handler=on_work_horse_killed,
        exception_handlers=[on_job_failure],
        # One that exits when the queues are empty is not expected to stay.
        on_roll=not args.burst,
        worker_ttl=WORKER_TTL_SECONDS,
        maintenance_interval=MAINTENANCE_INTERVAL_SECONDS,
    )
    worker.work(burst=args.burst, with_scheduler=True)


if __name__ == "__main__":
    main()
