"""The settings that docker-compose.prod.yml gives the API do what they claim."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from rag_processor.core.config import Settings, settings
from rag_processor.main import create_app, validate_auth_settings

_COMPOSE = Path(__file__).parents[2] / "docker-compose.prod.yml"

# What the operator has to provide.
_REQUIRED = {
    "REDIS_PASSWORD": "secret",
    "CLOUDFLARE_TEAM_DOMAIN": "myteam.cloudflareaccess.com",
    "CLOUDFLARE_AUDIENCE_TAG": "aud",
}


class _ComposeLoader(yaml.SafeLoader):
    """Reads the !reset and !override tags of Compose as ordinary values."""


def _ignore_tag(loader: _ComposeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return None


_ComposeLoader.add_multi_constructor("!", _ignore_tag)


def _interpolate(value: str) -> str:
    """Resolve ${NAME:-default} and ${NAME:?message} as Compose would."""

    def resolve(match: re.Match[str]) -> str:
        name, operator, rest = match.groups()
        return _REQUIRED.get(name, rest if operator == "-" else "")

    return re.sub(r"\$\{(\w+):([-?])([^}]*)\}", resolve, value)


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The API's settings as the production stack sets them, applied to the app."""
    # #ASSUME: Security: _ComposeLoader is a SafeLoader, so no objects are built.
    # #VERIFY: it only adds a constructor that returns lists, dicts and None.
    compose: dict[str, Any] = yaml.load(
        _COMPOSE.read_text(encoding="utf-8"),
        Loader=_ComposeLoader,  # noqa: S506
    )
    for name, value in compose["services"]["app"]["environment"].items():
        monkeypatch.setenv(name, _interpolate(str(value)))
    configured = Settings()
    for name in Settings.model_fields:
        monkeypatch.setattr(settings, name, getattr(configured, name))
    return configured


@pytest.mark.unit
@pytest.mark.parametrize("service", ["app", "worker", "worker-priority"])
def test_error_reports_are_filed_as_production(service: str) -> None:
    """Sentry's environment defaults to this setting, in workers too."""
    compose: dict[str, Any] = yaml.load(
        _COMPOSE.read_text(encoding="utf-8"),
        Loader=_ComposeLoader,  # noqa: S506
    )

    environment = compose["services"][service]["environment"]

    assert environment["RAG_PROCESSOR_ENVIRONMENT"] == "production"


@pytest.mark.unit
class TestProductionStack:
    def test_authentication_is_accepted_and_docs_are_off(
        self, production: Settings
    ) -> None:
        validate_auth_settings()
        assert production.environment == "production"
        assert production.cloudflare_enabled
        client = TestClient(create_app())
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404

    def test_users_behind_the_tunnel_have_their_own_rate_limit(
        self, monkeypatch: pytest.MonkeyPatch, production: Settings
    ) -> None:
        """Browser, Cloudflare, cloudflared, nginx, app: nginx appends its peer."""
        monkeypatch.setattr(settings, "rate_limiting_enabled", True)
        monkeypatch.setattr(settings, "rate_limit_rpm", 1)
        nginx = TestClient(create_app(), client=("172.18.0.5", 40000))

        def status(forwarded_for: str) -> int:
            headers = {"X-Forwarded-For": f"{forwarded_for}, 172.18.0.2"}
            return nginx.get("/", headers=headers).status_code

        first = status("198.51.100.1")
        assert first != 429
        assert status("198.51.100.2") == first
        assert status("198.51.100.1") == 429
        # What the client wrote itself is left of what Cloudflare appended.
        assert status("203.0.113.9, 198.51.100.2") == 429
