"""An oversized upload is refused before the gateway has received it.

The application is called directly, so that the tests see how much of the body
was asked for.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rag_processor.core.config import settings
from rag_processor.main import create_app
from rag_processor.middleware.upload_limit import FORM_OVERHEAD_BYTES

if TYPE_CHECKING:
    from fastapi import FastAPI

ORIGIN = "https://ui.example"
CHUNK = 64 * 1024
MIB = 1024 * 1024
BOUNDARY = "boundary-0123456789"
_HEAD = (
    f"--{BOUNDARY}\r\n"
    'Content-Disposition: form-data; name="files"; filename="notes.txt"\r\n'
    "Content-Type: text/plain\r\n\r\n"
).encode()
_TAIL = f"\r\n--{BOUNDARY}--\r\n".encode()


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """An application that accepts 1 MB per upload and queues nothing."""
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "max_upload_total_mb", 1)
    monkeypatch.setattr(settings, "enqueue_enabled", False)
    monkeypatch.setattr(settings, "rate_limiting_enabled", False)
    monkeypatch.setattr(settings, "cors_allowed_origins", [ORIGIN])
    return create_app()


class Upload:
    """One upload of a text file, sent in pieces."""

    def __init__(self, app: FastAPI, size: int, *, declare_length: bool) -> None:
        pieces = [_HEAD]
        pieces += [b"a" * CHUNK] * (size // CHUNK)
        pieces += [b"a" * (size % CHUNK), _TAIL]
        self.pieces_total = len(pieces)
        self.pieces_read = 0
        self.status = 0
        self.headers: dict[str, str] = {}
        body = bytearray()
        remaining = iter(pieces)
        headers = [
            (b"host", b"testserver"),
            (b"origin", ORIGIN.encode()),
            (b"content-type", f"multipart/form-data; boundary={BOUNDARY}".encode()),
        ]
        if declare_length:
            length = sum(len(piece) for piece in pieces)
            headers.append((b"content-length", str(length).encode()))
        else:
            headers.append((b"transfer-encoding", b"chunked"))

        async def receive() -> dict[str, Any]:
            piece = next(remaining, None)
            if piece is None:
                return {"type": "http.disconnect"}
            self.pieces_read += 1
            more = self.pieces_read < self.pieces_total
            return {"type": "http.request", "body": piece, "more_body": more}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                self.status = message["status"]
                self.headers = {
                    k.decode(): v.decode() for k, v in message.get("headers", [])
                }
            else:
                body.extend(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/ingest",
            "raw_path": b"/api/v1/ingest",
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 5000),
            "server": ("testserver", 80),
        }
        asyncio.run(app(scope, receive, send))
        self.body = json.loads(bytes(body))


def _assert_refused(upload: Upload) -> None:
    assert upload.status == 413
    assert upload.body == {
        "detail": {
            "message": "Upload is too large",
            "errors": ["Upload exceeds the maximum total size of 1MB"],
        }
    }
    # A browser can only show the reason if CORS lets it read the answer
    assert upload.headers["access-control-allow-origin"] == ORIGIN
    assert upload.headers["x-content-type-options"] == "nosniff"
    assert upload.headers["x-correlation-id"]


def test_a_declared_length_over_the_limit_is_refused_unread(app: FastAPI) -> None:
    upload = Upload(app, 20 * MIB, declare_length=True)

    _assert_refused(upload)
    assert upload.pieces_read == 0


def test_an_undeclared_body_is_read_no_further_than_the_limit(app: FastAPI) -> None:
    upload = Upload(app, 20 * MIB, declare_length=False)

    _assert_refused(upload)
    limit = 1 * MIB + FORM_OVERHEAD_BYTES
    assert upload.pieces_read <= limit // CHUNK + 2 < upload.pieces_total
    assert not Path(settings.upload_dir).exists()


@pytest.mark.parametrize("declare_length", [True, False])
def test_an_upload_within_the_limit_is_accepted(
    app: FastAPI, declare_length: bool
) -> None:
    upload = Upload(app, MIB // 2, declare_length=declare_length)

    assert upload.status == 201, upload.body
    assert [job["filename"] for job in upload.body["jobs"]] == ["notes.txt"]
    assert upload.pieces_read == upload.pieces_total


def test_files_just_over_the_limit_are_refused_by_the_endpoint(app: FastAPI) -> None:
    # Within what is allowed for the form around the files
    upload = Upload(app, MIB + 1, declare_length=True)

    _assert_refused(upload)
    assert upload.pieces_read == upload.pieces_total


def test_the_length_is_checked_for_a_signed_in_user_only(app: FastAPI) -> None:
    with patch.object(settings, "cloudflare_enabled", new=True):
        upload = Upload(app, 20 * MIB, declare_length=True)

    assert upload.status == 401
    assert upload.pieces_read == 0
