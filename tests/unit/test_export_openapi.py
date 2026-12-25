"""The committed OpenAPI document must describe the API the code serves."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rag_processor.auth.cloudflare import CloudflareAuthMiddleware
from scripts import export_openapi

COMMITTED = export_openapi.OUTPUT_PATH


def test_committed_document_is_current(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a route or model changed without re-running the export."""
    exit_code = export_openapi.main(["--check"])

    assert exit_code == 0, capsys.readouterr().out


def test_check_reports_drift_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stale document gives exit code 1 and a diff, and is left as it was."""
    stale = tmp_path / "openapi.json"
    document = json.loads(COMMITTED.read_text())
    del document["paths"]["/api/v1/user/me"]
    document["info"]["title"] = "Old title"
    stale.write_text(json.dumps(document, indent=2) + "\n")
    before = stale.read_text()
    monkeypatch.setattr(export_openapi, "OUTPUT_PATH", stale)

    assert export_openapi.main(["--check"]) == 1

    output = capsys.readouterr().out
    assert '-    "title": "Old title",' in output
    assert '+    "/api/v1/user/me": {' in output
    assert "scripts/export_openapi.py" in output
    assert stale.read_text() == before


def test_check_fails_when_the_document_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No document at all is drift, not a crash and not a pass."""
    monkeypatch.setattr(export_openapi, "OUTPUT_PATH", tmp_path / "openapi.json")

    assert export_openapi.main(["--check"]) == 1


def test_export_writes_what_check_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exporting and then checking agree with each other."""
    monkeypatch.setattr(export_openapi, "OUTPUT_PATH", tmp_path / "api/openapi.json")

    assert export_openapi.main([]) == 0
    assert export_openapi.main(["--check"]) == 0


def test_public_operations_follow_the_auth_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The document asks for a token exactly where the middleware does."""
    paths = export_openapi.build_schema()["paths"]
    assert paths["/"]["get"]["security"] == [{"CloudflareAccessJwt": []}]
    assert paths["/health/live"]["get"]["security"] == []

    monkeypatch.setattr(
        CloudflareAuthMiddleware, "_is_public_path", lambda _self, path: path == "/"
    )
    paths = export_openapi.build_schema()["paths"]
    assert paths["/"]["get"]["security"] == []
    assert paths["/health/live"]["get"]["security"] == [{"CloudflareAccessJwt": []}]
