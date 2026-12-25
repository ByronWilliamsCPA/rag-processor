"""Prepare-Audio: transcription of audio and video.

`POST /api/v1/process` queues the file; the result is fetched once the job's
status is `completed`.
Service: https://github.com/ByronWilliamsCPA/audio-processor
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from rag_processor.models.job_errors import JobErrorCode
from rag_processor.models.job_warnings import transcript_files_missing
from rag_processor.pipelines.client import json_object
from rag_processor.pipelines.errors import PipelineError
from rag_processor.pipelines.outcome import AdapterResult
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from rag_processor.models.job import Job
    from rag_processor.pipelines.client import ServiceClient

logger = get_logger(__name__)

ARTIFACTS = ("docling_dom.json", "transcript.txt", "transcript.srt", "transcript.vtt")

FIRST_POLL_SECONDS = 2.0
MAX_POLL_SECONDS = 15.0


def run(job: Job, client: ServiceClient, options: Mapping[str, str]) -> AdapterResult:
    """Have Prepare-Audio transcribe a recording.

    Args:
        job (Job): The job to run.
        client (ServiceClient): Client for the service.
        options (Mapping[str, str]): Extra form fields, for example `language`.

    Returns:
        AdapterResult: The result files, and what they are missing.

    Raises:
        PipelineError: If the recording could not be transcribed.
    """
    response = _submit(job, client, options)
    remote_id = _remote_job_id(json_object(response))
    logger.info("Transcription queued", remote_job_id=remote_id)

    _wait_until_done(client, remote_id)

    # The full result is required. The other formats are generated from it, and
    # the service may finish without some of them.
    results = _get_accepted_job(client, f"/api/v1/results/{remote_id}")
    body = json_object(results)
    transcription = _require_transcript(body)
    files = {"result.json": results.content}
    missing: list[str] = []
    for name in ARTIFACTS:
        try:
            files[name] = client.get(f"/api/v1/artifacts/{remote_id}/{name}").content
        except PipelineError as exc:
            # Only an artifact the service does not have may be left out.
            if exc.status != 404:
                raise
            logger.warning("Artifact not available", artifact=name, problem=exc.detail)
            missing.append(name)
    if not missing:
        return AdapterResult(files)

    # #CRITICAL: Data integrity: the service completes a job whose transcript
    # files it failed to generate, and then answers 404 for them. Without a
    # warning the recording looks complete.
    # #VERIFY: test_incomplete_results.py, and the end-to-end test.
    text = transcription.get("transcript")
    warning = transcript_files_missing(
        missing, text_in_result=isinstance(text, str) and bool(text.strip())
    )
    # Whoever reads the stored result later must be able to tell.
    body["gateway_warnings"] = [warning.model_dump(exclude_none=True)]
    files["result.json"] = json.dumps(body, indent=2, ensure_ascii=False).encode()
    return AdapterResult(files, (warning,))


def _submit(
    job: Job, client: ServiceClient, options: Mapping[str, str]
) -> httpx.Response:
    """Send a recording to Prepare-Audio.

    Args:
        job (Job): The job to run.
        client (ServiceClient): Client for the service.
        options (Mapping[str, str]): Extra form fields.

    Returns:
        httpx.Response: The answer that accepts the recording.

    Raises:
        PipelineError: If it was not accepted.
    """
    try:
        return client.upload(
            "/api/v1/process",
            Path(job.file_path),
            job.filename,
            job.file_type,
            data=options,
            repeatable=False,
        )
    except PipelineError as exc:
        # #ASSUME: External Resources: Prepare-Audio answers 500, not a 4xx, for a
        # recording that FFprobe cannot read (services/audio_converter.py raises
        # AudioProcessorError; api/routes.py turns it into a 500). It answers 500
        # for faults of its own too, so the user is told of both. Any other
        # failure says nothing about the file.
        # #VERIFY: test_pipelines.py and the end-to-end test.
        if exc.status != 500:
            raise
        raise PipelineError(
            JobErrorCode.SERVICE_ERROR, exc.detail, status=exc.status
        ) from exc


def _get_accepted_job(client: ServiceClient, path: str) -> httpx.Response:
    """Ask about a job that the service has just accepted.

    Elsewhere a 404 means that the URL is wrong. Here the submit has just worked,
    so it means that the service no longer has the job: it expired, or an
    in-memory job store was restarted.

    Args:
        client (ServiceClient): Client for the service.
        path (str): Status or results path of the job.

    Returns:
        httpx.Response: The successful response.

    Raises:
        PipelineError: If the request failed.
    """
    try:
        return client.get(path)
    except PipelineError as exc:
        if exc.status != 404:
            raise
        raise PipelineError(
            JobErrorCode.SERVICE_UNAVAILABLE, exc.detail, status=exc.status
        ) from exc


def _remote_job_id(body: dict[str, Any]) -> str:
    """Read the job ID from the submit response.

    Args:
        body (dict[str, Any]): Parsed response.

    Returns:
        str: The job ID, safe to use in a URL path.

    Raises:
        PipelineError: If there is no valid ID.
    """
    try:
        return str(UUID(str(body.get("job_id"))))
    except ValueError as exc:
        raise PipelineError(
            JobErrorCode.PIPELINE_NOT_CONFIGURED, "response has no valid job_id"
        ) from exc


def _require_transcript(body: dict[str, Any]) -> dict[str, object]:
    """Reject a result that holds no transcript.

    Prepare-Audio reports a job as completed, with `result.transcription` set to
    null, when it has no speech-to-text key.

    Args:
        body (dict[str, Any]): Parsed results response.

    Returns:
        dict[str, object]: The transcription.

    Raises:
        PipelineError: If there is no transcript.
    """
    result = body.get("result")
    result = cast("dict[str, object]", result) if isinstance(result, dict) else {}
    transcription = result.get("transcription")
    if not isinstance(transcription, dict):
        raise PipelineError(
            JobErrorCode.PIPELINE_NOT_CONFIGURED,
            f"completed without a transcript: {result.get('warning')}",
        )
    return cast("dict[str, object]", transcription)


def _wait_until_done(client: ServiceClient, remote_id: str) -> None:
    """Poll until the transcription has finished.

    Args:
        client (ServiceClient): Client for the service.
        remote_id (str): The service's job ID.

    Raises:
        PipelineError: If the transcription failed or took too long.
    """
    delay = FIRST_POLL_SECONDS
    while True:
        client.sleep(delay)
        body = json_object(_get_accepted_job(client, f"/api/v1/status/{remote_id}"))
        status = body.get("status")
        if status == "completed":
            return
        if status == "failed":
            raise PipelineError(JobErrorCode.PROCESSING_FAILED, str(body.get("error")))
        delay = min(delay * 1.5, MAX_POLL_SECONDS)
