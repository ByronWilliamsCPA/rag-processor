"""Job submission and status tracking.

Functions for enqueuing jobs and checking their status.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from redis.exceptions import RedisError
from rq import get_current_job
from rq.exceptions import InvalidJobOperation
from rq.timeouts import JobTimeoutException

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import get_pipeline_config
from rag_processor.middleware.correlation import set_correlation_id
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
from rag_processor.models.job_errors import JobErrorCode, describe_job_error
from rag_processor.models.job_warnings import dump_warnings
from rag_processor.pipelines import PipelineError, run_pipeline
from rag_processor.queue.client import get_queue_client, parse_run_id, run_id
from rag_processor.queue.redis_store import get_redis_store
from rag_processor.utils.logging import get_logger
from rag_processor.websocket.events import (
    BatchEvent,
    EventType,
    create_batch_event,
    create_job_event,
    publish_event,
)

if TYPE_CHECKING:
    from collections.abc import Collection

    from redis.client import Pipeline

    from rag_processor.models.job import Pipeline as ProcessingPipeline
    from rag_processor.queue.client import HoldingKeys, QueueClient
    from rag_processor.queue.redis_store import BatchProgress, RedisStore

UTC = timezone.utc  # noqa: UP017

logger = get_logger(__name__)

# Time a job gets on top of its pipeline's own limit, to record the outcome. RQ
# stops the job at the end of it.
JOB_TIMEOUT_MARGIN_SECONDS = 60

# Extra time after the timeout before a silent job is declared lost. RQ enforces
# the timeout, so a job past this point has no live worker.
LOST_JOB_GRACE_SECONDS = 60

# How long a job must be missing from the queue before it is failed. Between
# taking a job and recording that it runs it, a worker holds it nowhere in Redis:
# for milliseconds, or for as long as it retries a Redis that is away
# (`worker.REDIS_OUTAGE_SECONDS`, which this must stay well above).
UNSTARTED_GRACE_SECONDS = 300


def _job_timeout(job: Job) -> int:
    """Return how long RQ lets a job run.

    Args:
        job (Job): The job.

    Returns:
        int: Seconds.
    """
    return _pipeline_timeout(job.routed_to)


def _pipeline_timeout(pipeline: ProcessingPipeline) -> int:
    """Return how long RQ lets a job of a pipeline run.

    Args:
        pipeline (ProcessingPipeline): The pipeline.

    Returns:
        int: Seconds.
    """
    config = get_pipeline_config().pipelines.get(pipeline)
    return (config.timeout if config else 0) + JOB_TIMEOUT_MARGIN_SECONDS


def seconds_running(pipeline: ProcessingPipeline, deadline: float, now: float) -> float:
    """Tell how long a running job has been running.

    Read back from the deadline that its worker recorded as it claimed the job,
    which is by the clock of the Redis server (see `RedisStore.server_time`).

    Args:
        pipeline (ProcessingPipeline): Pipeline of the job.
        deadline (float): The job's deadline.
        now (float): Current time, from the Redis server.

    Returns:
        float: Seconds since the job was claimed.
    """
    return now - (deadline - _pipeline_timeout(pipeline) - LOST_JOB_GRACE_SECONDS)


def _publish(event: BatchEvent) -> None:
    """Publish a live-update event without ever failing the caller.

    Args:
        event (BatchEvent): Event to publish.
    """
    # #ASSUME: External Resources: events are only a hint to refresh. The job
    # and batch records are the source of truth, so losing one is acceptable.
    # #VERIFY: call this after the matching record was written. The exception is
    # "queued": a worker can claim a job the moment it is written, so it is
    # announced first, to never arrive after "processing".
    try:
        publish_event(event)
    except (RedisError, OSError) as exc:
        logger.warning(
            "Could not publish batch event",
            event_type=event.event_type.value,
            batch_id=str(event.batch_id),
            error=str(exc),
        )


def _queue_job(client: QueueClient, job: Job, pipeline: Pipeline | None = None) -> Any:
    """Put the current run of a job on its queue.

    Args:
        client (QueueClient): Queue client.
        job (Job): The job.
        pipeline (Pipeline | None): Transaction to add the queue entry to, instead
            of queueing it at once.

    Returns:
        Any: The RQ job.
    """
    return client.enqueue(
        process_job_task,
        str(job.job_id),
        priority=job.priority,
        recording=job.is_recording,
        job_timeout=_job_timeout(job),
        job_id=run_id(job.job_id, job.trace_id),
        pipeline=pipeline,
    )


def enqueue_job(job: Job) -> str:
    """Submit a job to the queue.

    Saves the job to Redis and enqueues it for processing.

    Args:
        job (Job): Job to enqueue.

    Returns:
        str: RQ job ID.
    """
    # Save job to Redis
    store = get_redis_store()
    store.save_job(job)

    # Enqueue to RQ
    client = get_queue_client()
    rq_job = client.enqueue(
        process_job_task,
        str(job.job_id),
        priority=job.priority,
        recording=job.is_recording,
        job_timeout=_job_timeout(job),
    )

    logger.info(
        "Job enqueued for processing",
        job_id=str(job.job_id),
        batch_id=str(job.batch_id),
        rq_job_id=rq_job.id,
        priority=job.priority.value,
    )

    return rq_job.id


def enqueue_batch_jobs(batch: Batch, jobs: list[Job]) -> list[str]:
    """Submit a batch of jobs to the queue with all-or-nothing semantics.

    The batch, its jobs and their queue entries are written in one Redis
    transaction, so a process that dies on the way leaves all of them or none. If
    the call fails and Redis may have stored them all the same (the reply was
    lost), they are removed again before re-raising. That needs Redis back at
    once: if it stays away, the batch remains, although the caller was told it
    failed.

    Args:
        batch (Batch): Parent batch.
        jobs (list[Job]): Jobs to enqueue.

    Returns:
        list[str]: List of RQ job IDs, documents before recordings.

    Raises:
        Exception: Re-raises any enqueue failure after rolling back.
    """
    store = get_redis_store()
    client = get_queue_client()
    rq_jobs: list[Any] = []

    def queue_all(pipeline: Pipeline) -> None:
        # A failure part way keeps what was made, so a rollback knows how far
        # this got.
        # #CRITICAL: Timing: Redis hands a worker that is waiting the entry this
        # transaction adds first, not the one from the queue it names first. So
        # documents are added first, or an idle worker would start a recording
        # and leave a document of the same upload behind it.
        # #VERIFY: tests/e2e/test_recordings.py, with a worker that waits.
        rq_jobs.extend(
            _queue_job(client, job, pipeline)
            for job in sorted(jobs, key=lambda job: job.is_recording)
        )

    try:
        # Announced before anything is stored, so that no announcement can arrive
        # after a worker's "processing". Nobody has been told the batch ID yet.
        _publish(
            create_batch_event(
                EventType.BATCH_CREATED,
                batch.batch_id,
                batch.status.value,
                f"Batch created with {len(jobs)} file(s)",
                total_files=len(jobs),
            )
        )
        for job in jobs:
            _publish(
                create_job_event(
                    EventType.JOB_QUEUED,
                    job.batch_id,
                    job.job_id,
                    job.status.value,
                    f"{job.filename} is waiting to be processed",
                    filename=job.filename,
                )
            )
        # All jobs are saved before a worker can see any: it could otherwise
        # finish the first while that is the only one, and complete the batch.
        store.create_batch(batch, jobs, enqueue=queue_all)
    except Exception:
        logger.exception(
            "Failed to enqueue batch; rolling back",
            batch_id=str(batch.batch_id),
            enqueued=len(rq_jobs),
        )
        _rollback_enqueued_batch(store, batch, rq_jobs)
        raise

    logger.info(
        "Batch jobs enqueued",
        batch_id=str(batch.batch_id),
        total_jobs=len(jobs),
    )

    return [rq_job.id for rq_job in rq_jobs]


def _rollback_enqueued_batch(
    store: RedisStore,
    batch: Batch,
    enqueued_rq_jobs: list[Any],
) -> None:
    """Cancel the batch's RQ jobs and delete its Redis state.

    Best-effort: individual cancellation failures are logged but do not prevent
    the remaining cleanup, since this runs while handling an enqueue failure.
    Usually the transaction was refused and there is nothing to remove.

    Note: ``rq_job.cancel()`` only removes a job that is still *queued*; it
    cannot stop one a worker has already started. That worker cannot bring the
    deleted job back: ``RedisStore.update_job_status`` never creates a record.

    Args:
        store (RedisStore): Redis store used to delete the batch and its jobs.
        batch (Batch): The batch being rolled back.
        enqueued_rq_jobs (list[Any]): RQ jobs that may have been queued.
    """
    for rq_job in enqueued_rq_jobs:
        try:
            rq_job.cancel()
            rq_job.delete()
        except InvalidJobOperation:
            continue  # Never stored: the transaction did not go through
        except Exception:  # noqa: BLE001 - best-effort cleanup during rollback
            logger.warning(
                "Failed to cancel enqueued RQ job during rollback",
                rq_job_id=getattr(rq_job, "id", None),
            )
    store.delete_batch(batch.batch_id)


def get_job_status(job_id: UUID | str) -> Job | None:
    """Get the current status of a job.

    Args:
        job_id (UUID | str): Job identifier.

    Returns:
        Job | None: Job if found, None otherwise.
    """
    store = get_redis_store()
    return store.get_job(job_id)


def get_batch_status(batch_id: UUID | str) -> tuple[Batch | None, list[Job]]:
    """Get the current status of a batch and its jobs.

    Args:
        batch_id (UUID | str): Batch identifier.

    Returns:
        tuple[Batch | None, list[Job]]: Tuple of (Batch, list of Jobs). Batch is None if not found.
    """
    store = get_redis_store()
    batch = store.get_batch(batch_id)

    if batch is None:
        return None, []

    jobs = store.get_batch_jobs(batch_id)
    return batch, jobs


async def get_job_status_async(job_id: UUID | str) -> Job | None:
    """Async, non-blocking wrapper around :func:`get_job_status`.

    The underlying store uses a synchronous Redis client (shared with the RQ
    worker), so the blocking call is offloaded to a worker thread to avoid
    stalling the event loop in async HTTP/WebSocket handlers.

    Args:
        job_id (UUID | str): Job identifier.

    Returns:
        Job | None: Job if found, None otherwise.
    """
    return await asyncio.to_thread(get_job_status, job_id)


async def get_batch_status_async(
    batch_id: UUID | str,
) -> tuple[Batch | None, list[Job]]:
    """Async, non-blocking wrapper around :func:`get_batch_status`.

    Offloads the synchronous Redis reads to a worker thread so async handlers
    do not block the event loop.

    Args:
        batch_id (UUID | str): Batch identifier.

    Returns:
        tuple[Batch | None, list[Job]]: Tuple of (Batch, list of Jobs). Batch is None if not found.
    """
    return await asyncio.to_thread(get_batch_status, batch_id)


def update_batch_progress(batch_id: UUID | str) -> None:
    """Recount a batch and announce it if this call finished it.

    Args:
        batch_id (UUID | str): Batch identifier.
    """
    progress = get_redis_store().refresh_batch_progress(batch_id)

    if progress is None:
        logger.warning("Batch not found for progress update", batch_id=str(batch_id))
        return

    logger.debug(
        "Batch progress updated",
        batch_id=str(batch_id),
        status=progress.status.value,
        completed=progress.completed,
        failed=progress.failed,
        total=progress.total,
    )
    if progress.just_finished:
        _publish(_batch_finished_event(batch_id, progress))


def _batch_finished_event(batch_id: UUID | str, progress: BatchProgress) -> BatchEvent:
    """Build the event that announces a finished batch.

    A partly failed batch is announced as `batch_completed` with the status
    `partial`; `batch_failed` means nothing succeeded.

    Args:
        batch_id (UUID | str): Batch identifier.
        progress (BatchProgress): Final counts and status.

    Returns:
        BatchEvent: The event to publish.
    """
    event_type = (
        EventType.BATCH_FAILED
        if progress.status is BatchStatus.FAILED
        else EventType.BATCH_COMPLETED
    )
    return create_batch_event(
        event_type,
        UUID(str(batch_id)),
        progress.status.value,
        f"{progress.completed} of {progress.total} file(s) processed",
        completed_files=progress.completed,
        failed_files=progress.failed,
        total_files=progress.total,
    )


def _reason_to_skip(store: RedisStore, job: Job) -> str | None:
    """Tell why a delivered job must not be claimed, if so.

    Args:
        store (RedisStore): Redis store.
        job (Job): The job as stored.

    Returns:
        str | None: The reason, or None to go ahead.
    """
    # An enqueue that failed partway deletes its batch, but cannot recall a job
    # a worker has already picked up.
    if store.get_batch(job.batch_id) is None:
        return "Parent batch not found"
    # A worker that stalled after taking a job can deliver it once the job has
    # been failed and retried. The retry has a queue entry of its own.
    run = _current_run()
    if run is not None and run != str(job.trace_id):
        return "Earlier run"
    return None


def process_job_task(job_id: str) -> dict[str, str]:
    """RQ task to process a job.

    Runs in an RQ worker. Claims the job, runs its pipeline, and records the
    outcome on the job and its batch.

    Args:
        job_id (str): Job identifier.

    Returns:
        dict[str, str]: Result dictionary with status.
    """
    store = get_redis_store()
    job = store.get_job(job_id)

    if job is None:
        logger.error("Job not found for processing", job_id=job_id)
        return {"status": "error", "error": "Job not found"}

    # Logs of this run, here and in the downstream service, share the trace ID.
    set_correlation_id(str(job.trace_id))

    reason = _reason_to_skip(store, job)
    if reason:
        logger.warning(
            "Skipping job",
            job_id=job_id,
            batch_id=str(job.batch_id),
            reason=reason,
        )
        return {"status": "skipped", "job_id": job_id, "error": reason}

    # #CRITICAL: Concurrency: RQ can hand the same job to a second worker, and
    # the batch may be deleted between the check above and this write.
    # #VERIFY: claim the job with a compare-and-set, which fails if it is gone, no
    # longer queued or at another run. The deadline is recorded first, so a worker
    # that dies right after claiming is still found by fail_stale_jobs().
    store.mark_active(
        job_id, store.server_time() + _job_timeout(job) + LOST_JOB_GRACE_SECONDS
    )
    claimed = store.update_job_status(
        job_id,
        status=JobStatus.PROCESSING.value,
        started_at=datetime.now(tz=UTC).isoformat(),
        expected_status=(JobStatus.QUEUED,),
        expected_trace_id=job.trace_id,
    )
    if not claimed:
        logger.warning(
            "Job is no longer queued; skipping",
            job_id=job_id,
            batch_id=str(job.batch_id),
        )
        return {"status": "skipped", "job_id": job_id, "error": "Job not queued"}

    logger.info(
        "Processing job",
        job_id=job_id,
        batch_id=str(job.batch_id),
        filename=job.filename,
        pipeline=job.routed_to.value,
    )
    _publish(
        create_job_event(
            EventType.JOB_PROCESSING,
            job.batch_id,
            job.job_id,
            JobStatus.PROCESSING.value,
            f"Processing {job.filename}",
            filename=job.filename,
        )
    )
    update_batch_progress(job.batch_id)

    started = time.monotonic()
    try:
        outcome = run_pipeline(job)
    except Exception as exc:
        # Worker boundary: any pipeline failure must be recorded against the
        # job and reflected in the batch rather than crashing the worker and
        # leaving the batch stuck in PROCESSING.
        if isinstance(exc, PipelineError):
            # A known reason, so the traceback would add nothing.
            code = exc.code
            logger.warning(
                "Job failed",
                job_id=job_id,
                batch_id=str(job.batch_id),
                error_code=code.value,
                detail=exc.detail,
            )
        else:
            code = (
                JobErrorCode.TIMEOUT
                if isinstance(exc, JobTimeoutException)
                else JobErrorCode.INTERNAL_ERROR
            )
            logger.exception(
                "Job processing failed",
                job_id=job_id,
                batch_id=str(job.batch_id),
            )
        # If Redis itself is down these writes fail too. Swallow that so the
        # worker exits cleanly: the job keeps its deadline in the active set, so
        # fail_stale_jobs() records the failure once Redis is back.
        try:
            _fail_job(store, job, code)
        except Exception:
            logger.exception(
                "Failed to record job failure (Redis may be unavailable)",
                job_id=job_id,
                batch_id=str(job.batch_id),
            )
        if code not in _FILE_FAILURES:
            _note_run(store, job, None)
        return {"status": "failed", "job_id": job_id, "error": str(exc)}

    completed = store.update_job_status(
        job_id,
        status=JobStatus.COMPLETED.value,
        result_path=outcome.result_path,
        warnings=dump_warnings(list(outcome.warnings)),
        completed_at=datetime.now(tz=UTC).isoformat(),
        expected_status=(JobStatus.PROCESSING,),
        # This run may have been given up and the job queued again since.
        expected_trace_id=job.trace_id,
    )
    if not completed:
        # Nothing refers to these results, so nothing would ever remove them.
        shutil.rmtree(
            Path(settings.result_dir) / outcome.result_path, ignore_errors=True
        )
        logger.warning(
            "Job finished after it was deleted or marked failed; result ignored",
            job_id=job_id,
            batch_id=str(job.batch_id),
        )
        return {"status": "skipped", "job_id": job_id, "error": "Job not processing"}

    # Before the announcement, so that the request it causes sees this run.
    _note_run(store, job, time.monotonic() - started)
    _publish(
        create_job_event(
            EventType.JOB_COMPLETED,
            job.batch_id,
            job.job_id,
            JobStatus.COMPLETED.value,
            (
                f"{job.filename} is done, but the result is not complete"
                if outcome.warnings
                else f"{job.filename} is done"
            ),
            filename=job.filename,
            warnings=[warning.code for warning in outcome.warnings],
        )
    )
    update_batch_progress(job.batch_id)
    # After the recount: a process that dies before it leaves the deadline, and
    # the sweeper then recounts.
    store.clear_active(job_id, job.trace_id)
    logger.info("Job completed", job_id=job_id, batch_id=str(job.batch_id))

    return {"status": "completed", "job_id": job_id}


# Failures that the file caused. They say nothing about how the service is doing.
_FILE_FAILURES = frozenset(
    {
        JobErrorCode.FILE_MISSING,
        JobErrorCode.FILE_REJECTED,
        JobErrorCode.FILE_TOO_LARGE,
        JobErrorCode.PROCESSING_FAILED,
        JobErrorCode.UNSUPPORTED_FILE_TYPE,
    }
)


def _note_run(store: RedisStore, job: Job, seconds: float | None) -> None:
    """Keep what a run says about the speed of its service, for time estimates.

    Never fails the job: without the note there is only no estimate, or one from
    older runs.

    Args:
        store (RedisStore): Redis store.
        job (Job): The job that ran.
        seconds (float | None): How long it took, or None if the service failed.
    """
    try:
        if seconds is None:
            store.record_pipeline_failure(job.routed_to.value)
        elif job.is_recording:
            # By the length of the audio, never the size of the file
            store.record_recording_time(
                job.routed_to.value, job.file_type, job.duration_seconds, seconds
            )
        else:
            store.record_run_time(
                job.routed_to.value, job.file_type, job.file_size_bytes, seconds
            )
    except RedisError as exc:
        logger.warning(
            "Could not record how long a job took",
            job_id=str(job.job_id),
            error=str(exc),
        )


def _current_run() -> str | None:
    """Return the run that the RQ job being executed stands for.

    Returns:
        str | None: The run, or None outside a worker and for jobs queued by an
            earlier release.
    """
    rq_job = get_current_job()
    return parse_run_id(rq_job.id)[1] if rq_job else None


def _fail_job(
    store: RedisStore,
    job: Job,
    code: JobErrorCode,
    *,
    expected_status: Collection[JobStatus] = (JobStatus.QUEUED, JobStatus.PROCESSING),
) -> bool:
    """Record a failure on a job that has not finished, and update its batch.

    Args:
        store (RedisStore): Redis store.
        job (Job): The job that failed.
        code (JobErrorCode): Why it failed.
        expected_status (Collection[JobStatus]): Fail it only in these states.

    Returns:
        bool: True if this call marked the job failed, False if it had already
            finished or no longer exists.
    """
    message = describe_job_error(code).message
    failed = store.update_job_status(
        job.job_id,
        status=JobStatus.FAILED.value,
        error_code=code.value,
        error_message=message,
        completed_at=datetime.now(tz=UTC).isoformat(),
        expected_status=expected_status,
        expected_trace_id=job.trace_id,
    )
    if failed:
        _publish(
            create_job_event(
                EventType.JOB_FAILED,
                job.batch_id,
                job.job_id,
                JobStatus.FAILED.value,
                message,
                filename=job.filename,
                error_code=code.value,
            )
        )
    elif JobStatus.PROCESSING not in expected_status:
        # A worker may have claimed it just now: its deadline must stay.
        return False
    # Recount even if the job was already failed: an earlier attempt may have
    # been interrupted between the two writes.
    update_batch_progress(job.batch_id)
    store.clear_active(job.job_id, job.trace_id)
    store.forget_waiting(run_id(job.job_id, job.trace_id))
    return failed


def retry_failed_job(job_id: UUID | str) -> Job | None:
    """Put a failed job back in its queue.

    Args:
        job_id (UUID | str): Job identifier.

    Returns:
        Job | None: The queued job, or None if it is not failed or no longer
            exists.

    Raises:
        Exception: If the queue does not accept the job. The job stays failed.
    """
    store = get_redis_store()
    failed = store.get_job(job_id)
    if failed is None or failed.status is not JobStatus.FAILED:
        return None
    trace_id = uuid4()
    queued = failed.model_copy(update={"trace_id": trace_id})
    client = get_queue_client()

    # Announced before it is queued, so it cannot arrive after "processing".
    _publish(
        create_job_event(
            EventType.JOB_QUEUED,
            queued.batch_id,
            queued.job_id,
            JobStatus.QUEUED.value,
            f"{queued.filename} is waiting to be processed",
            filename=queued.filename,
        )
    )

    try:
        reset = store.requeue_failed_job(
            job_id,
            trace_id,
            enqueue=lambda pipeline: _queue_job(client, queued, pipeline),
        )
    except Exception:
        logger.exception("Failed to enqueue a retried job", job_id=str(job_id))
        raise
    job = store.get_job(job_id)
    if not reset or job is None:
        return None
    update_batch_progress(job.batch_id)

    logger.info("Job queued again", job_id=str(job_id), batch_id=str(job.batch_id))
    return job


def fail_stale_jobs() -> int:
    """Fail jobs whose worker died before it could report a result.

    A worker that is killed (out of memory, container restart) writes nothing,
    which would leave the job and its batch in `processing` forever. Safe to run
    from several gateways at once.

    Returns:
        int: Number of jobs marked failed.
    """
    store = get_redis_store()
    now = store.server_time()
    overdue = store.get_overdue_jobs(now)
    return sum(fail_lost_job(job_id, overdue_at=now) for job_id in overdue)


def fail_lost_job(
    job_id: str, run: str | None = None, *, overdue_at: float | None = None
) -> bool:
    """Fail a job whose worker is gone.

    Does nothing to a job that has finished, so it is safe to call twice.

    Args:
        job_id (str): Job identifier.
        run (str | None): Run that was lost, if it is known. A job that has been
            retried since is left alone: RQ notices an abandoned run late, also
            after the user has queued the job again.
        overdue_at (float | None): Set when the job is failed because its deadline
            had passed at this time. It is then left alone if that no longer holds.

    Returns:
        bool: True if this call marked the job failed.
    """
    store = get_redis_store()
    try:
        job = store.get_job(job_id)
    except (KeyError, ValueError):
        # Overdue jobs come back in the same order every time, so raising here
        # would block recovery of every job behind this one for good.
        logger.exception("Unreadable job record; skipping", job_id=job_id)
        job = None
    if job is None:
        store.clear_active(job_id)
        return False
    if run is not None and run != str(job.trace_id):
        return False
    # #CRITICAL: Concurrency: the overdue list was read a while ago. Since then
    # another gateway may have failed the job, and the user may have retried it.
    # #VERIFY: look at the deadline again, after reading the job. A worker records
    # the deadline of a new run before it claims it, so either that shows here, or
    # the compare-and-set on the run read above fails.
    if overdue_at is not None and not store.is_overdue(job_id, overdue_at):
        return False
    failed = _fail_job(store, job, JobErrorCode.WORKER_LOST)
    if failed:
        logger.warning(
            "Job lost its worker; marked failed",
            job_id=job_id,
            batch_id=str(job.batch_id),
        )
    return failed


def fail_unstarted_jobs() -> int:
    """Fail queued jobs that the queue no longer has.

    A worker that stops after taking a job off its queue, before recording that it
    runs it, leaves the job in no queue and no registry: nothing would ever start
    it. The same is true of an entry removed by hand or by RQ's own cleanup.

    A job that the queue still has is never touched, however long it has waited.
    Safe to run from several gateways at once.

    Returns:
        int: Number of jobs marked failed.
    """
    store = get_redis_store()
    waiting = store.get_waiting_runs()
    if not waiting:
        return 0
    keys = get_queue_client().holding_keys()
    # A first, rough look, so that only a run that seems to be missing (or did the
    # last time) is examined one by one.
    held = {entry.split(":", 1)[0] for entry in store.get_queue_entries(keys)}
    # One clock for all gateways: one of them notes when a run went missing, and
    # another may be the one that finds the grace period over.
    now = store.server_time()
    return sum(
        _fail_if_unstarted(store, keys, run, now)
        for run, missing_since in waiting.items()
        if missing_since or run not in held
    )


def _fail_if_unstarted(
    store: RedisStore, keys: HoldingKeys, run: str, now: float
) -> bool:
    """Examine one run that may have been lost before it started.

    # #CRITICAL: Concurrency: a job that is waiting, running or deferred must not
    # be failed, and a worker may be taking it at this very moment.
    # #VERIFY: fail it only if two looks, UNSTARTED_GRACE_SECONDS apart, find it
    # in none of the places RQ keeps jobs, and only by a compare-and-set from
    # "queued". A worker claims with the same compare-and-set, so whichever comes
    # second does nothing: a job cannot be both failed here and run. A worker
    # that stalled longer than the grace period finds it failed and skips it.

    Args:
        store (RedisStore): Redis store.
        keys (HoldingKeys): Where the queues keep their jobs.
        run (str): The run.
        now (float): Current time, from the Redis server.

    Returns:
        bool: True if this call marked the job failed.
    """
    job_id, trace_id = parse_run_id(run)
    seen = store.inspect_waiting_run(run, keys)
    # Read second: a retry in between shows here, and leaves the new run alone.
    job = store.get_job(job_id)
    if (
        job is None
        or str(job.trace_id) != trace_id
        or seen.status != JobStatus.QUEUED.value
    ):
        if job is not None and job.status is JobStatus.FAILED:
            # Whoever failed it may have stopped before recounting the batch.
            update_batch_progress(job.batch_id)
        store.forget_waiting(run)
        return False
    if seen.held or not seen.missing_since:
        since = 0 if seen.held else now
        if since != seen.missing_since:
            store.set_missing_since(run, since)
        return False
    if now - seen.missing_since < UNSTARTED_GRACE_SECONDS:
        return False

    failed = _fail_job(
        store, job, JobErrorCode.NOT_STARTED, expected_status=(JobStatus.QUEUED,)
    )
    if failed:
        logger.warning(
            "Job left the queue without starting; marked failed",
            job_id=job_id,
            batch_id=str(job.batch_id),
        )
    return failed
