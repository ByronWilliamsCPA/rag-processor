"""Listing batches, downloading results and retrying failed jobs."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch
from uuid import uuid4

import fakeredis
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from rag_processor.api import batch as batch_api
from rag_processor.api.results import result_files, safe_stem
from rag_processor.core.config import settings
from rag_processor.main import app, create_app
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus, Pipeline
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.redis_store import RedisStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

# The user that requests act as when Cloudflare Access is off.
ME = "dev@localhost"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RedisStore]:
    """One in-memory store for the API and the job functions."""
    monkeypatch.setattr(settings, "result_dir", str(tmp_path / "results"))
    monkeypatch.setattr(settings, "enqueue_enabled", True)
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake),
        patch.object(batch_api, "get_redis_store", return_value=fake),
    ):
        yield fake


@pytest.fixture
def queue() -> Iterator[MagicMock]:
    """Stand-in for the RQ client."""
    client = MagicMock()
    with patch.object(jobs_module, "get_queue_client", return_value=client):
        yield client


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _save(
    store: RedisStore,
    *statuses: JobStatus,
    owner: str = ME,
    age_minutes: int = 0,
    filename: str = "report.pdf",
) -> tuple[Batch, list[Job]]:
    """Store a batch with one job per status, with results for completed jobs."""
    batch = Batch(
        created_by_email=owner,
        total_files=len(statuses),
        created_at=datetime.now(tz=UTC) - timedelta(minutes=age_minutes),
    )
    store.save_batch(batch)
    jobs = []
    for status in statuses:
        job = Job(
            batch_id=batch.batch_id,
            filename=filename,
            file_path="/data/uploads/x",
            file_type="application/pdf",
            file_size_bytes=1,
            routed_to=Pipeline.DOC_PROCESSING,
            status=status,
        )
        if status is JobStatus.COMPLETED:
            job.result_path = f"{job.trace_id}/01-preprocessed"
            _write(job, {"result.json": b'{"ok": true}'})
        if status is JobStatus.FAILED:
            job.error_code = "service_unavailable"
            job.error_message = "not available"
            job.completed_at = datetime.now(tz=UTC)
        store.save_job(job)
        jobs.append(job)
    store.refresh_batch_progress(batch.batch_id)
    return batch, jobs


def _write(job: Job, files: dict[str, bytes]) -> None:
    folder = jobs_module.Path(settings.result_dir) / str(job.result_path)
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (folder / name).write_bytes(content)


def _zip_names(content: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return sorted(archive.namelist())


class TestList:
    """GET /api/v1/batch"""

    def test_newest_first_with_paging(
        self, store: RedisStore, client: TestClient
    ) -> None:
        old, _ = _save(store, JobStatus.COMPLETED, age_minutes=10)
        new, _ = _save(store, JobStatus.FAILED)

        body = client.get("/api/v1/batch").json()

        assert [b["batch_id"] for b in body["batches"]] == [
            str(new.batch_id),
            str(old.batch_id),
        ]
        assert (body["total"], body["limit"], body["offset"]) == (2, 20, 0)
        assert body["batches"][0]["status"] == "failed"
        assert body["batches"][0]["failed_files"] == 1

        page = client.get("/api/v1/batch", params={"limit": 1, "offset": 1}).json()

        assert [b["batch_id"] for b in page["batches"]] == [str(old.batch_id)]
        assert page["total"] == 2

    def test_status_filter(self, store: RedisStore, client: TestClient) -> None:
        done, _ = _save(store, JobStatus.COMPLETED)
        _save(store, JobStatus.FAILED)

        body = client.get("/api/v1/batch", params={"status": "completed"}).json()

        assert [b["batch_id"] for b in body["batches"]] == [str(done.batch_id)]
        assert body["total"] == 1

    def test_only_my_batches(self, store: RedisStore, client: TestClient) -> None:
        _save(store, JobStatus.QUEUED, owner="someone@example.com")

        assert client.get("/api/v1/batch").json()["batches"] == []

    def test_expired_and_deleted_batches_drop_out(
        self, store: RedisStore, client: TestClient
    ) -> None:
        expired, _ = _save(store, JobStatus.QUEUED)
        deleted, _ = _save(store, JobStatus.QUEUED)
        store._redis.delete(f"batch:{expired.batch_id}")
        store.delete_batch(deleted.batch_id)

        assert client.get("/api/v1/batch").json()["total"] == 0
        assert store._redis.zcard(f"user_batches:{ME}") == 0

    def test_index_expires(self, store: RedisStore) -> None:
        _save(store, JobStatus.QUEUED)

        ttl = store._redis.ttl(f"user_batches:{ME}")

        assert 0 < ttl <= settings.job_retention_days * 86400

    @pytest.mark.parametrize(
        "params", [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "nope"}]
    )
    def test_bad_query(
        self, store: RedisStore, client: TestClient, params: dict[str, object]
    ) -> None:
        assert client.get("/api/v1/batch", params=params).status_code == 422


def test_a_page_on_another_origin_can_read_the_download_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cors_allowed_origins", ["https://ui.example"])

    response = TestClient(create_app()).get(
        "/health/live", headers={"Origin": "https://ui.example"}
    )

    assert "Content-Disposition" in response.headers["access-control-expose-headers"]


class TestResults:
    """Downloading what processing produced."""

    def test_single_file_is_sent_as_it_is(
        self, store: RedisStore, client: TestClient
    ) -> None:
        _, (job,) = _save(store, JobStatus.COMPLETED, filename="Zoë's report.pdf")

        response = client.get(f"/api/v1/batch/job/{job.job_id}/result")

        assert response.status_code == 200
        assert response.content == b'{"ok": true}'
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "private, no-store"
        disposition = response.headers["content-disposition"]
        assert disposition.startswith("attachment; filename*=utf-8''")
        assert "Zo%C3%AB%27s%20report-result.json" in disposition
        assert client.get(f"/api/v1/batch/job/{job.job_id}").json()["has_result"]

    def test_several_files_are_zipped_and_cleaned_up(
        self, store: RedisStore, client: TestClient, tmp_path: Path
    ) -> None:
        _, (job,) = _save(store, JobStatus.COMPLETED, filename="call.mp3")
        _write(job, {"transcript.txt": b"hi"})
        temp = tmp_path / "temp"
        temp.mkdir()

        with patch("tempfile.tempdir", str(temp)):
            response = client.get(f"/api/v1/batch/job/{job.job_id}/result")

        assert response.headers["content-type"] == "application/zip"
        assert 'filename="call-results.zip"' in response.headers["content-disposition"]
        assert _zip_names(response.content) == ["result.json", "transcript.txt"]
        assert list(temp.iterdir()) == []

    def test_batch_archive_keeps_same_names_apart(
        self, store: RedisStore, client: TestClient
    ) -> None:
        batch, _ = _save(
            store, JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.COMPLETED
        )

        response = client.get(f"/api/v1/batch/{batch.batch_id}/results")

        assert response.status_code == 200
        names = _zip_names(response.content)
        names.remove("metadata.json")
        assert len(names) == len(set(names)) == 2
        assert all(n.endswith("-report/result.json") for n in names)

    @pytest.mark.parametrize("status", [JobStatus.QUEUED, JobStatus.FAILED])
    def test_nothing_to_download(
        self, store: RedisStore, client: TestClient, status: JobStatus
    ) -> None:
        batch, (job,) = _save(store, status)

        for url in (f"job/{job.job_id}/result", f"{batch.batch_id}/results"):
            assert client.get(f"/api/v1/batch/{url}").status_code == 404
        assert not client.get(f"/api/v1/batch/job/{job.job_id}").json()["has_result"]

    def test_someone_elses_results_are_hidden(
        self, store: RedisStore, client: TestClient
    ) -> None:
        batch, (job,) = _save(store, JobStatus.COMPLETED, owner="other@example.com")

        for url in (f"job/{job.job_id}/result", f"{batch.batch_id}/results"):
            assert client.get(f"/api/v1/batch/{url}").status_code == 404

    @pytest.mark.parametrize("stored", ["../secret", "/etc", "missing/folder"])
    def test_stored_path_cannot_leave_the_result_folder(
        self, store: RedisStore, tmp_path: Path, stored: str
    ) -> None:
        (tmp_path / "secret").mkdir()
        (tmp_path / "secret" / "key").write_text("x")
        _, (job,) = _save(store, JobStatus.COMPLETED)
        job.result_path = stored

        assert result_files(job) == []

    def test_links_are_not_followed(self, store: RedisStore, tmp_path: Path) -> None:
        secret = tmp_path / "secret"
        secret.write_text("x")
        _, (job,) = _save(store, JobStatus.COMPLETED)
        folder = jobs_module.Path(settings.result_dir) / str(job.result_path)
        (folder / "link").symlink_to(secret)

        assert [p.name for p in result_files(job)] == ["result.json"]

    @pytest.mark.parametrize(
        ("name", "stem"),
        [
            ("report.pdf", "report"),
            ("../../etc/passwd", "passwd"),
            ("C:\\docs\\a b.tar.gz", "a b.tar"),
            ("\r\nx\x00y.pdf", "xy"),
            ("..", "file"),
            ("a" * 200 + ".pdf", "a" * 100),
        ],
    )
    def test_safe_stem(self, name: str, stem: str) -> None:
        assert safe_stem(name) == stem


class TestRetry:
    """POST /api/v1/batch/job/{job_id}/retry"""

    def test_queues_the_job_again(
        self, store: RedisStore, client: TestClient, queue: MagicMock
    ) -> None:
        batch, (job,) = _save(store, JobStatus.FAILED)

        response = client.post(f"/api/v1/batch/job/{job.job_id}/retry")

        assert response.status_code == 202
        body = response.json()
        assert body["status"] == "queued"
        assert body["error_code"] is None
        assert body["completed_at"] is None
        assert body["retry_count"] == 1
        assert body["trace_id"] != str(job.trace_id)
        queue.enqueue.assert_called_once()
        assert queue.enqueue.call_args.args[1] == str(job.job_id)
        updated = store.get_batch(batch.batch_id)
        assert updated is not None
        assert updated.status is BatchStatus.QUEUED
        assert updated.failed_files == 0

    def test_retried_batch_is_announced_again(
        self,
        store: RedisStore,
        client: TestClient,
        queue: MagicMock,
        event_redis: fakeredis.FakeRedis,
    ) -> None:
        batch, (job,) = _save(store, JobStatus.FAILED)
        client.post(f"/api/v1/batch/job/{job.job_id}/retry")

        with patch.object(
            jobs_module, "run_pipeline", return_value=PipelineResult("t/results")
        ):
            jobs_module.process_job_task(str(job.job_id))

        updated = store.get_batch(batch.batch_id)
        assert updated is not None
        assert updated.status is BatchStatus.COMPLETED
        history = event_redis.lrange(f"batch:{batch.batch_id}:event_history", 0, -1)
        assert any("batch_completed" in entry for entry in history)

    def test_only_one_of_two_requests_wins(self, store: RedisStore) -> None:
        _, (job,) = _save(store, JobStatus.FAILED)

        assert store.requeue_failed_job(job.job_id, uuid4())
        assert not store.requeue_failed_job(job.job_id, uuid4())

    @pytest.mark.parametrize(
        "status", [JobStatus.QUEUED, JobStatus.PROCESSING, JobStatus.COMPLETED]
    )
    def test_only_failed_jobs(
        self,
        store: RedisStore,
        client: TestClient,
        queue: MagicMock,
        status: JobStatus,
    ) -> None:
        _, (job,) = _save(store, status)

        response = client.post(f"/api/v1/batch/job/{job.job_id}/retry")

        assert response.status_code == 409
        queue.enqueue.assert_not_called()

    def test_queue_down_leaves_the_job_failed(
        self, store: RedisStore, client: TestClient, queue: MagicMock
    ) -> None:
        _, (job,) = _save(store, JobStatus.FAILED)
        queue.enqueue.side_effect = RedisConnectionError("down")

        response = client.post(f"/api/v1/batch/job/{job.job_id}/retry")

        assert response.status_code == 503
        stored = store.get_job(job.job_id)
        assert stored is not None
        assert stored.status is JobStatus.FAILED
        assert stored.error_code == "service_unavailable"

    def test_processing_turned_off(
        self,
        store: RedisStore,
        client: TestClient,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, (job,) = _save(store, JobStatus.FAILED)
        monkeypatch.setattr(settings, "enqueue_enabled", False)

        response = client.post(f"/api/v1/batch/job/{job.job_id}/retry")

        assert response.status_code == 503
        queue.enqueue.assert_not_called()

    def test_someone_elses_job(
        self, store: RedisStore, client: TestClient, queue: MagicMock
    ) -> None:
        _, (job,) = _save(store, JobStatus.FAILED, owner="other@example.com")

        assert client.post(f"/api/v1/batch/job/{job.job_id}/retry").status_code == 404
        queue.enqueue.assert_not_called()
