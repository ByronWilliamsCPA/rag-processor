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
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus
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


def _batch(
    store: RedisStore, status: BatchStatus = BatchStatus.COMPLETED, files: int = 1
) -> Batch:
    """Save a batch record."""
    batch = Batch(
        created_by_email="user@example.com",
        created_by_user_id="u1",
        status=status,
        total_files=files,
    )
    store.save_batch(batch)
    return batch


def _job(
    store: RedisStore,
    batch: Batch,
    status: JobStatus = JobStatus.COMPLETED,
    result_path: str | None = None,
) -> Job:
    """Save a job record of `batch`."""
    job = Job(
        batch_id=batch.batch_id,
        filename="scan.pdf",
        file_path="/nowhere",
        file_type="application/pdf",
        file_size_bytes=1,
        status=status,
        result_path=result_path,
    )
    store.save_job(job)
    return job


def _expire_records(store: RedisStore) -> None:
    """Do what Redis does once the retention of records has passed."""
    for pattern in ("batch:*", "job:*"):
        for key in list(store._redis.scan_iter(match=pattern)):
            store._redis.delete(key)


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

    def test_finished_work_is_deleted_once_its_records_have_expired(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        batch = _batch(store)
        job = _job(store, batch)
        upload = _folder(uploads, str(batch.batch_id))
        result = _folder(results, str(job.trace_id))

        assert retention.remove_expired_files() == 0  # the records still live
        _expire_records(store)
        assert retention.remove_expired_files() == 2
        assert not upload.exists()
        assert not result.exists()
        assert store.finished_folders() == set()

    def test_results_in_a_folder_the_job_names_are_deleted_too(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        _, results = roots
        folder = str(uuid4())
        _job(store, _batch(store), result_path=f"{folder}/prepare-doc")
        result = _folder(results, folder)

        assert retention.remove_expired_files() == 0
        _expire_records(store)
        assert retention.remove_expired_files() == 1
        assert not result.exists()

    def test_folders_no_record_was_ever_seen_for_are_kept(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        # Uploaded while queueing was off, or Redis is new, wiped or another one
        uploads, results = roots
        unknown = [_folder(uploads, age_days=4000), _folder(results, age_days=4000)]

        assert retention.remove_expired_files() == 0
        assert all(folder.is_dir() for folder in unknown)

    @pytest.mark.parametrize("status", [JobStatus.QUEUED, JobStatus.PROCESSING])
    def test_work_that_never_finished_is_kept(
        self, roots: tuple[Path, Path], store: RedisStore, status: JobStatus
    ) -> None:
        uploads, results = roots
        batch = _batch(store, BatchStatus.PROCESSING)
        job = _job(store, batch, status)
        kept = [
            _folder(uploads, str(batch.batch_id)),
            _folder(results, str(job.trace_id)),
        ]

        assert retention.remove_expired_files() == 0
        _expire_records(store)
        assert retention.remove_expired_files() == 0
        assert all(folder.is_dir() for folder in kept)

    def test_one_unfinished_job_keeps_the_uploads_of_its_batch(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        # The batch record claims to be done; a job says otherwise
        batch = _batch(store, files=2)
        _job(store, batch)
        _job(store, batch, JobStatus.QUEUED)
        upload = _folder(uploads, str(batch.batch_id))

        retention.remove_expired_files()
        _expire_records(store)
        assert retention.remove_expired_files() == 0
        assert upload.is_dir()

    def test_a_retried_batch_is_no_longer_counted_as_finished(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        batch = _batch(store)
        job = _job(store, batch, JobStatus.FAILED)
        upload = _folder(uploads, str(batch.batch_id))
        retention.remove_expired_files()

        store.update_batch_status(batch.batch_id, status=BatchStatus.PROCESSING)
        store.update_job_status(job.job_id, status=JobStatus.QUEUED)
        retention.remove_expired_files()
        _expire_records(store)

        assert retention.remove_expired_files() == 0
        assert upload.is_dir()

    def test_a_retry_protects_the_uploads_before_any_further_cleanup(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        batch = _batch(store, BatchStatus.FAILED)
        job = _job(store, batch, JobStatus.FAILED)
        upload = _folder(uploads, str(batch.batch_id))
        retention.remove_expired_files()

        # No cleanup runs again until the records are gone
        assert store.requeue_failed_job(job.job_id, uuid4())
        _expire_records(store)

        assert retention.remove_expired_files() == 0
        assert upload.is_dir()

    def test_an_expired_job_record_does_not_make_its_batch_finished(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        # Two files; the record of the one that still waited is already gone
        batch = _batch(store, files=2)
        _job(store, batch)
        upload = _folder(uploads, str(batch.batch_id))

        assert retention.remove_expired_files() == 0
        _expire_records(store)
        assert retention.remove_expired_files() == 0
        assert upload.is_dir()

    def test_a_record_listed_twice_is_counted_once(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        batch = _batch(store, files=2)
        _job(store, batch)
        scan = store._redis.scan_iter

        def twice(match: str, count: int) -> Iterator[str]:
            for key in scan(match=match, count=count):
                yield key
                yield key

        with patch.object(store._redis, "scan_iter", twice):
            folders = store.recorded_folders()

        assert str(batch.batch_id) not in folders.finished

    def test_a_finished_batch_stays_finished_as_its_job_records_expire(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        batch = _batch(store, files=2)
        first, _second = _job(store, batch), _job(store, batch)
        upload = _folder(uploads, str(batch.batch_id))
        retention.remove_expired_files()

        store._redis.delete(f"job:{first.job_id}")
        assert retention.remove_expired_files() == 0
        _expire_records(store)

        assert retention.remove_expired_files() == 1
        assert not upload.exists()

    def test_a_record_that_expires_while_being_read_changes_nothing(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        batch = _batch(store)
        _job(store, batch)
        retention.remove_expired_files()
        marked = store.finished_folders()

        with patch.object(store._redis, "hmget", lambda _key, keys: [None] * len(keys)):
            store.mark_folders(store.recorded_folders())

        assert str(batch.batch_id) in marked
        assert store.finished_folders() == marked

    def test_folders_that_records_refer_to_are_kept(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        batch = _batch(store)
        job = _job(store, batch)
        kept = [
            _folder(uploads, str(batch.batch_id)),
            _folder(results, str(job.trace_id)),
        ]

        assert retention.remove_expired_files() == 0
        assert retention.remove_expired_files() == 0
        assert all(folder.is_dir() for folder in kept)

    def test_recent_folders_are_kept(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        recent = [_folder(uploads, age_days=29), _folder(results, age_days=0)]
        store._redis.sadd("files:finished", *(folder.name for folder in recent))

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
        names = [kept[0].name, kept[1].name, stray.name, link.name]
        store._redis.sadd("files:finished", *names)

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
        job = _job(store, _batch(store))
        result = _folder(uploads, str(job.trace_id))

        assert retention.remove_expired_files() == 0
        assert result.is_dir()

    def test_nothing_is_deleted_if_redis_cannot_be_read(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        upload = _folder(uploads)
        store._redis.sadd("files:finished", upload.name)

        with (
            patch.object(store, "recorded_folders", side_effect=RedisConnectionError),
            pytest.raises(RedisConnectionError),
        ):
            retention.remove_expired_files()
        assert upload.is_dir()

    def test_a_folder_that_cannot_be_deleted_is_tried_again_later(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        upload = _folder(uploads)
        store._redis.sadd("files:finished", upload.name)

        with patch.object(retention.shutil, "rmtree", side_effect=PermissionError):
            assert retention.remove_expired_files() == 0
        assert retention.remove_expired_files() == 1


class TestBookkeeping:
    """What the cleanup itself keeps in Redis."""

    def test_stays_the_same_size_however_much_work_passes_through(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, results = roots
        sizes = []
        for _ in range(5):
            batch = _batch(store, files=2)
            done = _job(store, batch)
            # A failed job leaves no result folder
            _job(store, batch, JobStatus.FAILED)
            _folder(uploads, str(batch.batch_id))
            _folder(results, str(done.trace_id))
            retention.remove_expired_files()
            _expire_records(store)
            retention.remove_expired_files()
            retention.prune_batch_lists()
            sizes.append(
                (
                    store._redis.scard("files:finished"),
                    store._redis.zcard("user_batches:user@example.com"),
                )
            )

        assert sizes == [(0, 0)] * 5
        assert list(uploads.iterdir()) == list(results.iterdir()) == []

    def test_a_folder_removed_by_hand_is_forgotten(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        uploads, _ = roots
        kept = _folder(uploads, age_days=1)
        store._redis.sadd("files:finished", kept.name, str(uuid4()))

        retention.remove_expired_files()

        assert store.finished_folders() == {kept.name}

    def test_nothing_is_forgotten_while_a_directory_is_missing(
        self, roots: tuple[Path, Path], store: RedisStore
    ) -> None:
        _, results = roots
        results.rmdir()
        name = str(uuid4())
        store._redis.sadd("files:finished", name)

        retention.remove_expired_files()

        assert store.finished_folders() == {name}

    def test_only_expired_batches_leave_the_lists(self, store: RedisStore) -> None:
        expired, kept = _batch(store), _batch(store)
        store._redis.delete(f"batch:{expired.batch_id}")

        assert retention.prune_batch_lists() == 1

        listed = store._redis.zrange("user_batches:user@example.com", 0, -1)
        assert listed == [str(kept.batch_id)]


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
                patch.object(sweeper, "LostWorkerReporter") as reporter,
                patch.object(sweeper, "prune_batch_lists", return_value=2) as prune,
                patch.object(
                    sweeper, "remove_expired_files", side_effect=OSError("disk")
                ) as cleanup,
            ):
                reporter.return_value.return_value = 0
                task = sweeper.StaleJobSweeper(interval_seconds=0.01)
                task.start()
                await asyncio.wait_for(enough.wait(), timeout=5)
                await task.stop()
            assert prune.call_count == 1
            # Looked for lost workers on every sweep, not once an hour.
            assert reporter.return_value.call_count >= 2
            return sweeps, cleanup.call_count

        sweeps, cleanups = asyncio.run(run())

        assert sweeps >= 3
        assert cleanups == 1
