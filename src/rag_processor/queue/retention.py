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


def _may_delete(folder: Path, expired: set[str], cutoff: float) -> bool:
    """Tell whether a folder can go.

    Args:
        folder (Path): Entry of the upload or result directory.
        expired (set[str]): Finished folders that no record refers to any more.
        cutoff (float): Folders changed after this time are kept.

    Returns:
        bool: True if nothing speaks for keeping it.
    """
    # #CRITICAL: Data integrity: this deletes users' files for good.
    # #VERIFY: only a folder that was seen finished, that no record refers to
    # now, that this service named, and unchanged for the whole retention
    # period. A missing record alone never counts.
    return (
        folder.name in expired
        and _named_by_us(folder)
        and folder.stat().st_mtime <= cutoff
    )


def remove_expired_files() -> int:
    """Delete the folders of finished work whose records have expired.

    Does nothing unless `settings.file_retention_days` is set. Uploads are kept
    in a folder per batch, results in a folder per run (`trace_id`). Each call
    first notes which folders the records show as finished; only those are ever
    deleted. So files of work that never ran, files this Redis never had records
    for, and everything after Redis lost its data, are left alone. If Redis
    cannot be read the error is passed on and nothing further is deleted.

    Returns:
        int: Number of folders deleted.
    """
    days = settings.file_retention_days
    if not days:
        return 0

    cutoff = time.time() - days * _SECONDS_PER_DAY
    store = get_redis_store()
    recorded = store.recorded_folders()
    store.mark_folders(recorded)
    expired = store.finished_folders() - recorded.referenced
    removed = 0
    for root in {Path(settings.upload_dir), Path(settings.result_dir)}:
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            if not _may_delete(folder, expired, cutoff):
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
            store.forget_folder(folder.name)
            removed += 1
    return removed
