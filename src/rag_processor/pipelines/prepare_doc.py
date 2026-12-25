"""Prepare-Doc: quality check and OCR routing for PDFs and images.

`POST /process` takes the file and answers when it is done.
Service: https://github.com/williaby/image-preprocessing-detector
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines.client import json_object
from rag_processor.pipelines.errors import PipelineError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rag_processor.models.job import Job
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


def run(
    job: Job, client: ServiceClient, options: Mapping[str, str]
) -> dict[str, bytes]:
    """Send a document to Prepare-Doc.

    Args:
        job (Job): The job to run.
        client (ServiceClient): Client for the service.
        options (Mapping[str, str]): Extra query parameters.

    Returns:
        dict[str, bytes]: Result files by name.

    Raises:
        PipelineError: If the document could not be processed.
    """
    extension = EXTENSION_BY_MIME_TYPE.get(job.file_type)
    if extension is None:
        raise PipelineError(
            JobErrorCode.UNSUPPORTED_FILE_TYPE, f"no service accepts {job.file_type}"
        )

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
    return {"result.json": json.dumps(result, indent=2, ensure_ascii=False).encode()}
