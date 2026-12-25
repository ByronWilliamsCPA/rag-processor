"""Tests for the workflows that run around a release.

The shell steps are read from the workflow files and run with a stand-in for the
``gh`` command that answers from a table of API responses.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
REPO = "repos/owner/project"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="the workflow steps need bash and jq, as on the GitHub runners",
)

_FAKE_GH = """#!{python}
import json, os, subprocess, sys

arguments = iter(sys.argv[2:])
path, expression = None, None
for argument in arguments:
    if argument == "--jq":
        expression = next(arguments)
    elif argument != "--paginate":
        path = argument
responses = json.loads(os.environ["FAKE_GH_RESPONSES"])
if path not in responses:
    print('{{"message": "Not Found"}}')
    sys.exit("gh: Not Found (HTTP 404)")
body = json.dumps(responses[path])
if expression is not None:
    body = subprocess.run(
        ["jq", "-r", expression], input=body, text=True, capture_output=True, check=True
    ).stdout
sys.stdout.write(body)
"""


def _workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _step(job: str, name: str) -> dict[str, Any]:
    steps = _workflow("slsa-provenance.yml")["jobs"][job]["steps"]
    return next(step for step in steps if step.get("name") == name)


class StepResult:
    def __init__(
        self, completed: subprocess.CompletedProcess[str], output_file: Path
    ) -> None:
        self.returncode = completed.returncode
        self.stdout = completed.stdout
        lines = output_file.read_text(encoding="utf-8").splitlines()
        self.outputs = dict(line.split("=", 1) for line in lines)


@pytest.fixture
def run_step(tmp_path: Path):
    """Run one step of the provenance workflow in a scratch directory."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_FAKE_GH.format(python=sys.executable), encoding="utf-8")
    gh.chmod(0o755)

    def run(name: str, env: dict[str, str], responses: dict[str, Any]) -> StepResult:
        output_file = tmp_path / "github_output"
        output_file.write_text("", encoding="utf-8")
        completed = subprocess.run(  # noqa: S603 - script from this repository
            # The shell GitHub uses for a step that names none.
            ["bash", "-e", "-c", _step("hash", name)["run"]],  # noqa: S607
            cwd=tmp_path,
            env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_OUTPUT": str(output_file),
                "GITHUB_REPOSITORY": "owner/project",
                "FAKE_GH_RESPONSES": json.dumps(responses),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return StepResult(completed, output_file)

    return run


class TestSourceRun:
    """Whether the Semantic Release run that finished made a release."""

    @staticmethod
    def responses(
        artifacts: list[dict[str, Any]], name: str = "Semantic Release"
    ) -> dict[str, Any]:
        return {
            f"{REPO}/actions/runs/42": {
                "name": name,
                "conclusion": "success",
            },
            f"{REPO}/actions/runs/42/artifacts": {"artifacts": artifacts},
        }

    def test_a_run_with_dist_files_is_attested(self, run_step) -> None:
        result = run_step(
            "Resolve source run id",
            {"TRIGGER_RUN_ID": "42"},
            self.responses([{"name": "release-dist", "expired": False}]),
        )

        assert result.returncode == 0
        assert result.outputs == {"released": "true", "run_id": "42"}

    @pytest.mark.parametrize(
        "artifacts", [[], [{"name": "release-dist", "expired": True}]]
    )
    def test_a_run_without_them_ends_with_a_notice(
        self, run_step, artifacts: list[dict[str, Any]]
    ) -> None:
        result = run_step(
            "Resolve source run id",
            {"TRIGGER_RUN_ID": "42"},
            self.responses(artifacts),
        )

        assert result.returncode == 0
        assert result.outputs["released"] == "false"
        assert "::notice::" in result.stdout

    def test_a_run_of_another_workflow_is_refused(self, run_step) -> None:
        result = run_step(
            "Resolve source run id",
            {"DISPATCH_RUN_ID": "42"},
            self.responses([], name="CI"),
        )

        assert result.returncode == 1
        assert "released" not in result.outputs

    def test_a_manual_run_takes_its_input_over_the_trigger(self, run_step) -> None:
        result = run_step(
            "Resolve source run id",
            {"DISPATCH_RUN_ID": "42", "TRIGGER_RUN_ID": "7"},
            self.responses([{"name": "release-dist", "expired": False}]),
        )

        assert result.outputs == {"released": "true", "run_id": "42"}

    @pytest.mark.parametrize("dispatch", ["", "42; echo released=true", "latest"])
    def test_a_manual_run_without_a_usable_id_fails(
        self, run_step, dispatch: str
    ) -> None:
        result = run_step(
            "Resolve source run id",
            {"DISPATCH_RUN_ID": dispatch, "TRIGGER_RUN_ID": ""},
            self.responses([{"name": "release-dist", "expired": False}]),
        )

        assert result.returncode == 1
        assert result.outputs == {}

    def test_nothing_later_runs_without_a_release(self) -> None:
        jobs = _workflow("slsa-provenance.yml")["jobs"]
        steps = jobs["hash"]["steps"]
        names = [step.get("name") for step in steps]
        later = steps[names.index("Resolve source run id") + 1 :]

        for step in later:
            assert step.get("if") == "steps.source_run.outputs.released == 'true'", step
        assert jobs["hash"]["outputs"]["released"]
        assert jobs["provenance"]["if"] == "needs.hash.outputs.released == 'true'"


class TestReleaseTag:
    """Which release the provenance is attached to."""

    FILES: ClassVar[dict[str, bytes]] = {
        "pkg-1.1.0-py3-none-any.whl": b"wheel",
        "pkg-1.1.0.tar.gz": b"sdist",
    }
    NEWER: ClassVar[dict[str, bytes]] = {
        "pkg-1.2.0-py3-none-any.whl": b"newer wheel",
        "pkg-1.2.0.tar.gz": b"newer sdist",
    }

    @pytest.fixture(autouse=True)
    def dist(self, tmp_path: Path) -> None:
        (tmp_path / "dist").mkdir()
        for name, content in self.FILES.items():
            (tmp_path / "dist" / name).write_bytes(content)

    @classmethod
    def release(cls, tag: str, files: dict[str, bytes] | None = None) -> dict[str, Any]:
        published = cls.FILES if files is None else files
        assets = [
            {"name": name, "digest": f"sha256:{hashlib.sha256(content).hexdigest()}"}
            for name, content in published.items()
        ]
        extra = {"name": "sbom.json", "digest": "sha256:0"}
        return {"tag_name": tag, "assets": [*assets, extra]}

    def resolve(self, run_step, *releases: dict[str, Any]) -> StepResult:
        # Releases are listed newest first. The step is given no commit: a
        # "workflow_run" run's head commit is whatever main held when it started.
        return run_step(
            "Resolve release tag",
            {},
            {f"{REPO}/releases?per_page=100": list(releases)},
        )

    def test_takes_the_release_with_the_files_not_the_latest_one(
        self, run_step
    ) -> None:
        result = self.resolve(
            run_step,
            self.release("v1.2.0", self.NEWER),
            self.release("v1.1.0"),
        )

        assert result.returncode == 0
        assert result.outputs == {"tag": "v1.1.0"}

    def test_passes_over_a_prerelease_of_the_same_version(self, run_step) -> None:
        result = self.resolve(
            run_step,
            self.release("v1.1.0-rc.1", {"pkg-1.1.0rc1-py3-none-any.whl": b"rc"}),
            self.release("v1.1.0"),
        )

        assert result.outputs == {"tag": "v1.1.0"}

    def test_finds_a_release_whose_tag_has_a_suffix(
        self, run_step, tmp_path: Path
    ) -> None:
        # The wheel spells the version differently from the tag.
        files = {
            "pkg-1.3.0rc1-py3-none-any.whl": b"rc wheel",
            "pkg-1.3.0rc1.tar.gz": b"rc sdist",
        }
        for path in (tmp_path / "dist").iterdir():
            path.unlink()
        for name, content in files.items():
            (tmp_path / "dist" / name).write_bytes(content)

        result = self.resolve(
            run_step,
            self.release("v1.3.0-rc.1", files),
            self.release("v1.1.0"),
        )

        assert result.outputs == {"tag": "v1.3.0-rc.1"}

    @pytest.mark.parametrize(
        "published",
        [
            [],
            [{"pkg-1.1.0-py3-none-any.whl": b"wheel", "pkg-1.1.0.tar.gz": b"other"}],
            [{"pkg-1.1.0-py3-none-any.whl": b"wheel"}],
        ],
        ids=["no release", "release holds different bytes", "release lacks a file"],
    )
    def test_refuses_when_no_release_matches(
        self, run_step, published: list[dict[str, bytes]]
    ) -> None:
        result = self.resolve(
            run_step, *(self.release("v1.1.0", files) for files in published)
        )

        assert result.returncode == 1
        assert result.outputs == {}
        assert "::error::" in result.stdout


def test_the_generator_is_called_by_a_full_version_tag() -> None:
    # A commit SHA makes its builder download fail, after the release is out.
    uses = _workflow("slsa-provenance.yml")["jobs"]["provenance"]["uses"]

    assert re.fullmatch(
        r"slsa-framework/slsa-github-generator/\.github/workflows/"
        r"generator_generic_slsa3\.yml@v\d+\.\d+\.\d+",
        uses,
    )


def test_the_dependency_bot_leaves_the_generator_on_its_tag() -> None:
    config = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    rules = config["packageRules"]
    pin_all = next(i for i, rule in enumerate(rules) if rule.get("pinDigests"))
    keep_tag = next(
        i
        for i, rule in enumerate(rules)
        if "slsa-framework/slsa-github-generator" in rule.get("matchPackageNames", [])
    )

    # Later rules win.
    assert keep_tag > pin_all
    assert rules[keep_tag]["pinDigests"] is False


def _triggers(name: str) -> set[str]:
    # YAML 1.1 reads an unquoted key "on" as the boolean True.
    workflow: dict[Any, Any] = _workflow(name)
    events = workflow[True] if True in workflow else workflow["on"]
    return {events} if isinstance(events, str) else set(events)


def test_publishing_is_manual_and_switched_off_by_default() -> None:
    # PyPI publishing is off until the project is registered there.
    job = _workflow("publish-pypi.yml")["jobs"]["publish"]

    assert _triggers("publish-pypi.yml") == {"workflow_dispatch"}
    assert job["if"] == "vars.PYPI_PUBLISH_ENABLED == 'true'"
    assert (
        _workflow("release.yml")["jobs"]["release"]["with"]["publish-to-pypi"] is False
    )


def test_the_test_index_choice_is_passed_as_a_boolean() -> None:
    # github.event.inputs holds strings, and "false" is a true one.
    job = _workflow("publish-pypi.yml")["jobs"]["publish"]

    assert job["with"]["test-pypi"] == "${{ inputs.test-pypi }}"


def test_no_workflow_waits_for_an_event_the_release_job_cannot_raise() -> None:
    # Releases are created with GITHUB_TOKEN, which starts no further workflows,
    # so a "release" trigger would never fire.
    waiting = [
        path.name
        for path in sorted(WORKFLOWS.glob("*.yml"))
        if "release" in _triggers(path.name)
    ]

    assert waiting == []


class TestSemanticReleaseSettings:
    @staticmethod
    def settings() -> dict[str, Any]:
        with (ROOT / "pyproject.toml").open("rb") as handle:
            return tomllib.load(handle)["tool"]["semantic_release"]

    def test_the_hand_written_changelog_is_left_alone(self) -> None:
        # "init" mode replaces the file; "update" mode writes into it only where
        # the insertion flag stands.
        changelog = self.settings()["changelog"]
        flag = changelog.get("insertion_flag", "<!-- version list -->")

        assert changelog["mode"] == "update"
        assert flag not in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    def test_the_build_gets_the_release_version(self) -> None:
        # The installed package reports what stands here when it is built.
        assert self.settings()["version_toml"] == ["pyproject.toml:project.version"]

    def test_no_setting_points_at_a_missing_directory(self) -> None:
        template_dir = self.settings()["changelog"].get("template_dir")

        assert template_dir is None or (ROOT / template_dir).is_dir()
