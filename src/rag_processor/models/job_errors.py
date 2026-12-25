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
        NOT_STARTED: The job left the queue without any worker starting it.
        PIPELINE_NOT_CONFIGURED: No usable connection settings for the service: no
            URL, a wrong URL, or a refused API key.
        UNSUPPORTED_FILE_TYPE: No service can process this type of file.
        FILE_MISSING: The stored upload is gone.
        FILE_REJECTED: The service refused the file itself.
        FILE_TOO_LARGE: The file is over the service's size limit.
        PROCESSING_FAILED: The service accepted the file but could not process it.
        SERVICE_UNAVAILABLE: The service did not answer, or kept failing.
        SERVICE_ERROR: The service was given the file and failed with an internal
            error. The file may be the cause, or the service may be.
    """

    INTERNAL_ERROR = "internal_error"
    TIMEOUT = "timeout"
    WORKER_LOST = "worker_lost"
    NOT_STARTED = "not_started"
    PIPELINE_NOT_CONFIGURED = "pipeline_not_configured"
    UNSUPPORTED_FILE_TYPE = "unsupported_file_type"
    FILE_MISSING = "file_missing"
    FILE_REJECTED = "file_rejected"
    FILE_TOO_LARGE = "file_too_large"
    PROCESSING_FAILED = "processing_failed"
    SERVICE_UNAVAILABLE = "service_unavailable"
    SERVICE_ERROR = "service_error"


@dataclass(frozen=True)
class JobErrorInfo:
    """What to tell the user about a failure.

    Attributes:
        message (str): What went wrong, in plain language.
        suggested_action (str): What the user can do about it.
        retryable (bool): Whether running the job again could succeed. False if
            the file itself is the problem.
    """

    message: str
    suggested_action: str
    retryable: bool = True


_CATALOG: dict[JobErrorCode, JobErrorInfo] = {
    JobErrorCode.INTERNAL_ERROR: JobErrorInfo(
        message="Something went wrong while processing this file.",
        suggested_action=(
            "Try again. If it keeps failing, contact support and give them the Batch"
            " ID and the file name."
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
    JobErrorCode.NOT_STARTED: JobErrorInfo(
        message="Processing never started: the file dropped out of the queue.",
        suggested_action="Try again. Your file is still stored.",
    ),
    JobErrorCode.PIPELINE_NOT_CONFIGURED: JobErrorInfo(
        message="The service that processes this kind of file is not set up.",
        suggested_action=(
            "Contact support. Your file is stored and can be processed once the"
            " service is set up."
        ),
    ),
    JobErrorCode.UNSUPPORTED_FILE_TYPE: JobErrorInfo(
        message="This type of file cannot be processed yet.",
        suggested_action="Convert the file to PDF and upload it again.",
        retryable=False,
    ),
    JobErrorCode.FILE_MISSING: JobErrorInfo(
        message="The uploaded file is no longer stored.",
        suggested_action="Upload the file again.",
        retryable=False,
    ),
    JobErrorCode.FILE_REJECTED: JobErrorInfo(
        message="The file could not be read. It may be damaged, too large or empty.",
        suggested_action=(
            "Check that the file opens on your computer, then upload it again."
        ),
        retryable=False,
    ),
    JobErrorCode.FILE_TOO_LARGE: JobErrorInfo(
        message="The file is larger than the processing service accepts.",
        suggested_action=(
            "Split the file into smaller parts and upload them again, or ask your"
            " administrator to raise the service's size limit."
        ),
        retryable=False,
    ),
    JobErrorCode.PROCESSING_FAILED: JobErrorInfo(
        message="The file was read, but processing it failed.",
        suggested_action=(
            "Try again. If it keeps failing, the file may contain something that"
            " cannot be processed."
        ),
    ),
    JobErrorCode.SERVICE_UNAVAILABLE: JobErrorInfo(
        message="The processing service is not available right now.",
        suggested_action="Try again in a few minutes.",
    ),
    JobErrorCode.SERVICE_ERROR: JobErrorInfo(
        message=(
            "The processing service failed on this file. The file may be damaged, or"
            " the service may have a problem."
        ),
        suggested_action=(
            "Check that the file plays on your computer. If it does not, export it"
            " again and upload the new file. If it does, try again in a few minutes,"
            " and contact support if it keeps failing."
        ),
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


def _catalog_entry(code: str | None) -> JobErrorInfo | None:
    """Look up a code read back from storage.

    Args:
        code (str | None): The code. May be missing, or unknown if it was written
            by a different version of the service.

    Returns:
        JobErrorInfo | None: The entry, or None if there is none.
    """
    if not code:
        return None
    try:
        return _CATALOG[JobErrorCode(code)]
    except ValueError:
        return None


def suggested_action_for(code: str | None) -> str | None:
    """Return the suggested action for a stored code.

    Args:
        code (str | None): Code read back from storage.

    Returns:
        str | None: The suggested action, or None if there is none.
    """
    info = _catalog_entry(code)
    return info.suggested_action if info else None


def is_retryable(code: str | None) -> bool:
    """Tell whether running a failed job again could succeed.

    Args:
        code (str | None): Code read back from storage.

    Returns:
        bool: False only for a known failure that would happen again.
    """
    info = _catalog_entry(code)
    return info.retryable if info else True
