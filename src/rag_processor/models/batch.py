"""Batch model for file upload batches.

A batch represents a group of files uploaded together by a user.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from rag_processor.utils.time_utils import parse_iso_datetime as _parse_iso_datetime

UTC = timezone.utc  # noqa: UP017


class BatchStatus(StrEnum):
    """Status of a batch of uploaded files.

    Attributes:
        QUEUED: Batch is queued for processing.
        PROCESSING: At least one job is being processed.
        COMPLETED: All jobs completed successfully.
        PARTIAL: Some jobs completed, some failed.
        FAILED: All jobs failed.
    """

    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


# States in which every job in the batch has finished.
TERMINAL_BATCH_STATUSES = frozenset(
    {BatchStatus.COMPLETED, BatchStatus.PARTIAL, BatchStatus.FAILED}
)


class Batch(BaseModel):
    """A batch of files uploaded together.

    Attributes:
        batch_id (UUID): Unique identifier for the batch.
        created_by_email (str): Email of the user who created the batch.
        created_by_user_id (str | None): User ID of the creator.
        status (BatchStatus): Current status of the batch.
        total_files (int): Total number of files in the batch.
        completed_files (int): Number of successfully completed files.
        failed_files (int): Number of failed files.
        warning_files (int): Completed files whose result is missing something.
        created_at (datetime): When the batch was created.
        updated_at (datetime): When the batch was last updated.
    """

    batch_id: UUID = Field(default_factory=uuid4, description="Unique batch identifier")
    created_by_email: str = Field(..., description="Email of the batch creator")
    created_by_user_id: str | None = Field(None, description="User ID of the creator")
    status: BatchStatus = Field(
        default=BatchStatus.QUEUED, description="Batch processing status"
    )
    total_files: int = Field(default=0, ge=0, description="Total files in batch")
    completed_files: int = Field(default=0, ge=0, description="Completed files count")
    failed_files: int = Field(default=0, ge=0, description="Failed files count")
    warning_files: int = Field(
        default=0, ge=0, description="Files with an incomplete result"
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(tz=UTC),
        description="Batch creation timestamp",
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(tz=UTC),
        description="Last update timestamp",
    )

    def update_status(self) -> None:
        """Update batch status based on job counts.

        Recomputes `status` from `completed_files` and `failed_files`
        relative to `total_files`, and refreshes `updated_at`. The
        status transitions to PROCESSING while jobs remain, COMPLETED
        when all succeed, FAILED when all fail, and PARTIAL when the
        outcome is mixed.

        Returns:
            None: Mutates `self.status` and `self.updated_at` in place.
        """
        self.updated_at = datetime.now(tz=UTC)

        if self.total_files == 0:
            return  # No files yet; keep current status (typically PENDING)

        finished = min(self.completed_files + self.failed_files, self.total_files)
        if finished < self.total_files:
            self.status = BatchStatus.PROCESSING
        elif self.failed_files == 0:
            self.status = BatchStatus.COMPLETED
        elif self.completed_files == 0:
            self.status = BatchStatus.FAILED
        else:
            self.status = BatchStatus.PARTIAL

    def to_redis_dict(self) -> dict[str, str]:
        """Convert batch to Redis hash format.

        Returns:
            dict[str, str]: Dictionary suitable for Redis HSET.
        """
        return {
            "batch_id": str(self.batch_id),
            "created_by_email": self.created_by_email,
            "created_by_user_id": self.created_by_user_id or "",
            "status": self.status.value,
            "total_files": str(self.total_files),
            "completed_files": str(self.completed_files),
            "failed_files": str(self.failed_files),
            "warning_files": str(self.warning_files),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_redis_dict(cls, data: dict[str, str]) -> Batch:
        """Create Batch from Redis hash data.

        Args:
            data (dict[str, str]): Dictionary from Redis HGETALL.

        Returns:
            Batch: Batch instance.
        """
        return cls(
            batch_id=UUID(data["batch_id"]),
            created_by_email=data["created_by_email"],
            created_by_user_id=data["created_by_user_id"] or None,
            status=BatchStatus(data["status"]),
            total_files=int(data["total_files"]),
            completed_files=int(data["completed_files"]),
            failed_files=int(data["failed_files"]),
            # Absent on batches written before this field existed.
            warning_files=int(data.get("warning_files") or 0),
            created_at=_parse_iso_datetime(data["created_at"]),
            updated_at=_parse_iso_datetime(data["updated_at"]),
        )
