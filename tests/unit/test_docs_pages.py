"""The API viewers work under their own Content-Security-Policy."""

from __future__ import annotations

import base64
import hashlib
import re

import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import settings
from rag_processor.main import create_app


def _policy(header: str) -> dict[str, list[str]]:
    """Parse a CSP header into its sources by directive."""
    directives = (part.split() for part in header.split(";"))
    return {name: sources for name, *sources in directives}


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


@pytest.mark.unit
class TestDocsPolicy:
    @pytest.mark.parametrize("path", ["/docs", "/redoc"])
    def test_policy_allows_every_script_and_style_of_the_page(
        self, client: TestClient, path: str
    ) -> None:
        response = client.get(path)
        policy = _policy(response.headers["content-security-policy"])
        external = re.findall(r'<script src="([^"]+)"', response.text)
        inline = re.findall(r"<script>(.*?)</script>", response.text, re.DOTALL)
        styles = re.findall(
            r'<link[^>]*rel="stylesheet"[^>]*href="([^"]+)"', response.text
        )
        hashes = [
            f"'sha256-{base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()}'"
            for s in inline
        ]

        assert response.status_code == 200
        assert external
        assert set(external + hashes) == set(policy["script-src"])
        assert set(styles) <= set(policy["style-src"])
        assert policy["frame-ancestors"] == ["'none'"]

    def test_swagger_ui_starts_from_an_inline_script(self, client: TestClient) -> None:
        """Guards the test above: without one it would not cover the hashes."""
        assert "SwaggerUIBundle({" in client.get("/docs").text

    def test_viewers_load_the_schema_below_the_root_path(self) -> None:
        client = TestClient(create_app(), root_path="/gateway")
        assert "url: '/gateway/openapi.json'" in client.get("/docs").text
        assert 'spec-url="/gateway/openapi.json"' in client.get("/redoc").text

    @pytest.mark.parametrize("path", ["/", "/openapi.json", "/docs/other"])
    def test_other_paths_keep_the_strict_policy(
        self, client: TestClient, path: str
    ) -> None:
        policy = _policy(client.get(path).headers["content-security-policy"])
        assert policy["script-src"] == ["'self'"]


@pytest.mark.unit
class TestDocsDisabled:
    @pytest.fixture(autouse=True)
    def docs_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "docs_enabled", False)

    @pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
    def test_paths_do_not_exist(self, client: TestClient, path: str) -> None:
        assert client.get(path).status_code == 404

    def test_root_does_not_advertise_them(self, client: TestClient) -> None:
        assert set(client.get("/").json()) == {"name", "version"}
