"""The CI gates fail when the check behind them fails.

These tests take the shell scripts out of the workflow files and run them, because a
step that swallows an exit code looks the same as one that passes.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _job(workflow: str, job: str) -> dict[str, Any]:
    path = PROJECT_ROOT / ".github/workflows" / workflow
    return yaml.safe_load(path.read_text())["jobs"][job]


def _script(workflow: str, job: str, step: str) -> str:
    return next(s["run"] for s in _job(workflow, job)["steps"] if s.get("name") == step)


def _run_step(script: str, tmp_path: Path, **environment: str) -> int:
    """Run a step's script with `uv` replaced by the fake in `tmp_path`, if any."""
    result = subprocess.run(  # noqa: S603 - the script comes from this repository
        # GitHub runs a step without a `shell` key as `bash -e`.
        ["bash", "-e", "-c", script],  # noqa: S607
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            **environment,
        },
        capture_output=True,
        check=False,
    )
    return result.returncode


def _fake_uv(tmp_path: Path, exit_code: int) -> None:
    path = tmp_path / "uv"
    path.write_text(f"#!/bin/sh\necho report\nexit {exit_code}\n")
    path.chmod(0o755)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_fips_step_records_the_checker_result(tmp_path: Path, exit_code: int) -> None:
    """The step pipes through `tee`, which must not hide a failing checker."""
    _fake_uv(tmp_path, exit_code)
    script = _script(
        "fips-compatibility.yml", "fips-check", "Run FIPS compatibility check"
    )

    _run_step(script, tmp_path, STRICT_MODE="")

    outputs = (tmp_path / "output").read_text().splitlines()
    assert f"exit_code={exit_code}" in outputs


@pytest.mark.parametrize(
    ("source", "passes"),
    [
        pytest.param("VALUE = 1\nprint(VALUE)\n", True, id="clean"),
        pytest.param("import csv\n", False, id="unused-import"),
        pytest.param("def planted():\n    pass\n", False, id="unused-function"),
        pytest.param("class Planted:\n    pass\n", False, id="unused-class"),
        pytest.param(
            "from app import router\n\n\n@router.get('/')\ndef index():\n    pass\n",
            True,
            id="route-handler",
        ),
        pytest.param(
            "class Model:\n    field: str = ''\n\n\nModel()\n", True, id="model-field"
        ),
        pytest.param("def broken(:\n", False, id="unreadable-source"),
    ],
)
def test_dead_code_step_with_the_real_vulture(
    tmp_path: Path, source: str, passes: bool
) -> None:
    """The step and the repository's vulture settings, run on a planted source file."""
    (tmp_path / "pyproject.toml").write_text(
        (PROJECT_ROOT / "pyproject.toml").read_text()
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src/sample.py").write_text(source)
    # Stands in for `uv run --no-sync vulture`.
    shim = tmp_path / "uv"
    shim.write_text(f'#!/bin/sh\nshift 3\nexec "{sys.executable}" -m vulture "$@"\n')
    shim.chmod(0o755)
    script = _script("pr-validation.yml", "dead-code", "Run vulture")

    assert (_run_step(script, tmp_path) == 0) is passes


def test_dead_code_whitelist_has_no_stale_names(tmp_path: Path) -> None:
    """A name on the list that is used again would stay hidden if it went dead.

    `init_sentry` was listed once: had the call to it been removed, the job would
    have said nothing.
    """
    config = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())["tool"]
    # Framework names, and one import that other modules happen to use as well.
    general = {"visit_*", "setUp", "tearDown", "setUpClass", "tearDownClass", "__*__"}
    listed = set(config["vulture"]["ignore_names"]) - general - {"Mapping"}
    empty = tmp_path / "vulture.toml"
    empty.write_text("[tool.vulture]\n")

    report = subprocess.run(  # noqa: S603 - fixed command, no user input
        [
            *(sys.executable, "-m", "vulture", "src", "--config", str(empty)),
            *("--min-confidence", "60", "--ignore-decorators", "@router.*,@app.*"),
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout

    unused = set(re.findall(r": unused \w+ '(\w+)'", report))
    assert listed <= unused, f"remove from ignore_names: {sorted(listed - unused)}"


@pytest.mark.parametrize(
    ("workflow", "job", "step"),
    [
        ("pr-validation.yml", "validation-summary", "Check validation results"),
        ("ci.yml", "ci-gate", "Check CI results"),
    ],
)
def test_gate_fails_when_any_needed_job_did_not_succeed(
    tmp_path: Path, workflow: str, job: str, step: str
) -> None:
    """Every job the gate waits for has to have succeeded."""
    gate = _job(workflow, job)
    environment = next(s["env"] for s in gate["steps"] if s.get("name") == step)
    results = {
        name: expression.split(".")[1] for name, expression in environment.items()
    }
    script = _script(workflow, job, step)

    assert sorted(results.values()) == sorted(gate["needs"])
    assert _run_step(script, tmp_path, **dict.fromkeys(results, "success")) == 0
    for name in results:
        for bad in ("failure", "cancelled", "skipped"):
            outcome = dict.fromkeys(results, "success") | {name: bad}
            assert _run_step(script, tmp_path, **outcome) == 1, outcome


def test_sonarcloud_is_told_to_fail_on_a_red_quality_gate() -> None:
    """Both settings; only a run on GitHub shows that the job then fails."""
    inputs = _job("sonarcloud.yml", "sonarcloud")["with"]
    properties = (PROJECT_ROOT / "sonar-project.properties").read_text()

    assert inputs["fail-on-quality-gate"] is True
    assert "sonar.qualitygate.wait=true" in properties.splitlines()


@pytest.mark.parametrize("present", [True, False])
def test_license_step_fails_without_the_license_file(
    tmp_path: Path, present: bool
) -> None:
    if present:
        (tmp_path / "LICENSES").mkdir()
        (tmp_path / "LICENSES/MIT.txt").write_text("MIT")
    script = _script("reuse.yml", "validate-licenses", "Check primary license exists")

    assert (_run_step(script, tmp_path) == 0) is present


def test_coverage_floor_applies_to_the_full_run_only() -> None:
    """CI enforces 80 percent; running one test file must not fail on coverage."""
    config = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())["tool"]
    addopts = config["pytest"]["ini_options"]["addopts"]
    ci_command = _script(
        "ci.yml", "full-tests", "Run all tests with the coverage floor"
    )

    assert "--cov-fail-under=80" in ci_command
    assert not [option for option in addopts if "fail-under" in option]
    # pytest-cov falls back to this setting, so it would fail partial runs too.
    assert "fail_under" not in config["coverage"]["report"]


def test_link_report_passes_no_flag_that_lychee_rejects() -> None:
    """The report step cannot fail the job, so a usage error goes unnoticed."""
    steps = _job("pr-validation.yml", "link-check")["steps"]
    reports = [s["with"] for s in steps if "lychee" in s.get("uses", "")]

    assert [r["fail"] for r in reports] == [True, False]
    for report in reports:
        # lychee leaves mail addresses out by default and dropped this flag.
        assert "--exclude-mail" not in report["args"]
