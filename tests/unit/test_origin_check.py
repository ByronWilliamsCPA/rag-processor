"""Writes are accepted only from the gateway's own origin and the CORS origins."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.main import create_app
from rag_processor.middleware import is_origin_allowed

if TYPE_CHECKING:
    from httpx import Response

LISTED = "http://ui.example:3000"


@pytest.mark.unit
class TestRule:
    @pytest.mark.parametrize(
        ("origin", "host"),
        [
            (None, "rag.example.com"),
            (None, None),
            ("https://rag.example.com", "rag.example.com"),
            ("http://localhost:3000", "localhost:3000"),
            ("https://rag.example.com", "RAG.example.com"),
            ("https://rag.example.com", "rag.example.com:443"),
            ("http://rag.example.com", "rag.example.com:80"),
            ("http://[::1]:8000", "[::1]:8000"),
            (LISTED, "api.internal:8000"),
            (LISTED, None),
        ],
    )
    def test_allowed(self, origin: str | None, host: str | None) -> None:
        assert is_origin_allowed(origin, host, [LISTED])

    @pytest.mark.parametrize(
        ("origin", "host"),
        [
            ("https://evil.example", "rag.example.com"),
            ("https://rag.example.com.evil.example", "rag.example.com"),
            ("https://rag.example.com@evil.example", "rag.example.com"),
            ("http://localhost:3000", "localhost:8000"),
            ("http://localhost", "localhost:3000"),
            ("https://rag.example.com", "rag.example.com:80"),
            ("http://ui.example:3001", "api.internal:8000"),
            ("https://rag.example.com", None),
            ("null", "rag.example.com"),
            ("", "rag.example.com"),
            ("rag.example.com", "rag.example.com"),
            ("file://rag.example.com", "rag.example.com"),
            ("http://[", "rag.example.com"),
        ],
    )
    def test_refused(self, origin: str, host: str | None) -> None:
        assert not is_origin_allowed(origin, host, [LISTED])


@pytest.mark.unit
class TestMiddleware:
    @pytest.fixture
    def client(self, monkeypatch: pytest.MonkeyPatch) -> TestClient:
        monkeypatch.setattr(settings, "cors_allowed_origins", [LISTED])
        monkeypatch.setattr(settings, "rate_limiting_enabled", False)
        return TestClient(create_app(), base_url="http://rag.example.com")

    def send(self, client: TestClient, method: str, origin: str | None) -> Response:
        """Send to a path without a route: 404 means the check let it through."""
        headers = {} if origin is None else {"Origin": origin}
        return client.request(method, "/api/v1/nothing", headers=headers)

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_writes_from_a_foreign_origin_are_refused(
        self, client: TestClient, method: str
    ) -> None:
        response = self.send(client, method, "https://evil.example")
        assert response.status_code == 403
        assert response.json() == {"detail": "Cross-origin request refused"}
        assert response.headers["x-correlation-id"]
        assert response.headers["x-content-type-options"] == "nosniff"

    @pytest.mark.parametrize("origin", [None, "http://rag.example.com", LISTED])
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_writes_from_accepted_origins_pass(
        self, client: TestClient, method: str, origin: str | None
    ) -> None:
        assert self.send(client, method, origin).status_code == 404

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_reads_are_left_to_cors(self, client: TestClient, method: str) -> None:
        response = self.send(client, method, "https://evil.example")
        assert response.status_code == 404
        assert "access-control-allow-origin" not in response.headers

    def test_an_upload_from_a_foreign_page_is_never_processed(
        self, monkeypatch: pytest.MonkeyPatch, client: TestClient
    ) -> None:
        """A multipart post needs no preflight, so CORS alone would let it in."""
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        response = client.post(
            "/api/v1/ingest",
            files={"files": ("a.txt", b"text", "text/plain")},
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403
