"""Runs the right service for a job and stores what it returns."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import get_pipeline_config
from rag_processor.models.job import Pipeline
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import prepare_audio, prepare_doc
from rag_processor.pipelines.client import ServiceClient
from rag_processor.pipelines.errors import PipelineError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import httpx

    from rag_processor.models.job import Job

    Adapter = Callable[[Job, ServiceClient, Mapping[str, str]], dict[str, bytes]]

# Adapter and result folder for each pipeline. The folder names are the pipeline's
# storage layout, see docs/architecture/pipeline-level-0.md.
_ADAPTERS: dict[Pipeline, tuple[Adapter, str]] = {
    Pipeline.OCR: (prepare_doc.run, "01-preprocessed"),
    Pipeline.DOC_PROCESSING: (prepare_doc.run, "01-preprocessed"),
    Pipeline.TRANSCRIPTION: (prepare_audio.run, "02-transcribed"),
}


def run_pipeline(job: Job, *, transport: httpx.BaseTransport | None = None) -> str:
    """Process a job's file and store the results.

    Args:
        job (Job): The job to run.
        transport (httpx.BaseTransport | None): Replaces the network in tests.

    Returns:
        str: Folder that holds the results, relative to `settings.result_dir`.

    Raises:
        PipelineError: If the file could not be processed.
    """
    if job.routed_to not in _ADAPTERS:
        raise PipelineError(
            JobErrorCode.UNSUPPORTED_FILE_TYPE,
            f"no pipeline for {job.file_type} ({job.classification.value})",
        )
    adapter, folder = _ADAPTERS[job.routed_to]
    config = get_pipeline_config().pipelines.get(job.routed_to)
    if config is None or not config.url:
        raise PipelineError(
            JobErrorCode.PIPELINE_NOT_CONFIGURED, f"no URL for {job.routed_to.value}"
        )
    if not Path(job.file_path).is_file():
        raise PipelineError(JobErrorCode.FILE_MISSING, job.file_path)

    with ServiceClient(config, str(job.trace_id), transport=transport) as client:
        files = adapter(job, client, config.options)
    return _store(f"{job.trace_id}/{folder}", files)


def _store(relative_dir: str, files: dict[str, bytes]) -> str:
    """Write result files so that the folder is either complete or absent.

    Args:
        relative_dir (str): Target folder, relative to `settings.result_dir`.
        files (dict[str, bytes]): File contents by name.

    Returns:
        str: `relative_dir`.

    Raises:
        OSError: If the files cannot be written.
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
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return relative_dir
