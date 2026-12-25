"""What a completed result is missing.

A warning belongs to a job that succeeded: its result can be downloaded, but it is
not everything the user asked for, and the user must be told.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, TypeAdapter


class JobWarningCode(StrEnum):
    """Why a result is not complete.

    Attributes:
        PAGES_TRUNCATED: The service processed only the first pages of a document.
        TRANSCRIPT_FILES_MISSING: The service did not provide some or all of the
            transcript files of a recording.
    """

    PAGES_TRUNCATED = "pages_truncated"
    TRANSCRIPT_FILES_MISSING = "transcript_files_missing"


class JobWarning(BaseModel):
    """One thing a result is missing.

    Attributes:
        code (str): Machine-readable reason (see `JobWarningCode`).
        message (str): What is missing, in words a user understands.
        suggested_action (str): What the user can do about it.
        pages_processed (int | None): Pages that are in the result, if known.
        pages_missing (int | None): Pages that are not in the result, if known.
    """

    code: str = Field(..., description="Machine-readable reason")
    message: str = Field(..., description="What is missing from the result")
    suggested_action: str = Field(..., description="What the user can do about it")
    pages_processed: int | None = Field(
        default=None, description="Pages that are in the result"
    )
    pages_missing: int | None = Field(
        default=None, description="Pages that are not in the result"
    )


_WARNINGS = TypeAdapter(list[JobWarning])


def pages_truncated(
    processed: int | None, missing: int | None, *, suggested_action: str = ""
) -> JobWarning:
    """Say that pages at the end of a document were not processed.

    Args:
        processed (int | None): Pages that were processed, if the service said.
        missing (int | None): Pages that were left out, if known.
        suggested_action (str): What the user can do, if the advice for a
            document over the page limit does not fit.

    Returns:
        JobWarning: The warning.
    """
    if missing is None:
        message = (
            "The processing service left out pages of the document, but did not "
            "say how many."
        )
    elif processed is None:
        message = f"{missing} page(s) at the end of the document were not processed."
    else:
        read = (
            f"first of {processed + missing} pages was"
            if processed == 1
            else f"first {processed} of {processed + missing} pages were"
        )
        message = (
            f"Only the {read} processed. The other {missing} page(s) are not in "
            "the result."
        )
    return JobWarning(
        code=JobWarningCode.PAGES_TRUNCATED.value,
        message=message,
        suggested_action=suggested_action
        or (
            "Split the document into smaller files and upload them again, or ask "
            "your administrator to raise the page limit of the processing service."
        ),
        pages_processed=processed,
        pages_missing=missing,
    )


def transcript_files_missing(names: list[str], *, text_in_result: bool) -> JobWarning:
    """Say that transcript files of a recording are not in the result.

    Args:
        names (list[str]): The files that the service did not provide.
        text_in_result (bool): Whether `result.json` holds the transcribed text.

    Returns:
        JobWarning: The warning.
    """
    missing = (
        "The transcription service did not provide these transcript files: "
        f"{', '.join(names)}."
    )
    check = (
        "If they are still missing, ask your administrator to check the "
        "transcription service."
    )
    if text_in_result:
        message = f"{missing} The text of the transcript is in result.json."
        action = (
            "Take the text from result.json, or upload the recording again to get "
            f"the files. {check}"
        )
    else:
        # #ASSUME: External Resources: Prepare-Audio builds no transcript file at
        # all for a recording in which it recognizes no speech (dom_builder.py
        # refuses one without utterances), so sending that one again is paid for
        # and changes nothing. #VERIFY: test_incomplete_results.py.
        message = (
            f"{missing} result.json holds no transcript text either, which happens "
            "when the service hears no speech in a recording."
        )
        action = (
            "Play the recording. If it has no speech, there is nothing to "
            "transcribe. If it has, upload it again. If the files are still "
            "missing, ask your administrator to check the transcription service."
        )
    return JobWarning(
        code=JobWarningCode.TRANSCRIPT_FILES_MISSING.value,
        message=message,
        suggested_action=action,
    )


def dump_warnings(warnings: list[JobWarning]) -> str:
    """Encode warnings for a Redis hash field.

    Args:
        warnings (list[JobWarning]): The warnings.

    Returns:
        str: JSON, or an empty string if there are none.
    """
    return _WARNINGS.dump_json(warnings).decode() if warnings else ""


def load_warnings(value: str | None) -> list[JobWarning]:
    """Decode a stored warnings field.

    Args:
        value (str | None): JSON written by `dump_warnings`, or nothing.

    Returns:
        list[JobWarning]: The warnings.

    Raises:
        ValueError: If the value is not a list of warnings.
    """
    return _WARNINGS.validate_json(value) if value else []
