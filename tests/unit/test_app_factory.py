"""Unit tests for the application factory ``create_app`` and its settings."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_processor.core.config import Settings, settings
from rag_processor.core.exceptions import ConfigurationError
from rag_processor.main import create_app


@pytest.mark.unit
class TestTrustedProxyWiring:
    """The factory forwards the proxy settings to the rate limiter."""

    def statuses(self, client_ips: list[str]) -> list[int]:
        """Request once per forwarded client IP, all through one proxy."""
        client = TestClient(create_app(), client=("172.25.0.3", 40000))
        return [
            client.get("/", headers={"X-Client": ip}).status_code for ip in client_ips
        ]

    @pytest.fixture(autouse=True)
    def one_request_per_minute(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "rate_limiting_enabled", True)
        monkeypatch.setattr(settings, "rate_limit_rpm", 1)
        monkeypatch.setattr(settings, "rate_limit_client_ip_header", "X-Client")

    def test_users_behind_a_trusted_proxy_get_separate_buckets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trusted = Settings(rate_limit_trusted_proxies=["172.25.0.0/16"])
        monkeypatch.setattr(
            settings, "rate_limit_trusted_proxies", trusted.rate_limit_trusted_proxies
        )
        assert self.statuses(["9.9.9.9", "8.8.8.8", "9.9.9.9"]) == [200, 200, 429]

    def test_no_proxy_is_trusted_by_default(self) -> None:
        assert Settings().rate_limit_trusted_proxies == []
        assert self.statuses(["9.9.9.9", "8.8.8.8"]) == [200, 429]


@pytest.mark.unit
class TestStartupValidation:
    """Unusable or unsafe authentication settings stop the app from starting."""

    @pytest.fixture(autouse=True)
    def complete_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Start from settings that are valid in production."""
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(settings, "cloudflare_enabled", True)
        monkeypatch.setattr(
            settings, "cloudflare_team_domain", "myteam.cloudflareaccess.com"
        )
        monkeypatch.setattr(settings, "cloudflare_audience_tag", "aud-tag")

    def start(self) -> int:
        """Run the lifespan and one request."""
        with TestClient(create_app()) as client:
            return client.get("/health/live").status_code

    def test_complete_settings_start(self) -> None:
        assert self.start() == 200

    @pytest.mark.parametrize(
        "team_domain",
        [
            "",
            "myteam",
            "https://myteam.cloudflareaccess.com",
            "myteam.cloudflareaccess.com/",
        ],
    )
    def test_unusable_team_domain(
        self, monkeypatch: pytest.MonkeyPatch, team_domain: str
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_team_domain", team_domain)
        with pytest.raises(ConfigurationError, match="CLOUDFLARE_TEAM_DOMAIN"):
            self.start()

    @pytest.mark.parametrize("audience", ["", "  "])
    def test_missing_audience(
        self, monkeypatch: pytest.MonkeyPatch, audience: str
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_audience_tag", audience)
        with pytest.raises(ConfigurationError, match="CLOUDFLARE_AUDIENCE_TAG"):
            self.start()

    def test_all_problems_are_reported_at_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_team_domain", "")
        monkeypatch.setattr(settings, "cloudflare_audience_tag", "")
        with pytest.raises(ConfigurationError, match=r"TEAM_DOMAIN.*AUDIENCE_TAG"):
            self.start()

    def test_no_authentication_in_production(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        with pytest.raises(ConfigurationError, match="CLOUDFLARE_ENABLED=false"):
            self.start()

    def test_no_authentication_in_development(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "development")
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        monkeypatch.setattr(settings, "cloudflare_team_domain", "")
        assert self.start() == 200

    def test_the_replaced_proxy_setting_is_not_ignored_silently(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("RAG_PROCESSOR_RATE_LIMIT_TRUST_PROXY", "true")
        assert self.start() == 200
        assert "RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES" in caplog.text

    def test_importing_the_app_needs_no_configuration(self, tmp_path: Path) -> None:
        """Tools such as the OpenAPI export import the app without starting it."""
        result = subprocess.run(
            [sys.executable, "-c", "import rag_processor.main"],
            env={"PATH": "/usr/bin", "RAG_PROCESSOR_ENVIRONMENT": "production"},
            # An empty folder: the settings also read .env from the working folder.
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
