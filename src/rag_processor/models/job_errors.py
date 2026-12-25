"""User-facing catalog of job failure reasons.

A failed job stores a short machine-readable code plus a message that is safe to
show to the person who uploaded the file. Raw exception text is never stored:
it can contain internal hostnames and paths, and it belongs in the logs.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class JobErrorCode(StrEnum):
    """Why a job failed.

    Attributes:
        INTERNAL_ERROR: Unexpected error inside this service.
        TIMEOUT: The job ran longer than its time limit.
        WORKER_LOST: The worker stopped before it could record a result.
    """

    INTERNAL_ERROR = "internal_error"
    TIMEOUT = "timeout"
    WORKER_LOST = "worker_lost"


@dataclass(frozen=True)
class JobErrorInfo:
    """What to tell the user about a failure.

    Attributes:
        message (str): What went wrong, in plain language.
        suggested_action (str): What the user can do about it.
    """

    message: str
    suggested_action: str


_CATALOG: dict[JobErrorCode, JobErrorInfo] = {
    JobErrorCode.INTERNAL_ERROR: JobErrorInfo(
        message="Something went wrong while processing this file.",
        suggested_action=(
            "Try again. If it keeps failing, contact support and give them the job ID."
        ),
    ),
    JobErrorCode.TIMEOUT: JobErrorInfo(
        message="Processing took too long and was stopped.",
        suggested_action="Try again, or split the file into smaller parts.",
    ),
    JobErrorCode.WORKER_LOST: JobErrorInfo(
        message="Processing was interrupted before it finished.",
        suggested_action="Try again. Your file is still stored.",
    ),
}


def describe_job_error(code: JobErrorCode) -> JobErrorInfo:
    """Look up the user-facing text for a failure code.

    Args:
        code (JobErrorCode): The failure code.

    Returns:
        JobErrorInfo: Message and suggested action.
    """
    return _CATALOG[code]


def suggested_action_for(code: str | None) -> str | None:
    """Return the suggested action for a stored code.

    Args:
        code (str | None): Code read back from storage. May be missing, or
            unknown if it was written by a different version of the service.

    Returns:
        str | None: The suggested action, or None if there is none.
    """
    if not code:
        return None
    try:
        return _CATALOG[JobErrorCode(code)].suggested_action
    except ValueError:
        return None
