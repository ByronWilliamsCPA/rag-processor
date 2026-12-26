"""Job model for individual file processing jobs.

A job represents a single file being processed through a pipeline.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, TypeAdapter

from rag_processor.models.job_warnings import (
    JobWarning,
    dump_warnings,
    load_warnings,
)
from rag_processor.utils.time_utils import parse_iso_datetime as _parse_iso_datetime

UTC = timezone.utc  # noqa: UP017


class JobStatus(StrEnum):
    """Status of an individual job.

    Attributes:
        QUEUED: Job is queued for processing.
        PROCESSING: Job is currently being processed.
        COMPLETED: Job completed successfully.
        FAILED: Job failed after all retries.
    """

    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


# States a job never leaves on its own.
TERMINAL_JOB_STATUSES = frozenset({JobStatus.COMPLETED, JobStatus.FAILED})


class Priority(StrEnum):
    """Job priority levels.

    Attributes:
        HIGH: High priority, processed first.
        NORMAL: Normal priority.
        LOW: Low priority, processed last.
    """

    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class FileClassification(StrEnum):
    """Classification of file types for routing.

    Attributes:
        SCANNED_PDF: PDF with image-based content (needs OCR).
        BORN_DIGITAL_PDF: PDF with extractable text.
        IMAGE: Image file (PNG, JPEG, etc.).
        AUDIO: Audio file (MP3, WAV, etc.).
        VIDEO: Video file (MP4, etc.).
        DOCUMENT: Office document (DOCX, XLSX, etc.).
        UNKNOWN: Unclassified file type.
    """

    SCANNED_PDF = "scanned_pdf"
    BORN_DIGITAL_PDF = "born_digital_pdf"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    DOCUMENT = "document"
    UNKNOWN = "unknown"


class Pipeline(StrEnum):
    """Target processing pipelines.

    Attributes:
        OCR: Optical character recognition for scanned documents.
        TRANSCRIPTION: Audio/video transcription.
        DOC_PROCESSING: Document text extraction.
        FUSION: Multi-modal fusion pipeline.
        NONE: No pipeline (unsupported file).
    """

    OCR = "ocr"
    TRANSCRIPTION = "transcription"
    DOC_PROCESSING = "doc_processing"
    FUSION = "fusion"
    NONE = "none"


class JobAttempt(BaseModel):
    """An earlier, failed run of a job that was then retried.

    Attributes:
        attempt (int): Number of the run, starting at 1.
        trace_id (UUID): Identifies the run in the logs of every service.
        error_code (str | None): Machine-readable failure reason.
        error_message (str | None): What the user was told.
        started_at (datetime | None): When processing started.
        completed_at (datetime | None): When the run failed.
    """

    attempt: int = Field(..., ge=1)
    trace_id: UUID
    error_code: str | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


# Older attempts are dropped, so that a job retried over and over stays small.
MAX_STORED_ATTEMPTS = 20
_ATTEMPTS = TypeAdapter(list[JobAttempt])


def add_attempt(stored: str | None, attempt: JobAttempt) -> str:
    """Add a run to a job's stored history.

    Args:
        stored (str | None): The history as stored, or nothing.
        attempt (JobAttempt): The run to add.

    Returns:
        str: The new history, as JSON.
    """
    attempts = _ATTEMPTS.validate_json(stored) if stored else []
    attempts.append(attempt)
    return _ATTEMPTS.dump_json(attempts[-MAX_STORED_ATTEMPTS:]).decode()


class Job(BaseModel):
    """A single file processing job.

    Attributes:
        job_id (UUID): Unique identifier for the job.
        batch_id (UUID): ID of the parent batch.
        trace_id (UUID): Identifies one processing run across all services. Names
            the folder that holds the run's results.
        filename (str): Original filename.
        file_path (str): Path to stored file.
        file_type (str): MIME type of the file.
        file_size_bytes (int): Size of the file in bytes.
        duration_seconds (float | None): Length of a recording, read from its
            headers at upload. None for other files, where it cannot be told, and
            on jobs written before this field existed. The time estimate goes by
            it.
        classification (FileClassification): File classification for routing.
        routed_to (Pipeline): Target pipeline for processing.
        status (JobStatus): Current job status.
        priority (Priority): Job priority level.
        error_code (str | None): Machine-readable failure reason (see `job_errors`).
        error_message (str | None): Error message if failed.
        result_path (str | None): Folder with the results, relative to
            `settings.result_dir`. Set once the job is completed.
        warnings (list[JobWarning]): What a completed job's result is missing.
        retry_count (int): Number of retry attempts.
        max_retries (int): Maximum retry attempts allowed.
        previous_attempts (list[JobAttempt]): Runs before this one, oldest first.
        created_at (datetime): When the job was created.
        updated_at (datetime): When the job was last updated.
        started_at (datetime | None): When processing started.
        completed_at (datetime | None): When processing completed.
    """

    job_id: UUID = Field(default_factory=uuid4, description="Unique job identifier")
    batch_id: UUID = Field(..., description="Parent batch identifier")
    trace_id: UUID = Field(
        default_factory=uuid4, description="Processing run identifier"
    )
    filename: str = Field(..., min_length=1, description="Original filename")
    file_path: str = Field(..., description="Path to stored file")
    file_type: str = Field(..., description="MIME type of the file")
    file_size_bytes: int = Field(..., ge=0, description="File size in bytes")
    duration_seconds: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="Length of a recording, if known",
    )
    classification: FileClassification = Field(
        default=FileClassification.UNKNOWN, description="File classification"
    )
    routed_to: Pipeline = Field(default=Pipeline.NONE, description="Target pipeline")
    status: JobStatus = Field(default=JobStatus.QUEUED, description="Job status")
    priority: Priority = Field(default=Priority.NORMAL, description="Job priority")
    error_code: str | None = Field(
        default=None, description="Machine-readable failure reason"
    )
    error_message: str | None = Field(
        default=None, description="Error message if failed"
    )
    result_path: str | None = Field(
        default=None, description="Result folder, relative to the result directory"
    )
    warnings: list[JobWarning] = Field(
        default_factory=list, description="What the result is missing"
    )
    retry_count: int = Field(default=0, ge=0, description="Current retry count")
    max_retries: int = Field(default=3, ge=0, description="Maximum retries")
    previous_attempts: list[JobAttempt] = Field(
        default_factory=list, description="Runs before this one, oldest first"
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(tz=UTC),
        description="Job creation timestamp",
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(tz=UTC),
        description="Last update timestamp",
    )
    started_at: datetime | None = Field(
        default=None, description="Processing start time"
    )
    completed_at: datetime | None = Field(
        default=None, description="Processing completion time"
    )

    @property
    def is_recording(self) -> bool:
        """Whether the file is transcribed, which can occupy a worker for hours."""
        return self.routed_to == Pipeline.TRANSCRIPTION

    def mark_processing(self) -> None:
        """Mark job as processing.

        Sets `status` to PROCESSING and stamps `started_at` and
        `updated_at` with the current UTC time.
        """
        self.status = JobStatus.PROCESSING
        self.started_at = datetime.now(tz=UTC)
        self.updated_at = self.started_at

    def mark_completed(self) -> None:
        """Mark job as completed.

        Sets `status` to COMPLETED and stamps `completed_at` and
        `updated_at` with the current UTC time.
        """
        self.status = JobStatus.COMPLETED
        self.completed_at = datetime.now(tz=UTC)
        self.updated_at = self.completed_at

    def mark_failed(self, error_message: str) -> None:
        """Mark job as failed.

        Args:
            error_message (str): The error message describing the failure.
        """
        self.status = JobStatus.FAILED
        self.error_message = error_message
        self.completed_at = datetime.now(tz=UTC)
        self.updated_at = self.completed_at

    def can_retry(self) -> bool:
        """Check if job can be retried.

        Returns:
            bool: True if retry count is below max_retries.
        """
        return self.retry_count < self.max_retries

    def to_redis_dict(self) -> dict[str, str]:
        """Convert job to Redis hash format.

        Returns:
            dict[str, str]: Dictionary suitable for Redis HSET.
        """
        return {
            "job_id": str(self.job_id),
            "batch_id": str(self.batch_id),
            "trace_id": str(self.trace_id),
            "filename": self.filename,
            "file_path": self.file_path,
            "file_type": self.file_type,
            "file_size_bytes": str(self.file_size_bytes),
            "duration_seconds": (
                "" if self.duration_seconds is None else str(self.duration_seconds)
            ),
            "classification": self.classification.value,
            "routed_to": self.routed_to.value,
            "status": self.status.value,
            "priority": self.priority.value,
            "error_code": self.error_code or "",
            "error_message": self.error_message or "",
            "result_path": self.result_path or "",
            "warnings": dump_warnings(self.warnings),
            "retry_count": str(self.retry_count),
            "max_retries": str(self.max_retries),
            "attempts": (
                _ATTEMPTS.dump_json(self.previous_attempts).decode()
                if self.previous_attempts
                else ""
            ),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else "",
            "completed_at": self.completed_at.isoformat() if self.completed_at else "",
        }

    @classmethod
    def from_redis_dict(cls, data: dict[str, str]) -> Job:
        """Create Job from Redis hash data.

        Args:
            data (dict[str, str]): Dictionary from Redis HGETALL.

        Returns:
            Job: Job instance.
        """
        return cls(
            job_id=UUID(data["job_id"]),
            batch_id=UUID(data["batch_id"]),
            # Absent on jobs written before this field existed.
            trace_id=UUID(data.get("trace_id") or data["job_id"]),
            filename=data["filename"],
            file_path=data["file_path"],
            file_type=data["file_type"],
            file_size_bytes=int(data["file_size_bytes"]),
            # Absent on jobs written before this field existed.
            duration_seconds=(
                float(data["duration_seconds"])
                if data.get("duration_seconds")
                else None
            ),
            classification=FileClassification(data["classification"]),
            routed_to=Pipeline(data["routed_to"]),
            status=JobStatus(data["status"]),
            priority=Priority(data["priority"]),
            # Absent on jobs written before this field existed.
            error_code=data.get("error_code") or None,
            error_message=data["error_message"] or None,
            result_path=data.get("result_path") or None,
            warnings=load_warnings(data.get("warnings")),
            retry_count=int(data["retry_count"]),
            max_retries=int(data["max_retries"]),
            previous_attempts=(
                _ATTEMPTS.validate_json(data["attempts"])
                if data.get("attempts")
                else []
            ),
            created_at=_parse_iso_datetime(data["created_at"]),
            updated_at=_parse_iso_datetime(data["updated_at"]),
            started_at=(
                _parse_iso_datetime(data["started_at"]) if data["started_at"] else None
            ),
            completed_at=(
                _parse_iso_datetime(data["completed_at"])
                if data["completed_at"]
                else None
            ),
        )
