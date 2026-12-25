"""The documentation front matter check, as the pre-commit hook runs it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VALIDATOR = PROJECT_ROOT / "tools/validate_front_matter.py"

PAGE = """---
title: "Page"
schema_type: common
status: published
owner: core-maintainer
purpose: "A page."
tags:
  - {tag}
---

Text.
"""


def _validate(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed command, no user input
        [sys.executable, str(VALIDATOR), *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _docs(tmp_path: Path) -> Path:
    """Create a docs tree that uses this repository's allow-lists."""
    docs = tmp_path / "docs"
    (docs / "_data").mkdir(parents=True)
    for name in ("tags.yml", "owners.yml"):
        content = (PROJECT_ROOT / "docs/_data" / name).read_text()
        (docs / "_data" / name).write_text(content)
    return docs


def test_docs_tree_passes() -> None:
    """The hook checks every page when one changes, so the whole tree must pass."""
    result = _validate(PROJECT_ROOT, "docs")

    assert result.returncode == 0, result.stdout


def test_only_the_shared_page_is_excluded(tmp_path: Path) -> None:
    """The excluded file is skipped by path; the same content elsewhere fails."""
    docs = _docs(tmp_path)
    shared = "docs/architecture/pipeline-level-0.md"
    content = (PROJECT_ROOT / shared).read_text()
    (docs / "architecture").mkdir()
    (tmp_path / shared).write_text(content)

    assert _validate(tmp_path, "docs", "--fix").returncode == 0
    assert (tmp_path / shared).read_text() == content

    (docs / "pipeline-level-0.md").write_text(content)
    result = _validate(tmp_path, "docs")
    assert result.returncode == 1
    assert "docs/pipeline-level-0.md: ISSUES" in result.stdout


def test_diagram_level_tags_are_valid_and_survive_autofix(tmp_path: Path) -> None:
    """`level-0` is accepted and kept; other hyphenated tags are still normalized."""
    docs = _docs(tmp_path)
    level = docs / "level.md"
    level.write_text(PAGE.format(tag="level-0"))
    hyphenated = docs / "hyphenated.md"
    hyphenated.write_text(PAGE.format(tag="code-quality"))

    assert _validate(tmp_path, "docs").returncode == 1

    assert _validate(tmp_path, "docs", "--fix").returncode == 0
    assert level.read_text() == PAGE.format(tag="level-0")
    assert "code_quality" in hyphenated.read_text()
