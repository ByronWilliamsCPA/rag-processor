"""Tests for the deletion of files whose records have expired."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from rag_processor.core.config import settings
from rag_processor.models.batch import Batch
from rag_processor.models.job import Job
from rag_processor.queue import retention, sweeper
from rag_processor.queue.redis_store import RedisStore

DAY = 86_400


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Upload and result directories, with a 30-day retention period."""
    uploads, results = tmp_path / "uploads", tmp_path / "results"
    uploads.mkdir()
    results.mkdir()
    monkeypatch.setattr(settings, "upload_dir", str(uploads))
    monkeypatch.setattr(settings, "result_dir", str(results))
    monkeypatch.setattr(settings, "file_retention_days", 30)
    return uploads, results


@pytest.fixture
def store() -> Iterator[RedisStore]:
    """In-memory store that the cleanup reads."""
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with patch.object(retention, "get_redis_store", return_value=fake):
        yield fake


def _folder(root: Path, name: str | None = None, age_days: float = 40) -> Path:
    """Create a folder holding one file, last changed `age_days` ago."""
    folder = root / (name or str(uuid4()))
    folder.mkdir()
    (folder / "file.bin").write_bytes(b"data")
    changed = time.time() - age_days * DAY
    os.utime(folder, (changed, changed))
    return folder


def _batch(store: RedisStore) -> Batch:
    """Save a batch record."""
    batch = Batch(created_by_email="user@example.com", created_by_user_id="u1")
    store.save_batch(batch)
    return batch


def _finished_job(store: RedisStore, trace_folder: str) -> Job:
    """Save a job record that points at results in `trace_folder`."""
    job = Job(
        batch_id=uuid4(),
        filename="scan.pdf",
        file_path="/nowhere",
        file_type="application/pdf",
        file_size_bytes=1,
        result_path=f"{trace_folder}/prepare-doc",
    )
    store.save_job(job)
    return job


class TestRemoveExpiredFiles:
    """What is deleted, and what must never be."""

    def test_nothing_is_deleted_by_default(
        self, roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uploads, results = roots
        monkeypatch.setattr(settings, "file_retention_days", 0)
        old = [_folder(uploads, age_days=4000), _folder(results, age_days=4000)]

        assert retention.remove_expired_files() == 0
        assert all(folder.is_dir() for folder in old)

    def test_the_setting_is_off_unless_configured(self) -> None:
        assert type(settings).model_fields["file_retention_days"].default == 0

    def test_old_folders_without_a_record_are_deleted(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        upload, result = _folder(uploads), _folder(results)

        assert retention.remove_expired_files() == 2
        assert not upload.exists()
        assert not result.exists()

    def test_folders_that_records_refer_to_are_kept(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        upload = _folder(uploads, str(_batch(store).batch_id))
        trace = str(uuid4())
        _finished_job(store, trace)
        result = _folder(results, trace)

        assert retention.remove_expired_files() == 0
        assert upload.is_dir()
        assert result.is_dir()

    def test_recent_folders_are_kept(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        recent = [_folder(uploads, age_days=29), _folder(results, age_days=0)]

        assert retention.remove_expired_files() == 0
        assert all(folder.is_dir() for folder in recent)

    def test_only_folders_this_service_named_are_touched(
        self, roots: tuple[Path, Path], store: RedisStore, tmp_path: Path
    ) -> None:
        uploads, _ = roots
        kept = [
            _folder(uploads, "lost+found"),
            _folder(uploads, uuid4().hex),
            _folder(tmp_path, str(uuid4())),
        ]
        old = time.time() - 40 * DAY
        stray = uploads / str(uuid4())
        stray.write_text("a file, not a folder")
        os.utime(stray, (old, old))
        link = uploads / str(uuid4())
        link.symlink_to(kept[2], target_is_directory=True)

        assert retention.remove_expired_files() == 0
        assert all((folder / "file.bin").is_file() for folder in kept)
        assert stray.is_file()
        assert link.is_symlink()

    def test_one_directory_for_both_keeps_referenced_results(
        self,
        roots: tuple[Path, Path],
        store: RedisStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        uploads, _ = roots
        monkeypatch.setattr(settings, "result_dir", str(uploads))
        trace = str(uuid4())
        _finished_job(store, trace)
        result = _folder(uploads, trace)

        assert retention.remove_expired_files() == 0
        assert result.is_dir()

    def test_nothing_is_deleted_if_redis_cannot_be_read(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        upload = _folder(uploads)

        with (
            patch.object(store, "result_folders", side_effect=RedisConnectionError),
            pytest.raises(RedisConnectionError),
        ):
            retention.remove_expired_files()
        assert upload.is_dir()

    def test_a_folder_that_cannot_be_deleted_is_skipped(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        _folder(uploads)

        with patch.object(retention.shutil, "rmtree", side_effect=PermissionError):
            assert retention.remove_expired_files() == 0


class TestScheduledCleanup:
    """The gateway's housekeeping loop."""

    def test_cleanup_runs_once_an_hour_and_an_error_does_not_end_the_loop(
        self,
    ) -> None:
        async def run() -> tuple[int, int]:
            enough = asyncio.Event()
            loop = asyncio.get_running_loop()
            sweeps = 0

            def sweep() -> int:
                nonlocal sweeps
                sweeps += 1
                if sweeps == 3:
                    loop.call_soon_threadsafe(enough.set)
                return 0

            with (
                patch.object(sweeper, "fail_stale_jobs", side_effect=sweep),
                patch.object(
                    sweeper, "remove_expired_files", side_effect=OSError("disk")
                ) as cleanup,
            ):
                task = sweeper.StaleJobSweeper(interval_seconds=0.01)
                task.start()
                await asyncio.wait_for(enough.wait(), timeout=5)
                await task.stop()
            return sweeps, cleanup.call_count

        sweeps, cleanups = asyncio.run(run())

        assert sweeps >= 3
        assert cleanups == 1
