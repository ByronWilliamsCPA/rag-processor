"""Tests for the pure logic of scripts/load_test.py.

Running the load test itself needs Redis and takes too long for the unit suite;
docs/guides/load-testing.md says how to run it.
"""

from __future__ import annotations

import importlib.util
import os
import re
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from rag_processor.models.job import Pipeline
from rag_processor.routing.mime import detect_mime_from_path
from rag_processor.routing.router import FileRouter

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "load_test.py"
STATUS_HOOK = ROOT / "frontend" / "src" / "hooks" / "useBatchStatus.ts"
SOCKET_HOOK = ROOT / "frontend" / "src" / "hooks" / "useWebSocket.ts"


def _load_script() -> ModuleType:
    """Import the script, which is not part of a package."""
    spec = importlib.util.spec_from_file_location("load_test_script", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass looks the module up while the class is being created.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


load_test = _load_script()


@pytest.mark.parametrize(
    ("values", "percent", "expected"),
    [
        ([], 95, None),
        ([3.0], 95, 3.0),
        ([4.0, 1.0, 3.0, 2.0], 50, 2.5),
        ([float(n) for n in range(1, 101)], 95, 95.05),
        ([1.0, 2.0], 100, 2.0),
    ],
)
def test_percentile(
    values: list[float], percent: float, expected: float | None
) -> None:
    assert load_test.percentile(values, percent) == pytest.approx(expected)


def test_allocate_adds_up_to_the_total() -> None:
    shares = [0.45, 0.22, 0.17, 0.16]

    for total in (0, 1, 7, 900, 1000):
        assert sum(load_test.allocate(total, shares)) == total
    assert load_test.allocate(100, shares) == [45, 22, 17, 16]


def test_plan_deals_every_file_once_with_large_files_alone() -> None:
    plan = load_test.plan_uploads(100, 1000, large_share=0.1, per_upload=5, seed=1)

    requests = [request for user in plan for request in user]
    files = [file for request in requests for file in request]
    assert len(plan) == 100
    assert all(sum(map(len, user)) == 10 for user in plan)
    assert len({file.name for file in files}) == 1000
    assert sum(file.kind.large for file in files) == 100
    assert {file.kind.name for file in files} == set(load_test.KINDS)
    assert all(len(request) <= 5 for request in requests)
    assert all(
        len(request) == 1 for request in requests if any(f.kind.large for f in request)
    )
    assert plan == load_test.plan_uploads(
        100, 1000, large_share=0.1, per_upload=5, seed=1
    )


def test_client_address_is_shared_only_as_asked() -> None:
    own = {load_test.client_address(user, 1) for user in range(600)}
    shared = {load_test.client_address(user, 4) for user in range(100)}

    assert len(own) == 600
    assert len(shared) == 25


def test_busiest_rate_finds_the_busy_stretch() -> None:
    # Idle for 20 s, then half a CPU for 10 s, then idle again.
    points = [(float(t), 0.5 * min(max(t - 20, 0), 10)) for t in range(61)]

    assert load_test.busiest_rate(points, 10) == pytest.approx(0.5)
    assert load_test.busiest_rate(points, 20) == pytest.approx(0.25)


def test_busiest_rate_of_a_short_series_is_its_mean() -> None:
    assert load_test.busiest_rate([(0.0, 0.0), (2.0, 1.0)], 10) == 0.5
    assert load_test.busiest_rate([(0.0, 5.0)], 10) == 0.0


@pytest.mark.parametrize(
    ("since_last_request", "delay"),
    [(0.0, 3.0), (1.0, 2.0), (2.9, 0.3), (60.0, 0.3)],
)
def test_refetch_delay(since_last_request: float, delay: float) -> None:
    now = 100.0

    assert load_test.refetch_delay(now, now - since_last_request) == pytest.approx(
        delay
    )


def _constant(source: Path, name: str) -> float:
    match = re.search(rf"const {name} = ([\d_]+)", source.read_text(encoding="utf-8"))
    assert match is not None, f"{name} is no longer in {source.name}"
    return int(match.group(1)) / 1000


@pytest.mark.parametrize(
    ("source", "name", "value"),
    [
        (STATUS_HOOK, "POLL_INTERVAL_MS", load_test.UI_POLL_SECONDS),
        (STATUS_HOOK, "LIVE_POLL_INTERVAL_MS", load_test.UI_LIVE_POLL_SECONDS),
        (STATUS_HOOK, "EVENT_DELAY_MS", load_test.UI_EVENT_DELAY_SECONDS),
        (STATUS_HOOK, "EVENT_MIN_GAP_MS", load_test.UI_EVENT_MIN_GAP_SECONDS),
        (SOCKET_HOOK, "PING_INTERVAL_MS", load_test.UI_PING_SECONDS),
    ],
)
def test_simulated_users_ask_as_often_as_the_web_ui(
    source: Path, name: str, value: float
) -> None:
    assert _constant(source, name) == value


def _batch(status: str, **jobs: float | None) -> dict[str, Any]:
    """A status answer: each job by the time it finished, or None."""
    return {
        "status": status,
        "jobs": [
            {
                "job_id": job_id,
                "status": "queued" if done is None else "completed",
                "completed_at": None
                if done is None
                else datetime.fromtimestamp(done, tz=UTC).isoformat(),
            }
            for job_id, done in jobs.items()
        ],
    }


def test_screen_delay_counts_only_changes_the_user_waited_for() -> None:
    view = load_test.BatchView("batch", live=True)
    assert not view.answered

    # Finished before the first answer: not a change seen happening.
    assert view.update(_batch("processing", a=10.0, b=None), now=12.0) == []
    assert view.answered
    assert view.update(_batch("processing", a=10.0, b=None), now=13.0) == []
    assert not view.finished
    assert view.update(_batch("completed", a=10.0, b=14.0), now=16.5) == [2.5]
    assert view.finished
    assert view.update(_batch("completed", a=10.0, b=14.0), now=20.0) == []
    assert view.finished_after(11.0) == {"b"}


def _measured(**changes: Any) -> Any:
    values: dict[str, Any] = {
        "users": 100,
        "upload_large": [0.5, 1.0],
        "screen_live": [1.0, 1.5],
        "peak_sessions": 100,
        "completed_jobs": 1000,
        "processing_window": 1800.0,
        "gateway_cpu_busiest": 0.4,
        "gateway_peak_bytes": 300 * load_test.MIB,
    }
    return load_test.Measured(**values | changes)


def _results(measured: Any) -> list[str]:
    return [row[3] for row in load_test.target_rows(measured)]


def test_every_row_of_the_targets_can_be_met() -> None:
    assert _results(_measured()) == ["met"] * 6


def test_every_row_of_the_targets_can_be_missed() -> None:
    missed = _measured(
        upload_large=[2.5],
        screen_live=[3.0],
        failed_requests=1,
        processing_window=4000.0,
        gateway_cpu_busiest=0.9,
        gateway_peak_bytes=600 * load_test.MIB,
    )

    assert _results(missed) == ["NOT MET"] * 6


def test_a_row_without_figures_is_not_passed_off_as_met() -> None:
    small = _measured(users=5, peak_sessions=5, upload_large=[], screen_live=[])

    upload, delay, users, *_ = _results(small)
    assert (upload, delay) == ("not measured", "not measured")
    assert users == "not tested (at most 5 at once)"


@pytest.mark.parametrize(
    ("response", "name"),
    [
        (httpx.Response(503), "HTTP 503"),
        (httpx.Response(429, json={"message": "too many"}), "HTTP 429 (too many)"),
        (httpx.Response(429, text="slow down"), "HTTP 429"),
    ],
)
def test_describe_status(response: httpx.Response, name: str) -> None:
    assert load_test.describe_status(response) == name


@pytest.mark.parametrize(
    ("kind_name", "pipeline"),
    [
        ("pdf-100k", Pipeline.DOC_PROCESSING),
        ("pdf-1m", Pipeline.DOC_PROCESSING),
        ("png-500k", Pipeline.OCR),
        ("wav-1m", Pipeline.TRANSCRIPTION),
        ("scan-10m", Pipeline.OCR),
        ("pdf-10m", Pipeline.DOC_PROCESSING),
        ("wav-10m", Pipeline.TRANSCRIPTION),
    ],
)
def test_generated_files_are_taken_for_what_they_stand_for(
    kind_name: str, pipeline: Pipeline, tmp_path: Path
) -> None:
    kind = load_test.KINDS[kind_name]
    path = tmp_path / f"sample{kind.extension}"
    path.write_bytes(load_test.make_content(kind))

    mime_type = detect_mime_from_path(path, path.name)
    routing = FileRouter().route_from_path(path, mime_type=mime_type)

    assert mime_type == kind.mime_type
    assert routing.pipeline == pipeline
    assert routing.rejection_reason is None
    assert path.stat().st_size == pytest.approx(kind.size, rel=0.03)


@pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="needs Linux")
def test_owns_port_tells_whose_listener_it_is() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        assert load_test.owns_port(os.getpid(), port)
        assert not load_test.owns_port(os.getppid(), port)


def test_free_ports_stay_in_the_range() -> None:
    ports = load_test.free_ports(5)

    assert len(set(ports)) == 5
    assert set(ports) <= set(load_test.PORT_RANGE)


@pytest.mark.parametrize(
    "argv",
    [["--users", "0"], ["--users", "10", "--files", "5"], ["--large-share", "2"]],
)
def test_impossible_runs_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        load_test.parse_args(argv)


def test_as_many_workers_by_default_as_compose_runs() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    match = re.search(r"\$\{WORKER_REPLICAS:-(\d+)\}", compose)
    assert match is not None

    assert load_test.parse_args([]).workers == int(match.group(1))


def test_the_default_run_is_the_one_of_the_plan() -> None:
    args = load_test.parse_args([])

    assert (args.users, args.files) == (100, 1000)
    assert args.timeout > args.files * args.processing_seconds
