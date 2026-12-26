"""File ingestion API endpoints.

Provides endpoints for uploading files for RAG pipeline processing.
"""

from __future__ import annotations

import asyncio
import contextvars
import math
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from uuid import UUID, uuid4

import aiofiles
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field

from rag_processor.api.dependencies import get_file_router
from rag_processor.api.idempotency import IdempotencyKey, confirm_claim, run_once
from rag_processor.auth.dependencies import get_current_user
from rag_processor.auth.models import CloudflareUser
from rag_processor.core.config import settings
from rag_processor.middleware.upload_limit import (
    UploadLimitRoute,
    total_size_problem,
    upload_too_large,
)
from rag_processor.models.batch import Batch
from rag_processor.models.job import (
    FileClassification,
    Job,
    Pipeline,
    Priority,
)
from rag_processor.pipelines.runner import duration_limit, size_limit, size_limits
from rag_processor.queue.jobs import enqueue_batch_jobs
from rag_processor.routing import FileRouter
from rag_processor.routing.detector import MIME_EXTENSIONS
from rag_processor.routing.media_duration import read_length
from rag_processor.routing.mime import detect_mime_from_path
from rag_processor.routing.probe_pool import pdf_probe_executor
from rag_processor.routing.router import RoutingResult
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Generator

logger = get_logger(__name__)

router = APIRouter(prefix="/ingest", tags=["ingest"], route_class=UploadLimitRoute)

# How much of an upload is held in memory at a time.
UPLOAD_CHUNK_BYTES = 1024 * 1024

_MIB = 1024 * 1024
# How far over the service's length limit a recording may measure and still be
# accepted. Newer FFprobe releases take off the padding an MP3 encoder adds,
# under a second, which the headers read here include.
_DURATION_MARGIN_SECONDS = 5
# Spellings that people use besides the one a stored file is given.
_OTHER_EXTENSIONS = {".jpg": (".jpeg",), ".tiff": (".tif",)}


class UploadStatus(StrEnum):
    """What becomes of an upload, as the answer to it says.

    Only the upload response uses these values. Batches and jobs that can be
    looked up afterwards report `BatchStatus` and `JobStatus`.

    Attributes:
        QUEUED: Waiting to be processed. Its status can be followed.
        STORED: Stored only. Background processing is turned off, so nothing will
            process it and there is no status to follow.
    """

    QUEUED = "queued"
    STORED = "stored"


class JobResponse(BaseModel):
    """Response model for a job.

    Attributes:
        job_id (UUID): Unique job identifier.
        filename (str): Original filename.
        file_type (str): MIME type of the file.
        file_size_bytes (int): Size in bytes.
        status (UploadStatus): `queued`, or `stored` if it will not be processed.
        classification (FileClassification): File classification for routing.
        pipeline (Pipeline): Target processing pipeline.
    """

    job_id: UUID
    filename: str
    file_type: str
    file_size_bytes: int
    status: UploadStatus
    classification: FileClassification
    pipeline: Pipeline


class RejectedFile(BaseModel):
    """A file of an upload that was not accepted.

    Attributes:
        filename (str): Original filename.
        reason (str): Why the file was refused, in words meant for the user.
    """

    filename: str
    reason: str


class IngestResponse(BaseModel):
    """Response model for file ingestion.

    Attributes:
        batch_id (UUID): Unique batch identifier.
        status (UploadStatus): `queued`, or `stored` if nothing will be processed.
        total_files (int): Total number of files uploaded.
        jobs (list[JobResponse]): List of created jobs.
        tracked (bool): Whether the batch was queued, so its status can be
            followed. False when background processing is turned off.
        rejected (list[RejectedFile]): Files that were not accepted, with the reason.
        message (str): Human-readable message.
    """

    batch_id: UUID
    status: UploadStatus
    total_files: int
    jobs: list[JobResponse]
    tracked: bool = False
    rejected: list[RejectedFile] = Field(default_factory=list)
    message: str = Field(default="Files uploaded successfully")


class TypeLimit(BaseModel):
    """A smaller size limit that applies to some file types.

    Attributes:
        label (str): What the user calls these files.
        extensions (list[str]): Filename endings the limit applies to.
        max_file_size_mb (int): Largest accepted file, in units of 1024 * 1024 bytes.
    """

    label: str
    extensions: list[str]
    max_file_size_mb: int


class UploadLimits(BaseModel):
    """What an upload may contain.

    Attributes:
        max_file_size_mb (int): Largest accepted file of any type.
        max_files_per_upload (int): Most files in one upload.
        max_upload_total_mb (int): Largest combined size of one upload.
        type_limits (list[TypeLimit]): Smaller limits for some file types.
    """

    max_file_size_mb: int
    max_files_per_upload: int
    max_upload_total_mb: int
    type_limits: list[TypeLimit] = Field(default_factory=list)


@dataclass(frozen=True)
class StoredUpload:
    """An accepted file that has been stored and routed.

    Attributes:
        job_id (UUID): ID of the job that will process the file.
        filename (str): Original filename.
        path (Path): Where the file is stored.
        mime_type (str): Canonical MIME type.
        size_bytes (int): Size in bytes.
        routing (RoutingResult): Classification and target pipeline.
        duration_seconds (float | None): Length of a recording, if it is known.
    """

    job_id: UUID
    filename: str
    path: Path
    mime_type: str
    size_bytes: int
    routing: RoutingResult
    duration_seconds: float | None = None


class _FileRejectedError(Exception):
    """One file of an upload cannot be accepted. The others are unaffected.

    Args:
        reason (str): Why, in words meant for the user.
        too_large (bool): True if the file was refused because of its size.
    """

    def __init__(self, reason: str, *, too_large: bool = False) -> None:
        super().__init__(reason)
        self.too_large = too_large


@dataclass(frozen=True)
class _ReceivedUpload:
    """A file of the request that was written out, or refused on the way.

    Attributes:
        job_id (UUID): ID of the job that would process the file.
        filename (str): Original filename.
        temp_path (Path): Where the content is. Nothing is there if it was refused.
        refusal (_FileRejectedError | None): Why the copy was refused, if it was.
    """

    job_id: UUID
    filename: str
    temp_path: Path
    refusal: _FileRejectedError | None


def detect_mime_type(path: Path, filename: str) -> str:
    """Detect the canonical MIME type of a stored upload.

    Args:
        path (Path): Where the upload is stored.
        filename (str): Original filename from the upload.

    Returns:
        str: Detected MIME type string.
    """
    return detect_mime_from_path(path, filename)


async def _copy_to_disk(file: UploadFile, path: Path) -> None:
    """Copy an uploaded file to disk, stopping at the size limit.

    Args:
        file (UploadFile): The uploaded file.
        path (Path): Where to write the content. Must not exist yet.

    Raises:
        _FileRejectedError: If the file is empty or larger than the limit.
    """
    size = 0
    async with aiofiles.open(path, "xb") as stored:
        while chunk := await file.read(UPLOAD_CHUNK_BYTES):
            size += len(chunk)
            if size > settings.max_file_size_bytes:
                msg = f"File exceeds maximum size of {settings.max_file_size_mb}MB"
                raise _FileRejectedError(msg, too_large=True)
            await stored.write(chunk)
    if size == 0:
        msg = "File is empty"
        raise _FileRejectedError(msg)


def _detect_allowed_type(path: Path, filename: str) -> str:
    """Tell what a stored file is, and refuse a type that is not accepted.

    Blocks on file access, so it must not run on the event loop.

    Args:
        path (Path): Where the upload is stored.
        filename (str): Original filename from the upload.

    Returns:
        str: Canonical MIME type.

    Raises:
        _FileRejectedError: If the type is not allowed.
    """
    mime_type = detect_mime_type(path, filename)
    if mime_type not in settings.allowed_mime_types:
        msg = f"File type '{mime_type}' is not allowed"
        raise _FileRejectedError(msg)
    return mime_type


def _inspect_file(
    path: Path,
    filename: str,
    mime_type: str,
    file_router: FileRouter,
) -> tuple[RoutingResult, float | None]:
    """Pick the pipeline that takes a stored file, and check that it can.

    Blocks on file access, and for a PDF as long as the configured probe timeout,
    so it must not run on the event loop.

    Args:
        path (Path): Where the upload is stored.
        filename (str): Original filename from the upload.
        mime_type (str): Canonical MIME type of the file.
        file_router (FileRouter): Classifies the file and picks its pipeline.

    Returns:
        tuple[RoutingResult, float | None]: Routing decision, and for a recording
            its length if that is known.

    Raises:
        _FileRejectedError: If the file is unusable.
    """
    routing = file_router.route_from_path(path, filename, mime_type=mime_type)
    if routing.rejection_reason:
        raise _FileRejectedError(routing.rejection_reason)
    _check_service_limit(path.stat().st_size, routing.pipeline, mime_type, filename)
    return routing, _check_recording(path, routing.pipeline)


async def _inspect_off_loop(
    path: Path,
    filename: str,
    mime_type: str,
    file_router: FileRouter,
) -> tuple[RoutingResult, float | None]:
    """Run `_inspect_file` on a thread, a PDF on one of the probe threads.

    Its refusals pass through.

    Args:
        path (Path): Where the upload is stored.
        filename (str): Original filename from the upload.
        mime_type (str): Canonical MIME type of the file.
        file_router (FileRouter): Classifies the file and picks its pipeline.

    Returns:
        tuple[RoutingResult, float | None]: As `_inspect_file` returns it.
    """
    if mime_type != "application/pdf":
        return await asyncio.to_thread(
            _inspect_file, path, filename, mime_type, file_router
        )
    # #CRITICAL: Timing: the probe threads are few, so a PDF can wait here for long.
    # The probe's time limit must start in the thread, after the wait.
    # #VERIFY: test_waiting_for_a_probe_thread_is_not_timed.
    # #ASSUME: Data Integrity: unlike to_thread, run_in_executor does not take the
    # context along, and the probe's log entries would lose the correlation ID.
    # #VERIFY: test_pdf_is_probed_on_a_probe_thread_with_the_correlation_id.
    context = contextvars.copy_context()

    def probe() -> tuple[RoutingResult, float | None]:
        return context.run(_inspect_file, path, filename, mime_type, file_router)

    return await asyncio.get_running_loop().run_in_executor(pdf_probe_executor(), probe)


def _check_service_limit(
    size: int, pipeline: Pipeline, mime_type: str, filename: str
) -> None:
    """Refuse a file that the service which processes it would refuse.

    Accepting it would only produce a job that always fails. Without background
    processing no service is called, so there is nothing to check.

    Args:
        size (int): Size of the file in bytes.
        pipeline (Pipeline): Pipeline the file is routed to.
        mime_type (str): MIME type of the file.
        filename (str): Name the file is sent to the service with.

    Raises:
        _FileRejectedError: If the file is over the service's limit.
    """
    if not settings.enqueue_enabled:
        return
    limit = size_limit(pipeline, mime_type, filename)
    if limit is None or size <= limit.max_file_bytes:
        return
    # Rounded up, so that the size shown is never under the limit
    shown = math.ceil(size * 10 / _MIB) / 10
    rule = (
        f"{limit.label} must be smaller than {limit.max_file_size_mb} MB to be "
        "processed."
        if limit.form_bytes
        else f"{limit.label} over {limit.max_file_size_mb} MB cannot be processed."
    )
    msg = f"This file is {shown} MB. {rule}"
    raise _FileRejectedError(msg, too_large=True)


def _check_recording(path: Path, pipeline: Pipeline) -> float | None:
    """Read the length of a recording, and refuse one that is too long.

    A recording is refused if it is longer than the service which transcribes it
    takes. One whose length cannot be told is accepted: the service measures it
    again.

    Args:
        path (Path): Where the upload is stored.
        pipeline (Pipeline): Pipeline the file is routed to.

    Returns:
        float | None: Seconds, or None for a file that is no recording, or whose
            length is not known. A reading that is only a floor under the length
            may refuse the file, but is not returned as its length.

    Raises:
        _FileRejectedError: If the recording is over the service's limit.
    """
    if not settings.enqueue_enabled or pipeline is not Pipeline.TRANSCRIPTION:
        return None
    length = read_length(path)
    if length is None:
        return None
    # #ASSUME: External Resources: the configured limit is the one Prepare-Audio
    # runs with, and it measures with FFprobe (services/audio_converter.py).
    # #VERIFY: read_length() stays at or under FFprobe's figure; compared in
    # test_media_duration.py wherever FFprobe is installed.
    hours = duration_limit(pipeline)
    seconds = length.seconds
    if hours is not None and seconds > hours * 3600 + _DURATION_MARGIN_SECONDS:
        # Whole minutes as a player shows them, and the seconds too where whole
        # minutes would read as within the limit
        limit = round(hours * 3600)
        shown = int(seconds // 60) * 60
        if shown <= limit:
            shown = int(seconds)
        msg = (
            f"This recording lasts {_in_words(shown)}. Audio and video files longer "
            f"than {_in_words(limit)} cannot be processed."
        )
        raise _FileRejectedError(msg)
    return seconds if length.whole else None


def _in_words(seconds: int) -> str:
    """Say a length of time.

    Args:
        seconds (int): Whole seconds, more than none.

    Returns:
        str: For example "1 hour 30 minutes" or "4 hours 6 seconds".
    """
    minutes, seconds = divmod(seconds, 60)
    amounts = (*divmod(minutes, 60), seconds)
    parts = zip(amounts, ("hour", "minute", "second"), strict=True)
    return " ".join(f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in parts if n)


async def _receive_file(file: UploadFile, batch_dir: Path) -> _ReceivedUpload:
    """Write one upload to a temporary file and let go of the server's copy.

    Args:
        file (UploadFile): The uploaded file. Closed on return.
        batch_dir (Path): Existing directory of the batch.

    Returns:
        _ReceivedUpload: The temporary file, or why there is none.
    """
    filename = file.filename or "unknown"
    job_id = uuid4()
    temp_path = batch_dir / f"{job_id}.part"
    refusal = None
    try:
        await _copy_to_disk(file, temp_path)
    except _FileRejectedError as exc:
        temp_path.unlink()
        # Without its traceback, which would keep the last chunk read alive.
        refusal = exc.with_traceback(None)
    # #ASSUME: External Resources: nothing reads an upload a second time. The server
    # would otherwise hold it, in memory up to 1 MiB, until the response is sent.
    # FastAPI closing it again then does nothing. After a failure or a cancelled
    # request this line is not reached, and FastAPI closes the file as before.
    # #VERIFY: test_uploads_are_released_before_any_is_inspected.
    await file.close()
    return _ReceivedUpload(job_id, filename, temp_path, refusal)


async def _store_file(
    upload: _ReceivedUpload,
    file_router: FileRouter,
) -> StoredUpload:
    """Validate, route and name one received file.

    Args:
        upload (_ReceivedUpload): A file that `_receive_file` wrote out.
        file_router (FileRouter): Classifies the file and picks its pipeline.

    Returns:
        StoredUpload: The accepted file.

    Raises:
        _FileRejectedError: If the file cannot be accepted. Nothing is left on
            disk in that case.
    """
    temp_path = upload.temp_path
    try:
        mime_type = await asyncio.to_thread(
            _detect_allowed_type, temp_path, upload.filename
        )
        routing, duration = await _inspect_off_loop(
            temp_path, upload.filename, mime_type, file_router
        )
    except _FileRejectedError:
        temp_path.unlink()
        raise

    # The stored name is built from the job ID and the detected type. The user's
    # filename is metadata only, so it cannot be too long, collide or escape.
    path = temp_path.with_name(f"{upload.job_id}{MIME_EXTENSIONS.get(mime_type, '')}")
    temp_path.rename(path)
    return StoredUpload(
        job_id=upload.job_id,
        filename=upload.filename,
        path=path,
        mime_type=mime_type,
        size_bytes=path.stat().st_size,
        routing=routing,
        duration_seconds=duration,
    )


async def _store_files(
    files: list[UploadFile],
    batch_dir: Path,
    file_router: FileRouter,
) -> tuple[list[StoredUpload], list[RejectedFile], bool]:
    """Store every acceptable file of an upload.

    Args:
        files (list[UploadFile]): Files from the request.
        batch_dir (Path): Directory for the batch. Created here.
        file_router (FileRouter): Classifies files and picks their pipeline.

    Returns:
        tuple[list[StoredUpload], list[RejectedFile], bool]: Accepted files, refused
        files, and whether size was the only reason for refusing any.
    """
    batch_dir.mkdir(parents=True)
    # Every file is written out and released before the first one is looked at,
    # because a PDF can wait long for its turn.
    received = [await _receive_file(file, batch_dir) for file in files]

    stored: list[StoredUpload] = []
    rejected: list[RejectedFile] = []
    only_too_large = True
    for upload in received:
        refusal = upload.refusal
        if refusal is None:
            try:
                stored.append(await _store_file(upload, file_router))
            except _FileRejectedError as exc:
                refusal = exc
        if refusal is not None:
            rejected.append(RejectedFile(filename=upload.filename, reason=str(refusal)))
            only_too_large = only_too_large and refusal.too_large
    return stored, rejected, only_too_large


@contextmanager
def _discard_on_failure(batch_dir: Path) -> Generator[None, None, None]:
    """Remove a batch directory unless the block finishes normally.

    # #CRITICAL: Data Integrity: nothing refers to these files until the batch is
    # enqueued, so files left behind by a failed request stay on disk for good.
    # #VERIFY: ``finally`` also runs for CancelledError, which is how a client
    # disconnect or a shutdown ends the request. The cleanup is synchronous on
    # purpose: an await in a cancelled task can be cancelled again.

    Args:
        batch_dir (Path): Directory of the batch. It may not exist yet.

    Yields:
        None: Control returns to the block that fills the directory.
    """
    finished = False
    try:
        yield
        finished = True
    finally:
        if not finished:
            _remove_batch_dir(batch_dir)


def _remove_batch_dir(batch_dir: Path) -> None:
    """Delete a batch directory and everything in it.

    A failure is logged instead of raised, so it cannot hide the error that led
    to the cleanup.

    Args:
        batch_dir (Path): Directory of the batch.
    """
    try:
        shutil.rmtree(batch_dir)
    except FileNotFoundError:
        pass  # The failure came before the directory was created.
    except OSError as exc:
        logger.warning(
            "Failed to remove upload dir; files may be leaked",
            path=str(batch_dir),
            error=str(exc),
        )


def _check_upload_limits(files: list[UploadFile]) -> None:
    """Refuse an upload with too many files or too many bytes in total.

    Args:
        files (list[UploadFile]): Files from the request.

    Raises:
        HTTPException: 413 if a limit is exceeded.
    """
    # UploadLimitRoute has refused what is far over the limit before it was read.
    # This counts the files themselves.
    problem: str | None = None
    if len(files) > settings.max_files_per_upload:
        problem = (
            f"Upload has {len(files)} files; "
            f"the maximum is {settings.max_files_per_upload}"
        )
    elif sum(file.size or 0 for file in files) > settings.max_upload_total_bytes:
        problem = total_size_problem(settings.max_upload_total_mb)
    if problem:
        refusal = upload_too_large(problem)
        # Named here so that the docstring check sees what is raised.
        raise HTTPException(refusal.status_code, detail=refusal.detail)


async def _persist_and_enqueue(
    batch: Batch,
    jobs: list[Job],
    batch_dir: Path,
) -> None:
    """Persist a batch/jobs to Redis and enqueue them for processing.

    Runs the synchronous enqueue off the event loop. On failure, rolls back the
    persisted Redis state and the on-disk upload directory, then raises so the
    client receives an error instead of a false success.

    Args:
        batch (Batch): The batch to persist and enqueue.
        jobs (list[Job]): The jobs belonging to the batch.
        batch_dir (Path): The on-disk directory holding the uploaded files.

    Raises:
        HTTPException: 503 if persistence/enqueue fails.
    """
    try:
        await asyncio.to_thread(enqueue_batch_jobs, batch, jobs)
    except Exception as exc:
        # enqueue_batch_jobs rolls back its own Redis/RQ state atomically on
        # failure; here we only clean up the on-disk uploads and surface the
        # error so we never report success for work that will not be processed.
        logger.exception(
            "Failed to persist/enqueue batch",
            batch_id=str(batch.batch_id),
        )
        _remove_batch_dir(batch_dir)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Your upload could not be queued for processing, so the files were "
                "not kept. Upload them again in a few minutes."
            ),
        ) from exc


@router.post(
    "",
    response_model=IngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload files for processing",
    description=(
        "Upload one or more files for RAG pipeline processing. Each file is "
        "validated for size, MIME type and, for a recording, length, then "
        "assigned to a pipeline. Files "
        "that cannot be accepted are listed in `rejected`; the others are "
        "queued, or, if background processing is turned off, only stored: "
        "`status` is then `stored` and `tracked` is false. Requires Cloudflare "
        "Access authentication."
    ),
    responses={
        400: {"description": "No file could be accepted"},
        409: {
            "description": (
                "The first request with this Idempotency-Key is still running"
            )
        },
        413: {
            "description": (
                "Too many files, too many bytes in total, or every file is over "
                "the size limit"
            )
        },
        422: {
            "description": (
                "Validation error, or the Idempotency-Key was used for another upload"
            )
        },
        503: {"description": "The upload could not be queued. Safe to retry"},
    },
)
async def ingest_files(
    files: Annotated[
        list[UploadFile],
        File(description="Files to upload for processing"),
    ],
    priority: Annotated[
        Priority,
        Form(description="Processing priority"),
    ] = Priority.NORMAL,
    idempotency_key: IdempotencyKey = None,
    user: CloudflareUser = Depends(get_current_user),
    file_router: FileRouter = Depends(get_file_router),
) -> IngestResponse:
    """Upload files for RAG pipeline processing.

    Accepts multiple files via multipart/form-data. Each file is validated
    for size and type, saved to the upload directory under its job ID, and
    routed to the appropriate processing pipeline. A new batch is created
    grouping the accepted files together.

    Authentication: Requires a valid Cloudflare Access JWT.

    Args:
        files (Annotated[list[UploadFile], File(description='Files to upload for processing')]): List of files to upload (multipart/form-data).
        priority (Annotated[Priority, Form(description='Processing priority')]): Processing priority (high, normal, low).
        idempotency_key (IdempotencyKey): Makes a repeated upload return the original response.
        user (CloudflareUser): Authenticated user from Cloudflare Access.
        file_router (FileRouter): Injected file classification and pipeline routing service.

    Returns:
        IngestResponse: IngestResponse containing the new batch ID, batch status, total
        accepted files, per-job metadata, refused files, and a human-readable message.

    Raises:
        HTTPException: 400 if no files or all files fail validation;
            409 or 422 if the idempotency key is in use;
            413 if the upload exceeds the file count or total size limit, or if
            every file exceeds the size limit; 422 if request validation fails.
    """
    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No files provided",
        )

    _check_upload_limits(files)

    # Without background processing there may be no Redis to remember keys in.
    if idempotency_key is None or not settings.enqueue_enabled:
        return await _create_batch(files, priority, user, file_router)

    async def create_batch() -> str:
        response = await _create_batch(files, priority, user, file_router)
        return response.model_dump_json()

    request = [priority, *(f"{file.size}:{file.filename}" for file in files)]
    user_key = user.user_id or user.email
    return IngestResponse.model_validate_json(
        await run_once(user_key, idempotency_key, request, create_batch)
    )


async def _create_batch(
    files: list[UploadFile],
    priority: Priority,
    user: CloudflareUser,
    file_router: FileRouter,
) -> IngestResponse:
    """Store the files of an upload and queue them for processing.

    Args:
        files (list[UploadFile]): Files from the request.
        priority (Priority): Processing priority.
        user (CloudflareUser): Owner of the batch.
        file_router (FileRouter): Classifies files and picks their pipeline.

    Returns:
        IngestResponse: The created batch.

    Raises:
        HTTPException: 413 if every file exceeds the size limit; 400 if no file is
            acceptable for other reasons.
    """
    # Create batch
    batch = Batch(
        created_by_email=user.email,
        created_by_user_id=user.user_id,
        total_files=len(files),
    )

    batch_dir = Path(settings.upload_dir) / str(batch.batch_id)
    with _discard_on_failure(batch_dir):
        uploads, rejected, only_too_large = await _store_files(
            files, batch_dir, file_router
        )
        if not uploads:
            raise HTTPException(
                status_code=(
                    status.HTTP_413_CONTENT_TOO_LARGE
                    if only_too_large
                    else status.HTTP_400_BAD_REQUEST
                ),
                detail={
                    "message": "No valid files uploaded",
                    "errors": [f"{file.filename}: {file.reason}" for file in rejected],
                },
            )
        jobs = [
            Job(
                job_id=upload.job_id,
                batch_id=batch.batch_id,
                filename=upload.filename,
                file_path=str(upload.path),
                file_type=upload.mime_type,
                file_size_bytes=upload.size_bytes,
                duration_seconds=upload.duration_seconds,
                priority=priority,
                classification=upload.routing.classification,
                routed_to=upload.routing.pipeline,
            )
            for upload in uploads
        ]

    for job in jobs:
        logger.info(
            "File uploaded",
            job_id=str(job.job_id),
            batch_id=str(batch.batch_id),
            filename=job.filename,
            file_type=job.file_type,
            file_size=job.file_size_bytes,
            duration_seconds=job.duration_seconds,
            classification=job.classification.value,
            pipeline=job.routed_to.value,
            user_email=user.email,
        )

    # Update batch with actual valid file count
    batch.total_files = len(jobs)

    # Persist the batch/jobs to Redis and enqueue them for background
    # processing. Gated behind a setting so deployments without a Redis/RQ
    # worker still accept uploads without attempting to queue them. The Redis
    # client is synchronous, so run the enqueue off the event loop.
    if settings.enqueue_enabled:
        # A repeat that took over this request's key will queue the files itself.
        with _discard_on_failure(batch_dir):
            await confirm_claim()
        await _persist_and_enqueue(batch, jobs, batch_dir)

    logger.info(
        "Batch created",
        batch_id=str(batch.batch_id),
        total_files=batch.total_files,
        user_email=user.email,
        validation_errors=len(rejected),
    )

    # #ASSUME: Data Integrity: without a queue nothing was saved and nothing will
    # ever process these files, so "queued" would have a client wait for good.
    # #VERIFY: test_ingest.py checks the status with processing off and on.
    upload_status = (
        UploadStatus.QUEUED if settings.enqueue_enabled else UploadStatus.STORED
    )

    # Build response
    job_responses = [
        JobResponse(
            job_id=job.job_id,
            filename=job.filename,
            file_type=job.file_type,
            file_size_bytes=job.file_size_bytes,
            status=upload_status,
            classification=job.classification,
            pipeline=job.routed_to,
        )
        for job in jobs
    ]

    message = f"Successfully uploaded {len(jobs)} file(s)"
    if rejected:
        message += f" ({len(rejected)} file(s) rejected)"
    if not settings.enqueue_enabled:
        message += (
            ". Background processing is turned off, so the files are stored but"
            " will not be processed"
        )

    return IngestResponse(
        batch_id=batch.batch_id,
        status=upload_status,
        total_files=batch.total_files,
        jobs=job_responses,
        tracked=settings.enqueue_enabled,
        rejected=rejected,
        message=message,
    )


@router.get(
    "/limits",
    status_code=status.HTTP_200_OK,
    summary="Get the upload limits",
    description=(
        "The largest file and upload that are accepted, including the smaller "
        "limits of the services that process some file types."
    ),
)
async def upload_limits() -> UploadLimits:
    """Report what an upload may contain, so a client can check before sending.

    Returns:
        UploadLimits: The limits in force.
    """
    limits = UploadLimits(
        max_file_size_mb=settings.max_file_size_mb,
        max_files_per_upload=settings.max_files_per_upload,
        max_upload_total_mb=settings.max_upload_total_mb,
    )
    if not settings.enqueue_enabled:
        return limits
    for limit, mime_types in size_limits(settings.allowed_mime_types):
        if limit.max_file_size_mb >= settings.max_file_size_mb:
            continue
        extensions = {MIME_EXTENSIONS[t] for t in mime_types if t in MIME_EXTENSIONS}
        for extension in list(extensions):
            extensions.update(_OTHER_EXTENSIONS.get(extension, ()))
        limits.type_limits.append(
            TypeLimit(
                label=limit.label,
                extensions=sorted(extensions),
                max_file_size_mb=limit.max_file_size_mb,
            )
        )
    return limits


@router.get(
    "/health",
    status_code=status.HTTP_200_OK,
    summary="Check ingest endpoint health",
    description=(
        "Verify the ingest endpoint can accept uploads by checking that the "
        "upload directory is writable. Requires Cloudflare Access "
        "authentication. Returns 503 if the upload directory is unavailable."
    ),
    responses={
        503: {"description": "Upload directory not writable"},
    },
)
async def ingest_health() -> dict[str, str]:
    """Check ingest endpoint health.

    Verifies the upload directory exists and is writable by creating
    and removing a probe file. Used to confirm the ingest service is
    able to accept new uploads.

    Authentication: Requires a valid Cloudflare Access JWT.

    Returns:
        dict[str, str]: Dictionary with `status` ("healthy") and `upload_dir` path.

    Raises:
        HTTPException: 503 if the upload directory is not writable.
    """
    # Check upload directory is writable
    upload_dir = Path(settings.upload_dir)

    try:
        # ASYNC240 ignored: this health-check endpoint is invoked infrequently
        # (by orchestrator probes); the synchronous Path operations are bounded
        # and acceptable. Migrate to anyio.Path if upload_dir.mkdir is moved
        # into a hot async path. (ASYNC240 is a preview-only ruff rule; once
        # enabled in [tool.ruff] preview mode, re-add the noqa suffix here.)
        upload_dir.mkdir(parents=True, exist_ok=True)
        test_file = upload_dir / ".health_check"
        test_file.touch()
        test_file.unlink()
        return {"status": "healthy", "upload_dir": str(upload_dir)}
    except (OSError, PermissionError) as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Upload directory not writable: {e}",
        ) from e
