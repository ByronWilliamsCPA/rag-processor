"""The middleware stack as the application assembles it.

Every response must carry the CORS, correlation and security headers, including
the ones that a middleware creates itself. The rest of the suite runs with
authentication and rate limiting off, so these tests build their own app.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.main import create_app

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import Response

ORIGIN = "http://ui.example"
OTHER_ORIGIN = "http://evil.example"


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """An app with authentication and rate limiting on, as in production."""
    monkeypatch.setattr(settings, "cloudflare_enabled", True)
    monkeypatch.setattr(settings, "rate_limiting_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_rpm", 3)
    monkeypatch.setattr(settings, "cors_allowed_origins", [ORIGIN])
    return create_app()


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def assert_readable_and_traceable(response: Response) -> None:
    """Check the headers that a browser UI and an operator depend on."""
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["x-correlation-id"] == "trace-me"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in response.headers["content-security-policy"]


HEADERS = {"Origin": ORIGIN, "X-Correlation-ID": "trace-me"}


@pytest.mark.unit
class TestEveryResponseCarriesTheHeaders:
    def test_success(self, client: TestClient) -> None:
        response = client.get("/health/live", headers=HEADERS)
        assert response.status_code == 200
        assert_readable_and_traceable(response)

    def test_unauthenticated(self, client: TestClient) -> None:
        response = client.get("/api/v1/user/me", headers=HEADERS)
        assert response.status_code == 401
        assert_readable_and_traceable(response)

    def test_rate_limited(self, client: TestClient) -> None:
        statuses = [
            client.get("/api/v1/user/me", headers=HEADERS).status_code for _ in range(3)
        ]
        response = client.get("/api/v1/user/me", headers=HEADERS)
        assert statuses == [401, 401, 401]
        assert response.status_code == 429
        assert_readable_and_traceable(response)

    def test_ssrf_rejection(self, client: TestClient) -> None:
        response = client.get("/health/live?url=http://localhost/x", headers=HEADERS)
        assert response.status_code == 400
        assert_readable_and_traceable(response)

    def test_unhandled_exception(
        self, monkeypatch: pytest.MonkeyPatch, app: FastAPI, client: TestClient
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_enabled", False)

        @app.get("/boom")
        async def boom() -> None:
            msg = "secret database password"
            raise RuntimeError(msg)

        response = client.get("/boom", headers=HEADERS)

        assert response.status_code == 500
        assert_readable_and_traceable(response)
        assert response.json() == {
            "error": "InternalServerError",
            "message": "Internal server error",
        }

    def test_a_ui_on_another_origin_may_read_these_headers(
        self, client: TestClient
    ) -> None:
        response = client.get("/health/live", headers=HEADERS)
        exposed = response.headers["access-control-expose-headers"].split(", ")
        assert set(exposed) == {
            "Content-Disposition",
            "X-Correlation-ID",
            "X-Request-ID",
            "X-Trace-ID",
            "X-Span-ID",
        }

    def test_disallowed_origin_gets_no_cors_headers(self, client: TestClient) -> None:
        response = client.get("/api/v1/user/me", headers={"Origin": OTHER_ORIGIN})
        assert response.status_code == 401
        assert "access-control-allow-origin" not in response.headers


@pytest.mark.unit
class TestUnhandledException:
    def test_exception_still_reaches_the_server_with_the_correlation_id(
        self, monkeypatch: pytest.MonkeyPatch, app: FastAPI
    ) -> None:
        """The server logs the traceback, so the client's ID must be on it."""
        monkeypatch.setattr(settings, "cloudflare_enabled", False)

        @app.get("/boom")
        async def boom() -> None:
            msg = "broken"
            raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="broken") as raised:
            TestClient(app).get("/boom", headers=HEADERS)

        assert raised.value.__notes__ == ["correlation_id: trace-me"]


@pytest.mark.unit
class TestPreflight:
    def preflight(self, client: TestClient, origin: str) -> Response:
        """What a browser sends before a cross-origin upload; never a token."""
        return client.options(
            "/api/v1/ingest",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    def test_allowed_origin_needs_no_token(self, client: TestClient) -> None:
        response = self.preflight(client, ORIGIN)
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == ORIGIN
        assert "POST" in response.headers["access-control-allow-methods"]
        assert response.headers["x-correlation-id"]

    def test_disallowed_origin_is_refused(self, client: TestClient) -> None:
        response = self.preflight(client, OTHER_ORIGIN)
        assert response.status_code == 400
        assert "access-control-allow-origin" not in response.headers

    def test_preflights_do_not_use_up_the_rate_limit(self, client: TestClient) -> None:
        for _ in range(5):
            assert self.preflight(client, ORIGIN).status_code == 200
        assert client.get("/api/v1/user/me").status_code == 401
