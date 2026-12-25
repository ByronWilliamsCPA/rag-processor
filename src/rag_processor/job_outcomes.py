"""Counts of finished jobs, kept in Redis for `GET /metrics`.

Each job runs in a process of its own, and there are several workers and possibly
several gateways, so a counter in process memory would be lost or partial. Redis
keeps one count per outcome instead. The count is written in the same
transaction that announces the outcome, which happens once per job.

This module stays free of imports from the queue and the web layer, so that the
event publisher can use it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rag_processor.models.job_errors import JobErrorCode

if TYPE_CHECKING:
    from collections.abc import Mapping

    from redis.client import Pipeline

# A hash that is never expired: the counts must only ever grow.
JOB_OUTCOMES_KEY = "metrics:jobs_finished"

_COMPLETED = "completed"
_FAILED = "failed:"

# Every (outcome, error_code) there is. The error code of a success is empty.
OUTCOMES: tuple[tuple[str, str], ...] = (
    ("completed", ""),
    *(("failed", code.value) for code in JobErrorCode),
)


def count_finished_job(pipe: Pipeline, error_code: str | None) -> None:
    """Add a finished job to the counts, as part of a transaction.

    Args:
        pipe (Pipeline): Redis pipeline to add the command to.
        error_code (str | None): Why the job failed, or None if it completed. An
            unknown code is counted as an internal error, so that the number of
            label values stays fixed.
    """
    if error_code is None:
        field = _COMPLETED
    else:
        known = error_code in {code.value for code in JobErrorCode}
        field = _FAILED + (error_code if known else JobErrorCode.INTERNAL_ERROR.value)
    pipe.hincrby(JOB_OUTCOMES_KEY, field, 1)


def outcome_counts(stored: Mapping[str, str]) -> dict[tuple[str, str], int]:
    """Read the counts, including a zero for each outcome that never happened.

    Args:
        stored (Mapping[str, str]): The hash at `JOB_OUTCOMES_KEY`.

    Returns:
        dict[tuple[str, str], int]: Count by (outcome, error_code).
    """
    return {
        (outcome, code): int(
            stored.get(_COMPLETED if outcome == _COMPLETED else _FAILED + code, 0)
        )
        for outcome, code in OUTCOMES
    }
