"""Error raised when a file could not be processed."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rag_processor.models.job_errors import JobErrorCode


class PipelineError(Exception):
    """A pipeline failed for a known reason.

    Args:
        code (JobErrorCode): Reason. Decides what the user is told.
        detail (str): Technical detail for the logs. Never shown to the user.
        status (int | None): HTTP status, if the service answered with an error.
    """

    def __init__(
        self, code: JobErrorCode, detail: str, *, status: int | None = None
    ) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status
