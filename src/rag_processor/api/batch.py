"""Batch and job API endpoints.

Lists a user's batches, reports batch and job status, serves results and
retries failed jobs.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from starlette.background import BackgroundTask

from rag_processor.api.results import (
    has_result,
    result_files,
    safe_stem,
    write_zip,
)
from rag_processor.auth.dependencies import (
    batch_is_owned_by,
    ensure_batch_owned,
    get_current_user,
)
from rag_processor.auth.models import CloudflareUser
from rag_processor.core.config import settings
from rag_processor.models.batch import (
    TERMINAL_BATCH_STATUSES,
    BatchStatus,
)
from rag_processor.models.job import (
    FileClassification,
    Job,
    JobAttempt,
    JobStatus,
    Pipeline,
)
from rag_processor.models.job_errors import is_retryable, suggested_action_for
from rag_processor.models.job_warnings import JobWarning
from rag_processor.queue.client import get_queue_client
from rag_processor.queue.estimate import estimate_time_remaining, rounded
from rag_processor.queue.jobs import (
    get_batch_status_async,
    get_job_status_async,
    retry_failed_job,
)
from rag_processor.queue.redis_store import get_redis_store

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from rag_processor.models.batch import Batch

router = APIRouter(prefix="/batch", tags=["batch"])

# Describes the files of a batch archive. No result folder can have this name.
METADATA_NAME = "metadata.json"


class JobDetailResponse(BaseModel):
    """Response model for job details.

    Attributes:
        job_id (UUID): Unique job identifier.
        batch_id (UUID): Parent batch identifier.
        trace_id (UUID): Identifies the processing run in the logs of every service.
        filename (str): Original filename.
        file_type (str): MIME type of the file.
        file_size_bytes (int): Size in bytes.
        classification (FileClassification): File classification.
        pipeline (Pipeline): Target processing pipeline.
        status (JobStatus): Current job status.
        error_code (str | None): Machine-readable failure reason.
        error_message (str | None): Error message if failed.
        suggested_action (str | None): What the user can do about the failure.
        has_result (bool): Whether there is a result to download.
        warnings (list[JobWarning]): What the result is missing. A completed job
            with warnings is not complete.
        retry_count (int): Number of retry attempts.
        retryable (bool): Whether the job failed for a reason that running it
            again could overcome.
        previous_attempts (list[JobAttempt]): Failed runs before this one, oldest
            first.
        created_at (str): When the job was created.
        started_at (str | None): When processing started.
        completed_at (str | None): When processing completed.
    """

    job_id: UUID
    batch_id: UUID
    trace_id: UUID
    filename: str
    file_type: str
    file_size_bytes: int
    classification: FileClassification
    pipeline: Pipeline
    status: JobStatus
    error_code: str | None = None
    error_message: str | None = None
    suggested_action: str | None = None
    has_result: bool = False
    warnings: list[JobWarning] = Field(default_factory=list)
    retry_count: int = 0
    retryable: bool = False
    previous_attempts: list[JobAttempt] = Field(default_factory=list)
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None

    @classmethod
    def from_job(cls, job: Job) -> JobDetailResponse:
        """Build the response for a job.

        Args:
            job (Job): The stored job.

        Returns:
            JobDetailResponse: What the API returns for it.
        """
        return cls(
            job_id=job.job_id,
            batch_id=job.batch_id,
            trace_id=job.trace_id,
            filename=job.filename,
            file_type=job.file_type,
            file_size_bytes=job.file_size_bytes,
            classification=job.classification,
            pipeline=job.routed_to,
            status=job.status,
            error_code=job.error_code,
            error_message=job.error_message,
            suggested_action=suggested_action_for(job.error_code),
            has_result=has_result(job),
            warnings=job.warnings,
            retry_count=job.retry_count,
            retryable=(job.status is JobStatus.FAILED and is_retryable(job.error_code)),
            previous_attempts=job.previous_attempts,
            created_at=job.created_at.isoformat(),
            started_at=job.started_at.isoformat() if job.started_at else None,
            completed_at=job.completed_at.isoformat() if job.completed_at else None,
        )


class TimeRemaining(BaseModel):
    """How long an unfinished batch is expected to take from now.

    A range, from how long recent files took (documents of the same type and
    similar size; recordings of the same type, by the length of their audio),
    what is queued ahead and which workers are there (`queue/estimate.py`). It
    assumes that nothing further is uploaded.

    Attributes:
        low_seconds (int): Seconds if things go quickly.
        high_seconds (int): Seconds if they go slowly.
    """

    low_seconds: int
    high_seconds: int


class BatchDetailResponse(BaseModel):
    """Response model for batch details.

    Attributes:
        batch_id (UUID): Unique batch identifier.
        created_by_email (str): Email of the user who created the batch.
        status (BatchStatus): Current batch status.
        total_files (int): Total number of files in the batch.
        completed_files (int): Number of completed files.
        failed_files (int): Number of failed files.
        warning_files (int): Completed files whose result is missing something.
        created_at (str): When the batch was created.
        jobs (list[JobDetailResponse]): List of jobs in the batch.
        time_remaining (TimeRemaining | None): When the last file is expected to
            be done. Null for a finished batch, and whenever that cannot be said
            from what is known.
    """

    batch_id: UUID
    created_by_email: str
    status: BatchStatus
    total_files: int
    completed_files: int = 0
    failed_files: int = 0
    warning_files: int = 0
    created_at: str
    jobs: list[JobDetailResponse] = Field(default_factory=list)
    time_remaining: TimeRemaining | None = None


class BatchSummaryResponse(BaseModel):
    """One batch in the list.

    Attributes:
        batch_id (UUID): Unique batch identifier.
        status (BatchStatus): Current batch status.
        total_files (int): Total number of files in the batch.
        completed_files (int): Number of completed files.
        failed_files (int): Number of failed files.
        warning_files (int): Completed files whose result is missing something.
        created_at (str): When the batch was created.
        updated_at (str): When the batch last changed.
    """

    batch_id: UUID
    status: BatchStatus
    total_files: int
    completed_files: int
    failed_files: int
    warning_files: int = 0
    created_at: str
    updated_at: str


class BatchListResponse(BaseModel):
    """A page of the user's batches.

    Attributes:
        batches (list[BatchSummaryResponse]): Batches on this page, newest first.
        total (int): Number of batches that match, on all pages.
        limit (int): Page size that was applied.
        offset (int): Number of batches skipped.
    """

    batches: list[BatchSummaryResponse]
    total: int
    limit: int
    offset: int


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List batches",
    description=(
        "List the signed-in user's batches, newest first. Batches expire after "
        "the job retention period."
    ),
)
async def list_batches(
    user: Annotated[CloudflareUser, Depends(get_current_user)],
    status_filter: Annotated[BatchStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> BatchListResponse:
    """List the user's batches.

    Args:
        user (Annotated[CloudflareUser, Depends(get_current_user)]): Authenticated user.
        status_filter (Annotated[BatchStatus | None, Query(alias='status')]): Only
            batches with this status.
        limit (Annotated[int, Query(ge=1, le=100)]): Page size.
        offset (Annotated[int, Query(ge=0)]): Batches to skip.

    Returns:
        BatchListResponse: One page of batches.
    """
    batches = await asyncio.to_thread(
        get_redis_store().get_batches_by_email, user.email
    )
    matching = [
        batch
        for batch in batches
        if batch_is_owned_by(
            batch, requester_user_id=user.user_id, requester_email=user.email
        )
        and status_filter in (None, batch.status)
    ]
    return BatchListResponse(
        batches=[
            BatchSummaryResponse(
                batch_id=batch.batch_id,
                status=batch.status,
                total_files=batch.total_files,
                completed_files=batch.completed_files,
                failed_files=batch.failed_files,
                warning_files=batch.warning_files,
                created_at=batch.created_at.isoformat(),
                updated_at=batch.updated_at.isoformat(),
            )
            for batch in matching[offset : offset + limit]
        ],
        total=len(matching),
        limit=limit,
        offset=offset,
    )


async def _owned_job(job_id: UUID, user: CloudflareUser) -> Job:
    """Load a job that belongs to the user.

    Args:
        job_id (UUID): Job identifier.
        user (CloudflareUser): The caller.

    Returns:
        Job: The job.

    Raises:
        HTTPException: 404 if there is no such job or it is someone else's.
    """
    not_found = f"Job {job_id} not found"
    job = await get_job_status_async(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=not_found)

    # A job inherits ownership from its parent batch.
    batch, _ = await get_batch_status_async(job.batch_id)
    ensure_batch_owned(
        batch, batch_id=job.batch_id, user=user, not_found_detail=not_found
    )
    return job


def _time_remaining(batch: Batch, jobs: list[Job]) -> TimeRemaining | None:
    """Estimate how long a batch still needs.

    Args:
        batch (Batch): The batch.
        jobs (list[Job]): Its jobs.

    Returns:
        TimeRemaining | None: The range, or None if there is nothing to wait for
            or no honest estimate.
    """
    estimate = estimate_time_remaining(
        batch, jobs, get_redis_store(), get_queue_client().queue_lists()
    )
    if estimate is None:
        return None
    low, high = rounded(estimate)
    return TimeRemaining(low_seconds=low, high_seconds=high)


def _attachment(path: Path, filename: str, media_type: str) -> FileResponse:
    """Send a file as a download that browsers do not cache or render.

    Args:
        path (Path): File to send.
        filename (str): Name to save it as.
        media_type (str): Content type.

    Returns:
        FileResponse: The response.
    """
    return FileResponse(
        path,
        filename=filename,
        media_type=media_type,
        headers={"Cache-Control": "private, no-store"},
    )


async def _zip_attachment(
    entries: list[tuple[str, Path]],
    filename: str,
    texts: Mapping[str, str] | None = None,
) -> FileResponse:
    """Package files and send the archive, deleting it afterwards.

    Args:
        entries (list[tuple[str, Path]]): Name in the archive and source file.
        filename (str): Name to save the archive as.
        texts (Mapping[str, str] | None): Further members given as text.

    Returns:
        FileResponse: The response.
    """
    archive = await asyncio.to_thread(write_zip, entries, texts)
    response = _attachment(archive, filename, "application/zip")
    response.background = BackgroundTask(archive.unlink, missing_ok=True)
    return response


def _describe_job(
    job: Job, folder: str | None, result_names: list[str]
) -> dict[str, object]:
    """Describe one file of a batch for the archive's metadata.

    Args:
        job (Job): The job.
        folder (str | None): Its folder in the archive, or None if it has none.
        result_names (list[str]): Names of its results in the archive.

    Returns:
        dict[str, object]: The entry.
    """
    details = JobDetailResponse.from_job(job)
    return {
        "name": details.filename,
        "status": details.status.value,
        "error_code": details.error_code,
        "warnings": [warning.model_dump() for warning in details.warnings],
        "trace_id": str(details.trace_id),
        "started_at": details.started_at,
        "completed_at": details.completed_at,
        "path": folder,
        "result_files": result_names,
    }


def _batch_metadata(batch: Batch, files: list[dict[str, object]]) -> str:
    """Write the description of a batch archive.

    Personal data about the uploader stays out: the archive is often passed on.

    Args:
        batch (Batch): The batch.
        files (list[dict[str, object]]): One entry per file, in upload order.

    Returns:
        str: JSON.
    """
    metadata = {
        "batch_id": str(batch.batch_id),
        "status": batch.status.value,
        "created_at": batch.created_at.isoformat(),
        "updated_at": batch.updated_at.isoformat(),
        "files": files,
    }
    return json.dumps(metadata, indent=2, ensure_ascii=False)


@router.get(
    "/job/{job_id}/result",
    response_class=FileResponse,
    summary="Download a job result",
    description=(
        "Download what processing produced for one file. A single result file "
        "is sent as it is, several are sent as a ZIP archive."
    ),
    responses={404: {"description": "Job or result not found"}},
)
async def get_job_result(
    job_id: UUID,
    user: Annotated[CloudflareUser, Depends(get_current_user)],
) -> FileResponse:
    """Download one job's result.

    Args:
        job_id (UUID): Job identifier.
        user (Annotated[CloudflareUser, Depends(get_current_user)]): Authenticated user.

    Returns:
        FileResponse: The result file or a ZIP of the result files.

    Raises:
        HTTPException: 404 if the caller has no such job or it has no result.
    """
    job = await _owned_job(job_id, user)
    files = await asyncio.to_thread(result_files, job)
    if not files:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="This job has no result")

    stem = safe_stem(job.filename)
    if len(files) == 1:
        (only,) = files
        media_type = "application/json" if only.suffix == ".json" else "text/plain"
        return _attachment(only, f"{stem}-result{only.suffix}", media_type)
    return await _zip_attachment(
        [(path.name, path) for path in files], f"{stem}-results.zip"
    )


@router.get(
    "/{batch_id}/results",
    response_class=FileResponse,
    summary="Download batch results",
    description=(
        "Download the results of every completed job as one ZIP archive. Its "
        "`metadata.json` lists every file of the batch with its status, error "
        "code, warnings, trace ID and folder in the archive."
    ),
    responses={404: {"description": "Batch or results not found"}},
)
async def get_batch_results(
    batch_id: UUID,
    user: Annotated[CloudflareUser, Depends(get_current_user)],
) -> FileResponse:
    """Download all results of a batch.

    Args:
        batch_id (UUID): Batch identifier.
        user (Annotated[CloudflareUser, Depends(get_current_user)]): Authenticated user.

    Returns:
        FileResponse: ZIP with one folder per completed job and a description
        of all jobs.

    Raises:
        HTTPException: 404 if the caller has no such batch or it has no results.
    """
    batch, jobs = await get_batch_status_async(batch_id)
    batch = ensure_batch_owned(
        batch,
        batch_id=batch_id,
        user=user,
        not_found_detail=f"Batch {batch_id} not found",
    )

    ordered = sorted(jobs, key=lambda job: (job.created_at, str(job.job_id)))
    entries: list[tuple[str, Path]] = []
    described: list[dict[str, object]] = []
    for number, job in enumerate(ordered, start=1):
        # The number keeps folders apart when two uploads share a name.
        folder = f"{number:03d}-{safe_stem(job.filename)}"
        files = await asyncio.to_thread(result_files, job)
        names = [f"{folder}/{path.name}" for path in files]
        entries.extend(zip(names, files, strict=True))
        described.append(_describe_job(job, folder if names else None, names))
    if not entries:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="This batch has no results"
        )

    return await _zip_attachment(
        entries,
        f"batch-{str(batch_id)[:8]}-results.zip",
        {METADATA_NAME: _batch_metadata(batch, described)},
    )


@router.post(
    "/job/{job_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Retry a failed job",
    description="Queue a failed job again, using the file that was uploaded.",
    responses={
        404: {"description": "Job not found"},
        409: {"description": "The job has not failed"},
        503: {"description": "Background processing is not available"},
    },
)
async def retry_job(
    job_id: UUID,
    user: Annotated[CloudflareUser, Depends(get_current_user)],
) -> JobDetailResponse:
    """Run a failed job again.

    Args:
        job_id (UUID): Job identifier.
        user (Annotated[CloudflareUser, Depends(get_current_user)]): Authenticated user.

    Returns:
        JobDetailResponse: The queued job.

    Raises:
        HTTPException: 404 for an unknown job, 409 if it has not failed, 503 if
            it cannot be queued.
    """
    await _owned_job(job_id, user)
    unavailable = "Background processing is not available. Try again later."
    if not settings.enqueue_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=unavailable)

    try:
        job = await asyncio.to_thread(retry_failed_job, job_id)
    except (RedisError, OSError) as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail=unavailable
        ) from exc
    if job is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="Only a failed job can be retried"
        )
    return JobDetailResponse.from_job(job)


@router.get(
    "/{batch_id}",
    response_model=BatchDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get batch status",
    description=(
        "Get the status and details of a batch including all of its jobs, "
        "file metadata, and timestamps. While it is unfinished, "
        "`time_remaining` says how long it is expected to take, or is null when "
        "that cannot be estimated. Requires Cloudflare Access authentication."
    ),
    responses={
        404: {"description": "Batch not found"},
    },
)
async def get_batch(
    batch_id: UUID,
    user: Annotated[CloudflareUser, Depends(get_current_user)],
) -> BatchDetailResponse:
    """Get batch status and job list.

    Returns the current status of a batch and a detail record for every
    job that belongs to it, including classification, pipeline, retry
    count, and timestamps.

    Authentication: Requires a valid Cloudflare Access JWT.

    Args:
        batch_id (UUID): Batch identifier (UUID).
        user (Annotated[CloudflareUser, Depends(get_current_user)]): Authenticated user from Cloudflare Access.

    Returns:
        BatchDetailResponse: BatchDetailResponse with batch metadata and the list of jobs.
    """
    # Non-blocking Redis read (offloaded to a thread inside the wrapper).
    batch, jobs = await get_batch_status_async(batch_id)

    # 404 (not 403) for missing or non-owned batches; see ensure_batch_owned.
    batch = ensure_batch_owned(
        batch,
        batch_id=batch_id,
        user=user,
        not_found_detail=f"Batch {batch_id} not found",
    )

    return BatchDetailResponse(
        batch_id=batch.batch_id,
        created_by_email=batch.created_by_email,
        status=batch.status,
        total_files=batch.total_files,
        completed_files=batch.completed_files,
        failed_files=batch.failed_files,
        warning_files=batch.warning_files,
        created_at=batch.created_at.isoformat(),
        jobs=[JobDetailResponse.from_job(job) for job in jobs],
        # A finished batch, or one that nothing works on, costs no thread
        time_remaining=(
            await asyncio.to_thread(_time_remaining, batch, jobs)
            if settings.enqueue_enabled and batch.status not in TERMINAL_BATCH_STATUSES
            else None
        ),
    )


@router.get(
    "/job/{job_id}",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get job status",
    description=(
        "Get the status and details of a specific job, including pipeline "
        "routing, error message, retry count, and timestamps. Requires "
        "Cloudflare Access authentication."
    ),
    responses={
        404: {"description": "Job not found"},
    },
)
async def get_job(
    job_id: UUID,
    user: Annotated[CloudflareUser, Depends(get_current_user)],
) -> JobDetailResponse:
    """Get job status and details.

    Returns the current state of a single processing job, including the
    target pipeline, file metadata, retry information, and lifecycle
    timestamps.

    Authentication: Requires a valid Cloudflare Access JWT.

    Args:
        job_id (UUID): Job identifier (UUID).
        user (Annotated[CloudflareUser, Depends(get_current_user)]): Authenticated user from Cloudflare Access.

    Returns:
        JobDetailResponse: JobDetailResponse with job metadata and processing state.
    """
    job = await _owned_job(job_id, user)

    return JobDetailResponse.from_job(job)
