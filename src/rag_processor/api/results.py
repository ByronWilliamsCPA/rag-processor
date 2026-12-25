"""Stored result files and how they are packaged for download."""

from __future__ import annotations

import tempfile
import unicodedata
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

from rag_processor.core.config import settings
from rag_processor.models.job import JobStatus

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rag_processor.models.job import Job

MAX_STEM_LENGTH = 100


def has_result(job: Job) -> bool:
    """Tell whether a job has results to download.

    Args:
        job (Job): The job.

    Returns:
        bool: True if it completed and recorded where its results are.
    """
    return job.status is JobStatus.COMPLETED and bool(job.result_path)


def result_files(job: Job) -> list[Path]:
    """List a job's result files.

    Args:
        job (Job): The job.

    Returns:
        list[Path]: Files sorted by name. Empty if there are none.
    """
    if not has_result(job):
        return []
    root = Path(settings.result_dir).resolve()
    folder = (root / str(job.result_path)).resolve()
    # #CRITICAL: Security: the path comes from storage and is served to a user.
    # #VERIFY: it must stay inside the result directory, links included.
    if not folder.is_relative_to(root) or not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and not p.is_symlink())


def safe_stem(filename: str) -> str:
    """Turn an uploaded filename into a name that is safe to reuse.

    Args:
        filename (str): Name the user gave the file.

    Returns:
        str: The name without folders, extension or control characters.
    """
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    printable = "".join(c for c in name if unicodedata.category(c)[0] != "C")
    stem = Path(printable).stem.strip(". ")
    return stem[:MAX_STEM_LENGTH] or "file"


def write_zip(
    entries: list[tuple[str, Path]], texts: Mapping[str, str] | None = None
) -> Path:
    """Write files into a temporary ZIP archive.

    The sources are read and compressed in pieces, so their size does not
    matter for memory use.

    Args:
        entries (list[tuple[str, Path]]): Name in the archive and source file.
        texts (Mapping[str, str] | None): Further members given as text, by name.

    Returns:
        Path: The archive. The caller deletes it.

    Raises:
        OSError: If a file cannot be read or the archive cannot be written.
    """
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as handle:
        path = Path(handle.name)
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, source in entries:
                archive.write(source, name)
            for name, text in (texts or {}).items():
                archive.writestr(name, text)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path
