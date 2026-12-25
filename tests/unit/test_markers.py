"""Tests are selectable by tier without a hand-written marker on each of them."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("tier", "collected"),
    [
        ("unit", "tests/unit/test_time_utils.py"),
        ("integration", "tests/integration/test_gateway.py"),
    ],
)
def test_marker_selects_the_directory(tier: str, collected: str) -> None:
    """`-m unit` and `-m integration` select by directory.

    Neither file marks its tests by hand.
    """
    result = subprocess.run(  # noqa: S603 - fixed command, no user input
        [
            *(sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-cov"),
            *("-m", tier),
            "tests/unit/test_time_utils.py",
            "tests/integration/test_gateway.py",
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    files = {line.split("::")[0] for line in result.stdout.splitlines() if "::" in line}
    assert files == {collected}
