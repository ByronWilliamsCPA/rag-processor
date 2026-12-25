"""Qlty is only mentioned for what its configuration lets it do."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _hook_command(hook_id: str) -> list[str]:
    """Return a local pre-commit hook's command, split as pre-commit splits it."""
    config = yaml.safe_load((PROJECT_ROOT / ".pre-commit-config.yaml").read_text())
    hooks = [hook for repo in config["repos"] for hook in repo["hooks"]]
    return shlex.split(next(h["entry"] for h in hooks if h["id"] == hook_id))


def _run_hook(hook_id: str, path: Path) -> subprocess.CompletedProcess[str]:
    """Run a hook with only what is in `path` on PATH, plus bash itself."""
    bash = shutil.which("bash")
    assert bash
    command = _hook_command(hook_id)
    assert command[0] == "bash"
    return subprocess.run(  # noqa: S603 - the command comes from this repository
        [bash, *command[1:]],
        env={"PATH": str(path)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("hook_id", ["qlty-check", "qlty-full"])
def test_hook_fails_when_qlty_fails(hook_id: str, tmp_path: Path) -> None:
    """A finding or a usage error must not be reported as "not installed"."""
    fake = tmp_path / "qlty"
    fake.write_text("#!/bin/sh\nexit 99\n")
    fake.chmod(0o755)

    result = _run_hook(hook_id, tmp_path)

    assert result.returncode == 99
    assert "not installed" not in result.stdout


@pytest.mark.parametrize("hook_id", ["qlty-check", "qlty-full"])
def test_hook_is_skipped_without_qlty(hook_id: str, tmp_path: Path) -> None:
    """Qlty is optional for a local push."""
    result = _run_hook(hook_id, tmp_path)

    assert result.returncode == 0
    assert "not installed" in result.stdout


@pytest.mark.parametrize("document", ["README.md", "CONTRIBUTING.md"])
def test_documents_do_not_offer_qlty_as_the_linter(document: str) -> None:
    """Without a `[[plugin]]` entry `qlty check` and `qlty fmt` do nothing."""
    config = tomllib.loads((PROJECT_ROOT / ".qlty/qlty.toml").read_text())
    if config.get("plugin"):
        pytest.fail("qlty runs linters now: document them and drop this test")

    text = (PROJECT_ROOT / document).read_text()

    assert not re.findall(r"^\s*qlty (?:check|fmt)\b.*$", text, re.MULTILINE)
