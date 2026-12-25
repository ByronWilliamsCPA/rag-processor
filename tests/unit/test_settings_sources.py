"""Where settings come from, and whether the documented names are real."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from rag_processor.core.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PREFIX = "RAG_PROCESSOR_"

# A trailing underscore or `*` is prose about a family of names, not a variable.
_VARIABLE = re.compile(rf"\b{PREFIX}[A-Z0-9_]*[A-Z0-9]\b")

_PRINT_SETTINGS = """
import json
from rag_processor.core.config import settings
print(json.dumps([settings.log_level, settings.redis_port]))
"""


def _read_settings(cwd: Path, **environment: str) -> list[object]:
    """Load the settings the way the service does: a new process started in `cwd`."""
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(PREFIX)}
    result = subprocess.run(  # noqa: S603 - fixed command, no user input
        [sys.executable, "-c", _PRINT_SETTINGS],
        cwd=cwd,
        env={**inherited, **environment, "PYTHONPATH": str(PROJECT_ROOT / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_env_file_is_read_and_environment_wins(tmp_path: Path) -> None:
    """A .env file supplies values; a real environment variable overrides it.

    Names without the prefix belong to Docker Compose and must be ignored.
    """
    (tmp_path / ".env").write_text(
        "RAG_PROCESSOR_LOG_LEVEL=DEBUG\nRAG_PROCESSOR_REDIS_PORT=6400\nREDIS_PORT=1\n"
    )

    assert _read_settings(tmp_path, RAG_PROCESSOR_REDIS_PORT="6401") == ["DEBUG", 6401]


def test_suite_ignores_a_local_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings built inside the test suite never read a developer's .env file."""
    (tmp_path / ".env").write_text("RAG_PROCESSOR_REDIS_PORT=6400\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RAG_PROCESSOR_REDIS_PORT", raising=False)

    assert Settings().redis_port == Settings.model_fields["redis_port"].default


def test_child_processes_of_the_suite_ignore_a_local_env_file(tmp_path: Path) -> None:
    """A child inherits the environment, not what conftest.py changed in memory.

    The PDF probe runs in such a child, so an invalid value in a developer's .env
    file would fail every test that reads a PDF.
    """
    (tmp_path / ".env").write_text("RAG_PROCESSOR_REDIS_PORT=not-a-port\n")
    environment = {
        k: v for k, v in os.environ.items() if k != "RAG_PROCESSOR_REDIS_PORT"
    }

    result = subprocess.run(  # noqa: S603 - fixed command, no user input
        [sys.executable, "-c", _PRINT_SETTINGS],
        cwd=tmp_path,
        env={**environment, "PYTHONPATH": str(PROJECT_ROOT / "src")},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    default = Settings.model_fields["redis_port"].default
    assert json.loads(result.stdout)[1] == default


@pytest.mark.parametrize(("env_file", "port"), [("other.env", 6500), ("", 6379)])
def test_env_file_can_be_named_or_switched_off(
    tmp_path: Path, env_file: str, port: int
) -> None:
    """RAG_PROCESSOR_ENV_FILE replaces `.env`; empty reads no file."""
    (tmp_path / ".env").write_text("RAG_PROCESSOR_REDIS_PORT=6400\n")
    (tmp_path / "other.env").write_text("RAG_PROCESSOR_REDIS_PORT=6500\n")

    settings = _read_settings(tmp_path, RAG_PROCESSOR_ENV_FILE=env_file)

    assert settings[1] == port


@pytest.mark.parametrize(
    "source",
    [
        ".env.example",
        "docker-compose.yml",
        "docker-compose.prod.yml",
        "docs/guides/configuration.md",
    ],
)
def test_documented_variables_are_settings_fields(source: str) -> None:
    """Settings ignores unknown names, so a typo here would silently do nothing."""
    names = set(_VARIABLE.findall((PROJECT_ROOT / source).read_text()))
    fields = {f"{PREFIX}{name.upper()}" for name in Settings.model_fields}
    # Read by core/config.py itself, to find the file the fields come from.
    fields.add(f"{PREFIX}ENV_FILE")

    assert names, f"{source} documents no {PREFIX}* variable"
    assert names <= fields, f"not settings fields: {sorted(names - fields)}"
