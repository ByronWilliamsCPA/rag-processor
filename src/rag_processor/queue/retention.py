"""Deletion of uploaded files and results whose records have expired."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from uuid import UUID

from rag_processor.core.config import settings
from rag_processor.queue.redis_store import get_redis_store
from rag_processor.utils.logging import get_logger

logger = get_logger(__name__)

_SECONDS_PER_DAY = 86_400


def _named_by_us(folder: Path) -> bool:
    """Tell whether a folder has the kind of name this service gives.

    Args:
        folder (Path): Entry of the upload or result directory.

    Returns:
        bool: True for a real folder, not a link, whose name is a UUID.
    """
    if folder.is_symlink() or not folder.is_dir():
        return False
    try:
        return str(UUID(folder.name)) == folder.name
    except ValueError:
        return False


def remove_expired_files() -> int:
    """Delete upload and result folders that no record refers to any more.

    Does nothing unless `settings.file_retention_days` is set. Uploads are kept
    in a folder per batch, results in a folder per run (`trace_id`). If Redis
    cannot be read the error is passed on and nothing further is deleted.

    Returns:
        int: Number of folders deleted.
    """
    days = settings.file_retention_days
    if not days:
        return 0

    cutoff = time.time() - days * _SECONDS_PER_DAY
    store = get_redis_store()
    in_use = store.result_folders()
    removed = 0
    for root in {Path(settings.upload_dir), Path(settings.result_dir)}:
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            # #CRITICAL: Data integrity: this deletes users' files for good.
            # #VERIFY: only a folder this service named, unchanged for the whole
            # retention period, that no job's results and no batch refer to. Both
            # are checked for either directory, in case one setting serves both.
            if not _named_by_us(folder) or folder.stat().st_mtime > cutoff:
                continue
            if folder.name in in_use or store.batch_exists(folder.name):
                continue
            try:
                shutil.rmtree(folder)
            except OSError as exc:
                logger.warning(
                    "Could not delete expired files",
                    folder=str(folder),
                    error=str(exc),
                )
                continue
            removed += 1
    return removed
