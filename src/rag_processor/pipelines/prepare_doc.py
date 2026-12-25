"""Prepare-Doc: quality check and OCR routing for PDFs and images.

`POST /process` takes the file and answers when it is done.
Service: https://github.com/williaby/image-preprocessing-detector
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from rag_processor.models.job_errors import JobErrorCode
from rag_processor.models.job_warnings import pages_truncated
from rag_processor.pipelines.client import json_object
from rag_processor.pipelines.errors import PipelineError
from rag_processor.pipelines.outcome import AdapterResult

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

    from rag_processor.models.job import Job
    from rag_processor.models.job_warnings import JobWarning
    from rag_processor.pipelines.client import ServiceClient

# The service checks the extension as well as the content, so the extension is
# taken from the detected type rather than from the user's filename.
EXTENSION_BY_MIME_TYPE = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tiff",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/x-ms-bmp": ".bmp",
}


def run(job: Job, client: ServiceClient, options: Mapping[str, str]) -> AdapterResult:
    """Send a document to Prepare-Doc.

    Args:
        job (Job): The job to run.
        client (ServiceClient): Client for the service.
        options (Mapping[str, str]): Extra query parameters.

    Returns:
        AdapterResult: The result file, and what it is missing.

    Raises:
        PipelineError: If the document could not be processed.
    """
    # The runner only passes types listed above.
    extension = EXTENSION_BY_MIME_TYPE[job.file_type]
    response = client.upload(
        "/process",
        Path(job.file_path),
        Path(job.filename).stem + extension,
        job.file_type,
        params=options,
    )
    body = json_object(response)
    result = body.get("result")
    if body.get("status") != "completed" or not isinstance(result, dict):
        raise PipelineError(
            JobErrorCode.PROCESSING_FAILED,
            f"status={body.get('status')} error={body.get('error')}",
        )
    warnings = _missing_pages(result)
    if warnings:
        # Whoever reads the stored result later must be able to tell.
        result["gateway_warnings"] = [
            warning.model_dump(exclude_none=True) for warning in warnings
        ]
    content = json.dumps(result, indent=2, ensure_ascii=False).encode()
    return AdapterResult({"result.json": content}, warnings)


def _missing_pages(result: Mapping[str, Any]) -> tuple[JobWarning, ...]:
    """Check whether the service left pages out.

    Prepare-Doc processes only the first pages of a long PDF
    (`IMGPREP_API_MAX_PDF_PAGES_PER_REQUEST`, 100 by default, not settable per
    request) and still answers `completed`. `pages_truncated` counts the rest.

    Args:
        result (Mapping[str, Any]): The `result` object of the response.

    Returns:
        tuple[JobWarning, ...]: The warning, or nothing if no page is missing.
    """
    # #CRITICAL: Data integrity: without this check a partial result looks complete.
    # #VERIFY: the field name is Prepare-Doc's; see test_incomplete_results.py.
    missing = result.get("pages_truncated")
    if not isinstance(missing, int) or missing <= 0:
        return ()
    processed = result.get("num_pages")
    return (
        pages_truncated(processed if isinstance(processed, int) else None, missing),
    )
