"""Runs the right service for a job and stores what it returns."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import get_pipeline_config
from rag_processor.models.job import Pipeline
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import prepare_audio, prepare_doc
from rag_processor.pipelines.client import ServiceClient, form_bytes
from rag_processor.pipelines.errors import PipelineError
from rag_processor.pipelines.outcome import PipelineResult

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    import httpx

    from rag_processor.models.job import Job
    from rag_processor.pipelines.outcome import AdapterResult

    Adapter = Callable[[Job, ServiceClient, Mapping[str, str]], AdapterResult]

# Adapter, result folder and accepted MIME types (None for any) for each
# pipeline. The folder names are the pipeline's storage layout, see
# docs/architecture/pipeline-level-0.md.
_DOCUMENTS = (prepare_doc.run, "01-preprocessed", prepare_doc.EXTENSION_BY_MIME_TYPE)
_ADAPTERS: dict[Pipeline, tuple[Adapter, str, Collection[str] | None]] = {
    Pipeline.OCR: _DOCUMENTS,
    Pipeline.DOC_PROCESSING: _DOCUMENTS,
    Pipeline.TRANSCRIPTION: (prepare_audio.run, "02-transcribed", None),
}


# Prepare-Audio compares the Content-Length of the whole request with its limit,
# so the form around a recording counts towards it.
_LIMITS_THE_WHOLE_REQUEST = frozenset({Pipeline.TRANSCRIPTION})

# What the user calls the files of each service, and the pipelines that use it.
_FAMILIES = (
    ("PDF and image files", (Pipeline.OCR, Pipeline.DOC_PROCESSING)),
    ("Audio and video files", (Pipeline.TRANSCRIPTION,)),
)


@dataclass(frozen=True)
class SizeLimit:
    """Largest file a service accepts.

    Attributes:
        label (str): What the user calls the files of this service.
        max_file_size_mb (int): The limit, in units of 1024 * 1024 bytes.
        form_bytes (int): Part of the limit that the rest of the request takes,
            for a service that measures the whole request.
    """

    label: str
    max_file_size_mb: int
    form_bytes: int = 0

    @property
    def max_file_bytes(self) -> int:
        """Return the size of the largest file that the service takes.

        Returns:
            int: Bytes.
        """
        return self.max_file_size_mb * 1024 * 1024 - self.form_bytes


def size_limit(pipeline: Pipeline, mime_type: str, filename: str) -> SizeLimit | None:
    """Return the size limit of the service that would process a file.

    Args:
        pipeline (Pipeline): Pipeline the file is routed to.
        mime_type (str): MIME type of the file.
        filename (str): Name the file is sent with.

    Returns:
        SizeLimit | None: The limit, or None if no service takes the file or the
            service has no limit of its own.
    """
    adapter, _, accepted = _ADAPTERS.get(pipeline, (None, "", None))
    if adapter is None or (accepted is not None and mime_type not in accepted):
        return None
    config = get_pipeline_config().pipelines.get(pipeline)
    if config is None or config.max_file_size_mb is None:
        return None
    label = next(label for label, members in _FAMILIES if pipeline in members)
    around = (
        form_bytes(filename, mime_type, config.options)
        if pipeline in _LIMITS_THE_WHOLE_REQUEST
        else 0
    )
    return SizeLimit(label, config.max_file_size_mb, around)


def duration_limit(pipeline: Pipeline) -> float | None:
    """Return the longest recording that the service of a pipeline accepts.

    Args:
        pipeline (Pipeline): Pipeline the file is routed to.

    Returns:
        float | None: Hours, or None if the service has no such limit.
    """
    config = get_pipeline_config().pipelines.get(pipeline)
    return config.max_duration_hours if config else None


def size_limits(mime_types: Collection[str]) -> list[tuple[SizeLimit, list[str]]]:
    """List the services' size limits and the file types each applies to.

    Args:
        mime_types (Collection[str]): Types that can be uploaded.

    Returns:
        list[tuple[SizeLimit, list[str]]]: Each limit with its MIME types. Where
            two pipelines of one service are configured differently, the larger
            limit is given; `size_limit` is exact.
    """
    documents = [t for t in mime_types if t in prepare_doc.EXTENSION_BY_MIME_TYPE]
    media = [t for t in mime_types if t.startswith(("audio/", "video/"))]
    pipelines = get_pipeline_config().pipelines
    limits: list[tuple[SizeLimit, list[str]]] = []
    for (label, members), types in zip(_FAMILIES, (documents, media), strict=True):
        found = [
            config.max_file_size_mb
            for pipeline in members
            if (config := pipelines.get(pipeline)) and config.max_file_size_mb
        ]
        if types and found:
            limits.append((SizeLimit(label, max(found)), types))
    return limits


def run_pipeline(
    job: Job, *, transport: httpx.BaseTransport | None = None
) -> PipelineResult:
    """Process a job's file and store the results.

    Args:
        job (Job): The job to run.
        transport (httpx.BaseTransport | None): Replaces the network in tests.

    Returns:
        PipelineResult: Where the results are, and what they are missing.

    Raises:
        PipelineError: If the file could not be processed.
    """
    adapter, folder, accepted = _ADAPTERS.get(job.routed_to, (None, "", None))
    # Checked before the connection settings: setting up the service would not
    # make a type it cannot read work.
    if adapter is None or (accepted is not None and job.file_type not in accepted):
        raise PipelineError(
            JobErrorCode.UNSUPPORTED_FILE_TYPE,
            f"no service for {job.file_type} ({job.classification.value})",
        )
    config = get_pipeline_config().pipelines.get(job.routed_to)
    if config is None or not config.url:
        raise PipelineError(
            JobErrorCode.PIPELINE_NOT_CONFIGURED, f"no URL for {job.routed_to.value}"
        )
    if not Path(job.file_path).is_file():
        raise PipelineError(JobErrorCode.FILE_MISSING, job.file_path)

    with ServiceClient(config, str(job.trace_id), transport=transport) as client:
        received = adapter(job, client, config.options)
    path = _store(f"{job.trace_id}/{folder}", received.files)
    return PipelineResult(path, received.warnings)


def _store(relative_dir: str, files: dict[str, bytes]) -> str:
    """Write result files so that the folder is either complete or absent.

    Args:
        relative_dir (str): Target folder, relative to `settings.result_dir`.
        files (dict[str, bytes]): File contents by name.

    Returns:
        str: `relative_dir`.
    """
    target = Path(settings.result_dir) / relative_dir
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".partial-", dir=target.parent))
    try:
        for name, content in files.items():
            (staging / name).write_bytes(content)
        # Left over if the same run got this far before and was delivered again.
        shutil.rmtree(target, ignore_errors=True)
        staging.rename(target)
    finally:
        # Also on a job timeout, which is not an OSError. Gone after a rename.
        shutil.rmtree(staging, ignore_errors=True)
    return relative_dir
