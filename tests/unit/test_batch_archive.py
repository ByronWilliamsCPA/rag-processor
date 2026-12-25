"""The batch archive describes itself, and large downloads are streamed."""

from __future__ import annotations

import asyncio
import io
import json
import os
import tracemalloc
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import fakeredis
import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.main import app
from rag_processor.models.batch import Batch
from rag_processor.models.job import Job, JobStatus
from rag_processor.models.job_warnings import pages_truncated
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.redis_store import RedisStore

if TYPE_CHECKING:
    from collections.abc import Iterator

OWNER = "dev@localhost"
MIB = 1024 * 1024


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RedisStore]:
    """In-memory store used by the API, with a result directory."""
    monkeypatch.setattr(settings, "result_dir", str(tmp_path))
    fake = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
    with (
        patch.object(jobs_module, "get_redis_store", return_value=fake),
        patch("rag_processor.api.batch.get_redis_store", return_value=fake),
    ):
        yield fake


def _batch(store: RedisStore, *jobs: dict[str, Any]) -> tuple[Batch, list[Job]]:
    batch = Batch(created_by_email=OWNER, total_files=len(jobs))
    store.save_batch(batch)
    saved = []
    for fields in jobs:
        files = fields.pop("files", None)
        job = Job(
            batch_id=batch.batch_id,
            file_path="/data/uploads/x",
            file_type="application/pdf",
            file_size_bytes=10,
            **fields,
        )
        if files is not None:
            job.result_path = f"{job.trace_id}/01-preprocessed"
            folder = Path(settings.result_dir) / job.result_path
            folder.mkdir(parents=True)
            for name, content in files.items():
                (folder / name).write_bytes(content)
        store.save_job(job)
        saved.append(job)
    store.refresh_batch_progress(batch.batch_id)
    return batch, saved


def test_the_archive_describes_every_file_of_the_batch(store: RedisStore) -> None:
    batch, (done, failed, waiting) = _batch(
        store,
        {
            "filename": "Zoë's report.pdf",
            "status": JobStatus.COMPLETED,
            "warnings": [pages_truncated(100, 30)],
            "files": {"result.json": b"{}"},
        },
        {
            "filename": "broken.pdf",
            "status": JobStatus.FAILED,
            "error_code": "file_rejected",
        },
        {"filename": "later.pdf", "status": JobStatus.QUEUED},
    )

    response = TestClient(app).get(f"/api/v1/batch/{batch.batch_id}/results")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
        raw = archive.read("metadata.json").decode()
    metadata = json.loads(raw)
    assert names == {"metadata.json", "001-Zoë's report/result.json"}
    assert metadata["batch_id"] == str(batch.batch_id)
    assert metadata["status"] == "processing"
    assert metadata["created_at"] == batch.created_at.isoformat()
    assert metadata["updated_at"]
    first, second, third = metadata["files"]
    assert first["name"] == "Zoë's report.pdf"
    assert first["status"] == "completed"
    assert first["trace_id"] == str(done.trace_id)
    assert first["path"] == "001-Zoë's report"
    assert first["result_files"] == ["001-Zoë's report/result.json"]
    assert [w["code"] for w in first["warnings"]] == ["pages_truncated"]
    assert (second["status"], second["error_code"]) == ("failed", "file_rejected")
    assert (second["path"], second["result_files"]) == (None, [])
    assert second["trace_id"] == str(failed.trace_id)
    assert (third["status"], third["name"]) == ("queued", waiting.filename)
    # The archive gets passed on, so it does not name the uploader.
    assert OWNER not in raw
    assert "email" not in raw


def _download(path: str) -> tuple[int, list[int]]:
    """Call the app directly and record the size of each piece of the body.

    Returns:
        tuple[int, list[int]]: Status code and the pieces' sizes.
    """
    status: list[int] = []
    pieces: list[int] = []

    async def call() -> None:
        sent = asyncio.Event()
        messages = iter([{"type": "http.request", "body": b"", "more_body": False}])

        async def receive() -> dict[str, Any]:
            message = next(messages, None)
            if message is None:
                await sent.wait()
                return {"type": "http.disconnect"}
            return message

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status.append(message["status"])
            elif message["type"] == "http.response.body":
                pieces.append(len(message.get("body", b"")))
                if not message.get("more_body", False):
                    sent.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver")],
            "client": ("127.0.0.1", 5000),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)

    asyncio.run(call())
    return status[0], pieces


@pytest.mark.parametrize("what", ["batch", "job"])
def test_a_large_download_is_streamed(store: RedisStore, what: str) -> None:
    size = 24 * MIB
    # Random, so that the archive is as large as the file.
    batch, (job,) = _batch(
        store,
        {
            "filename": "big.pdf",
            "status": JobStatus.COMPLETED,
            "files": {"result.bin": os.urandom(size)},
        },
    )
    path = (
        f"/api/v1/batch/{batch.batch_id}/results"
        if what == "batch"
        else f"/api/v1/batch/job/{job.job_id}/result"
    )
    # Load everything that is loaded once, so that it is not measured.
    _download("/health/live")

    tracemalloc.start()
    try:
        status, pieces = _download(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert status == 200
    assert sum(pieces) >= size
    assert max(pieces) <= 64 * 1024
    assert peak < size / 3, f"used {peak / MIB:.1f} MiB for a {size / MIB:.0f} MiB file"
