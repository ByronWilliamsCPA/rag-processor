"""The version the application reports, and where it comes from."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path

from packaging.version import Version

import rag_processor

ROOT = Path(__file__).resolve().parents[2]

# Asks the running application, the way an operator would.
_PROBE = """
import json
from fastapi.testclient import TestClient
from rag_processor.core.sentry import __version__ as sentry_release
from rag_processor.main import app

client = TestClient(app)
print(json.dumps({
    "openapi": app.version,
    "root": client.get("/").json()["version"],
    "health": client.get("/health/live").json()["version"],
    "sentry": sentry_release,
}))
"""


def _reported_versions(override: str | None) -> dict[str, str]:
    """Start the application in a fresh interpreter and collect its versions."""
    env = {
        **os.environ,
        "RAG_PROCESSOR_CLOUDFLARE_ENABLED": "false",
        "RAG_PROCESSOR_RATE_LIMITING_ENABLED": "false",
    }
    env.pop("RAG_PROCESSOR_VERSION", None)
    if override is not None:
        env["RAG_PROCESSOR_VERSION"] = override
    completed = subprocess.run(  # noqa: S603 - fixed command
        [sys.executable, "-c", _PROBE],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return json.loads(completed.stdout.splitlines()[-1])


def _project_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


class TestReportedVersion:
    def test_every_surface_reports_the_version_the_image_was_given(self) -> None:
        # git describe and tag names carry a leading "v".
        reported = _reported_versions("v7.8.9")

        assert reported == dict.fromkeys(
            ("openapi", "root", "health", "sentry"), "7.8.9"
        )

    def test_without_an_override_the_package_metadata_is_reported(self) -> None:
        # An empty value is what an image built without the argument carries.
        reported = _reported_versions("")

        assert set(reported.values()) == {installed_version("rag-processor")}

    def test_a_source_tree_that_is_not_installed_says_so(self, monkeypatch) -> None:
        def missing(_name: str) -> str:
            raise PackageNotFoundError

        monkeypatch.delenv("RAG_PROCESSOR_VERSION", raising=False)
        monkeypatch.setattr(rag_processor, "version", missing)

        assert rag_processor._resolve_version() == "0.0.0+unknown"


class TestCommittedFiles:
    def test_the_repository_version_does_not_claim_to_be_a_release(self) -> None:
        # Nothing updates it after a release, so a release number here would be
        # reported by every build that is not given one.
        assert Version(_project_version()).is_devrelease

    def test_the_openapi_document_does_not_depend_on_the_release(self) -> None:
        document = json.loads(
            (ROOT / "docs" / "api" / "openapi.json").read_text(encoding="utf-8")
        )

        assert document["info"]["version"] == _project_version()
        health = document["components"]["schemas"]["HealthStatus"]
        assert "default" not in health["properties"]["version"]

    def test_the_image_build_argument_reaches_the_application(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

        assert re.search(r'^ARG APP_VERSION=""$', dockerfile, re.MULTILINE)
        assert 'ENV RAG_PROCESSOR_VERSION="${APP_VERSION}"' in dockerfile
        # The web service and the worker are built from the same Dockerfile.
        assert compose.count("APP_VERSION: ${APP_VERSION:-}") == 2
