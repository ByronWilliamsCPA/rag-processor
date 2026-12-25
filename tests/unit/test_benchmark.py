"""Tests for scripts/benchmark.py and the workflow settings that rely on it."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
import yaml

from rag_processor.models.job import FileClassification, Pipeline
from rag_processor.routing.classifier import FileClassifier
from rag_processor.routing.router import FileRouter, RoutingResult

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "benchmark.py"
WORKFLOW = ROOT / ".github" / "workflows" / "performance-regression.yml"


def _load_benchmark() -> ModuleType:
    """Import the script, which is not part of a package."""
    spec = importlib.util.spec_from_file_location("benchmark_script", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass looks the module up while the class is being created.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


benchmark = _load_benchmark()


def _workflow_inputs() -> dict[str, Any]:
    """Settings the workflow passes to the shared comparison workflow."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["performance"]["with"]


def _workflow_threshold() -> float:
    """Percentage above which the workflow reports a regression."""
    expression = _workflow_inputs()["regression-threshold"]
    match = re.search(r"\|\| ([0-9.]+) \}\}", expression)
    assert match is not None
    return float(match.group(1))


def _documented_keys() -> set[str]:
    """Keys of the example output in the script's docstring."""
    assert benchmark.__doc__ is not None
    match = re.search(
        r"Output format \(JSON\):\s*(\{.*?\})", benchmark.__doc__, re.DOTALL
    )
    assert match is not None
    return set(json.loads(match.group(1)))


def _run_script(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the script as the workflow does, with the fewest possible samples."""
    return subprocess.run(  # noqa: S603 - fixed command, no outside input
        [sys.executable, str(SCRIPT), "--iterations", "1", "--warmup", "0", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )


def _score(best_ms: dict[str, float]) -> float:
    """Score for the given fastest sample of each benchmark."""
    cases = [
        benchmark.Benchmark(name, lambda: None, samples=1, warmup=0, gated=gated)
        for name, gated in (
            ("file_routing", True),
            ("many_page_pdf", True),
            ("routing_lookup", False),
        )
    ]
    timings = {case.name: [best_ms[case.name]] for case in cases}
    return benchmark.summarize(cases, timings)[benchmark.SCORE_KEY]


class TestOutput:
    """What the script prints, as the workflow reads it."""

    def test_stdout_is_json_with_the_documented_keys(self) -> None:
        completed = _run_script()

        results = json.loads(completed.stdout)
        assert set(results) == _documented_keys()
        # The workflow merges stderr into the JSON file.
        assert completed.stderr == ""
        # The comparison step subtracts every key that two runs share.
        assert all(isinstance(value, float | int) for value in results.values())
        assert all(value > 0 for value in results.values())

    def test_output_file_gets_the_json_and_stdout_a_table(self, tmp_path: Path) -> None:
        target = tmp_path / "results.json"

        completed = _run_script("--output", str(target))

        results = json.loads(target.read_text(encoding="utf-8"))
        assert set(results) == _documented_keys()
        for name in (key.removesuffix("_ms") for key in results if key != "score_ms"):
            assert re.search(rf"^{name}\s", completed.stdout, re.MULTILINE), name

    def test_help_names_the_options_the_workflow_looks_for(self) -> None:
        completed = subprocess.run(  # noqa: S603 - fixed command
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )

        assert "--output" in completed.stdout
        assert "--iterations" in completed.stdout


class TestScore:
    """The single value the regression gate compares."""

    BASE: ClassVar[dict[str, float]] = {
        "file_routing": 15.0,
        "many_page_pdf": 150.0,
        "routing_lookup": 0.1,
    }

    def test_workflow_compares_the_score(self) -> None:
        assert _workflow_inputs()["primary-metric"] == benchmark.SCORE_KEY

    @pytest.mark.parametrize("path", ["file_routing", "many_page_pdf"])
    def test_one_gated_path_twice_as_slow_exceeds_the_threshold(
        self, path: str
    ) -> None:
        slowed = {**self.BASE, path: self.BASE[path] * 2}

        change = (_score(slowed) / _score(self.BASE) - 1) * 100

        assert change > _workflow_threshold()

    def test_ungated_benchmarks_do_not_move_the_score(self) -> None:
        slowed = {**self.BASE, "routing_lookup": 100.0}

        assert _score(slowed) == _score(self.BASE)

    def test_fastest_sample_counts_so_outliers_are_ignored(self) -> None:
        case = benchmark.Benchmark("a", lambda: None, samples=3, warmup=0, gated=True)

        results = benchmark.summarize([case], {"a": [90.0, 10.0, 11.0]})

        assert results == {"score_ms": 10.0, "a_ms": 10.0}


class TestMeasure:
    """Sampling."""

    def test_warms_up_takes_every_sample_and_alternates(self) -> None:
        calls: list[str] = []
        now = 0.0

        def work(name: str, seconds: float) -> None:
            nonlocal now
            calls.append(name)
            now += seconds

        cases = [
            benchmark.Benchmark("light", lambda: work("l", 0.001), samples=7, warmup=2),
            benchmark.Benchmark("heavy", lambda: work("h", 0.5), samples=3, warmup=1),
        ]

        timings = benchmark.measure(cases, clock=lambda: now)

        assert "".join(calls) == "llh" + "llh" + "llh" + "lllh"
        assert timings["light"] == pytest.approx([1.0] * 7)
        assert timings["heavy"] == pytest.approx([500.0] * 3)


class TestInputs:
    """The files the benchmarks work on."""

    def test_generated_pdf_has_exact_offsets_and_its_text(self) -> None:
        document = benchmark.create_pdf(3)

        table = document[document.rindex(b"\nxref\n") + 1 :]
        offsets = re.findall(rb"^(\d{10}) 00000 n ", table, re.MULTILINE)
        for number, offset in enumerate(offsets, start=1):
            assert document[int(offset) :].startswith(f"{number} 0 obj".encode())

        result = FileClassifier().classify_from_bytes(document, "three.pdf")
        assert result.classification is FileClassification.BORN_DIGITAL_PDF
        assert result.details["total_pages"] == 3

    def test_many_page_benchmark_routes_a_long_pdf(self) -> None:
        cases = {case.name: case for case in benchmark.build_benchmarks(1, 0)}

        result = cases["many_page_pdf"].func()

        assert isinstance(result, RoutingResult)
        assert result.details["total_pages"] == benchmark.MANY_PAGE_COUNT >= 100

    def test_refuses_to_time_an_input_that_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def reject(*_args: object) -> RoutingResult:
            return RoutingResult(
                classification=FileClassification.UNKNOWN,
                pipeline=Pipeline.NONE,
                confidence="low",
                details={},
            )

        monkeypatch.setattr(FileRouter, "route_from_bytes", reject)

        with pytest.raises(RuntimeError, match="classified as unknown"):
            benchmark.build_benchmarks(1, 0)
