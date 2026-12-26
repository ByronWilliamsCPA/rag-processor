"""Tests for the pure logic of scripts/load_test.py.

Running the load test itself needs Redis and takes too long for the unit suite;
docs/guides/load-testing.md says how to run it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import os
import re
import signal
import socket
import sys
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from rag_processor.models.job import Pipeline
from rag_processor.routing.mime import detect_mime_from_path
from rag_processor.routing.router import FileRouter

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "load_test.py"
STATUS_HOOK = ROOT / "frontend" / "src" / "hooks" / "useBatchStatus.ts"
SOCKET_HOOK = ROOT / "frontend" / "src" / "hooks" / "useWebSocket.ts"
PACING = ROOT / "frontend" / "src" / "lib" / "pacing.ts"
UPLOAD_HOOK = ROOT / "frontend" / "src" / "hooks" / "useUpload.ts"
BATCH_API = ROOT / "frontend" / "src" / "lib" / "batchApi.ts"
API_STATUS = ROOT / "frontend" / "src" / "components" / "ApiStatus.tsx"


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
        ([4.0, 1.0, 3.0, 2.0], 50, 2.0),
        ([float(n) for n in range(1, 101)], 95, 95.0),
        # One in six over 2 s: the 95th percentile is that one, not 1.6 s.
        ([0.4, 0.4, 0.4, 0.4, 0.4, 2.04], 95, 2.04),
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
        (PACING, "PACE_MS", load_test.UI_PACE_SECONDS),
        (SOCKET_HOOK, "PING_INTERVAL_MS", load_test.UI_PING_SECONDS),
        (API_STATUS, "POLL_INTERVAL_MS", load_test.UI_HEALTH_POLL_SECONDS),
        (API_STATUS, "REQUEST_TIMEOUT_MS", load_test.UI_REQUEST_TIMEOUT_SECONDS),
    ],
)
def test_simulated_users_ask_as_often_as_the_web_ui(
    source: Path, name: str, value: float
) -> None:
    assert _constant(source, name) == value


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BURST", load_test.UI_BURST),
        ("MAX_PER_MINUTE", load_test.UI_MAX_PER_MINUTE),
        ("MAX_PER_SECOND", load_test.UI_MAX_PER_SECOND),
        ("KEPT_FOR_NEWS", load_test.UI_KEPT_FOR_NEWS),
        ("KEPT_FOR_USERS", load_test.UI_KEPT_FOR_USERS),
        ("DEFAULT_RETRY_AFTER_SECONDS", load_test.UI_RETRY_AFTER_SECONDS),
        ("MAX_RETRY_AFTER_SECONDS", load_test.UI_MAX_RETRY_AFTER_SECONDS),
    ],
)
def test_simulated_pages_share_the_limits_of_the_web_ui(
    name: str, value: float
) -> None:
    assert _constant(PACING, name) * 1000 == value


@pytest.mark.parametrize(
    ("source", "value"),
    [
        (BATCH_API, load_test.UI_REQUEST_TIMEOUT_SECONDS),
        (UPLOAD_HOOK, load_test.UI_UPLOAD_TIMEOUT_SECONDS),
    ],
)
def test_simulated_users_give_up_when_the_web_ui_does(
    source: Path, value: float
) -> None:
    found = re.search(r"timeout: ([\d_]+)", source.read_text(encoding="utf-8"))
    assert found is not None
    assert int(found.group(1)) / 1000 == value


def test_simulated_panels_stop_on_the_answers_that_stop_the_web_ui() -> None:
    cases = re.findall(r"case (\d{3}):", STATUS_HOOK.read_text(encoding="utf-8"))

    assert {int(case) for case in cases} == load_test.FINAL_STATUSES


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
    view = load_test.BatchView("batch", live=True, uploaded_at=11.0)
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


def test_a_slow_first_answer_counts_as_delay() -> None:
    view = load_test.BatchView("batch", live=True, uploaded_at=9.0)

    # Finished after the upload was answered, shown four seconds later.
    assert view.update(_batch("completed", a=10.0), now=14.0) == [4.0]


def _measured(**changes: Any) -> Any:
    values: dict[str, Any] = {
        "users": 100,
        "files": 1000,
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


def test_an_upload_that_did_not_get_in_is_over_the_target() -> None:
    rows = load_test.target_rows(_measured(upload_large=[0.2, math.inf]))

    assert rows[0][3] == "NOT MET"
    assert "max failed" in rows[0][2]


def test_no_reading_is_not_passed_off_as_a_small_one() -> None:
    unread = _measured(gateway_cpu_busiest=0.0, gateway_peak_bytes=0)

    assert _results(unread)[4:] == ["not measured"] * 2


def test_delay_of_the_load_generator_while_uploading_is_not_averaged_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = _load(monkeypatch, lambda _: httpx.Response(200))
    load.lag = [0.001] * 1000 + [0.5] * 10
    load.lag_uploading = [0.5] * 10

    assert load_test._worst_lag(load) == 0.5


def test_a_run_with_problems_cannot_pass_but_can_fail() -> None:
    broken = _measured(problems=["the run did not finish"], upload_large=[2.5])

    upload, *others = _results(broken)
    assert upload == "NOT MET (see Caution)"
    assert others == ["not judged (see Caution)"] * 5


@pytest.mark.parametrize("small", [{"users": 99}, {"files": 999}])
def test_a_smaller_run_passes_only_at_reduced_load(small: dict[str, int]) -> None:
    results = _results(_measured(**small))

    assert results[0] == "met at reduced load"
    assert "met" not in results


_SOUND_RUN: dict[str, Any] = {
    "lost_files": 0,
    "files": 1000,
    "busy_before": 0.05,
    "machine_busiest": 2.0,
    "cpus": 4,
    "lag": 0.005,
    "sample_gap": 0.3,
}


def test_a_sound_run_has_no_problems() -> None:
    assert load_test.run_problems(["upload: HTTP 429"], **_SOUND_RUN) == []


@pytest.mark.parametrize(
    ("errors", "changes", "reason"),
    [
        (["run: not finished within 9 s"], {}, "did not finish"),
        ([], {"lost_files": 32}, "32 of 1000 files"),
        ([], {"busy_before": 0.5}, "50% busy before"),
        ([], {"machine_busiest": 3.6}, "ran out of CPU"),
        ([], {"lag": 0.4}, "load generator fell behind"),
        ([], {"sample_gap": 40.0}, "not read for 40.00 s"),
    ],
)
def test_run_problems(
    errors: list[str], changes: dict[str, float], reason: str
) -> None:
    (problem,) = load_test.run_problems(errors, **_SOUND_RUN | changes)

    assert reason in problem


def test_the_gateway_keeps_its_cpu_to_itself() -> None:
    assert load_test.split_cpus({0, 1, 2, 3}, 1) == ({0}, {1, 2, 3})
    assert load_test.split_cpus({2, 5, 7}, 2) == ({2, 5}, {7})
    # No limit, or nothing left over: they have to share.
    assert load_test.split_cpus({0, 1}, 0) == ({0, 1}, {0, 1})
    assert load_test.split_cpus({3}, 1) == ({3}, {3})


def test_shared_memory_of_a_group_counts_once() -> None:
    process = {"Private_Dirty": 100, "Shared_Clean": 30, "Pss": 105}

    # Pss gives part of the shared pages to programs outside the group.
    assert load_test.group_bytes([process, process]) == 230
    assert load_test.group_bytes([{"Pss": 50}]) == 50
    assert load_test.group_bytes([]) == 0


@pytest.fixture
def stop_signals() -> Iterator[None]:
    """Put the signal handlers back as they were."""
    before = {number: signal.getsignal(number) for number in load_test.STOP_SIGNALS}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.mark.usefixtures("stop_signals")
def test_a_second_stop_signal_cannot_cut_the_cleaning_up_short() -> None:
    for number in load_test.STOP_SIGNALS:
        signal.signal(number, load_test._interrupt)

    with pytest.raises(KeyboardInterrupt):
        signal.raise_signal(signal.SIGINT)

    for number in load_test.STOP_SIGNALS:
        assert signal.getsignal(number) == signal.SIG_IGN
    signal.raise_signal(signal.SIGINT)
    signal.raise_signal(signal.SIGHUP)


@pytest.mark.usefixtures("stop_signals")
def test_stop_signals_are_not_heard_while_stopping() -> None:
    signal.signal(signal.SIGTERM, load_test._interrupt)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    with load_test.uninterrupted():
        signal.raise_signal(signal.SIGTERM)

    assert signal.getsignal(signal.SIGTERM) == load_test._interrupt
    # As under nohup: what was ignored stays ignored.
    assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN


def test_all_users_have_a_socket_unless_told_otherwise() -> None:
    assert load_test.parse_args([]).ws_listeners == 100
    assert load_test.parse_args(["--users", "7"]).ws_listeners == 7
    assert load_test.parse_args(["--ws-listeners", "0"]).ws_listeners == 0


# --- The turns of a page ------------------------------------------------------


def _unpaced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a page's requests go without waiting, for tests that ask often."""
    monkeypatch.setattr(load_test, "UI_PACE_SECONDS", 0)
    monkeypatch.setattr(load_test, "UI_MAX_PER_SECOND", 1000)
    monkeypatch.setattr(load_test, "UI_MAX_PER_MINUTE", 1000)


def _turns(pacer: Any, count: int, urgency: Any, start: float = 100.0) -> list[float]:
    """Take turns as early as the pacer allows, and say when."""
    now = start
    taken = []
    for _ in range(count):
        while (wait := pacer.delay(now, urgency)) > 1e-6:
            now += wait
        pacer.take(now)
        taken.append(now - start)
    return taken


def test_turns_come_in_a_burst_and_are_then_spread_out() -> None:
    taken = _turns(load_test.Pacer(), 7, load_test.Urgency.ROUTINE)

    assert taken == pytest.approx([0, 0, 0, 0, 1.5, 3.0, 4.5])


def test_what_a_user_waits_for_is_limited_but_not_spread_out() -> None:
    taken = _turns(load_test.Pacer(), 50, load_test.Urgency.NOW)

    assert taken[:12] == pytest.approx([0] * 5 + [1] * 5 + [2] * 2)
    # No more than 45 in a minute, whoever waits.
    assert taken[44] < 60
    assert taken[45] == pytest.approx(60)


def test_routine_checks_leave_turns_of_each_minute_for_news() -> None:
    routine = _turns(load_test.Pacer(), 41, load_test.Urgency.ROUTINE)

    assert routine[39] < 59
    assert routine[40] == pytest.approx(60)

    pacer = load_test.Pacer()
    _turns(pacer, 40, load_test.Urgency.ROUTINE)
    assert pacer.delay(159.0, load_test.Urgency.NEWS) == 0


def test_news_leaves_turns_of_each_minute_for_the_user() -> None:
    pacer = load_test.Pacer()
    _turns(pacer, 40, load_test.Urgency.NOW)
    news = _turns(pacer, 4, load_test.Urgency.NEWS, start=110.0)

    # Three fill the 43 that news may use; the fourth waits for the minute.
    assert news[2] < 9
    assert news[3] == pytest.approx(50)

    pacer = load_test.Pacer()
    _turns(pacer, 43, load_test.Urgency.NOW)
    assert pacer.delay(120.0, load_test.Urgency.NEWS) > 0
    assert pacer.delay(120.0, load_test.Urgency.NOW) == 0


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"Retry-After": "7"}, 7),
        ({}, 60),
        ({"Retry-After": "0"}, 60),
        ({"Retry-After": "86400"}, 300),
        ({"Retry-After": "inf"}, 300),
    ],
)
def test_a_429_stops_every_turn_for_as_long_as_it_says(
    headers: dict[str, str], seconds: float
) -> None:
    pacer = load_test.Pacer()
    before = time.monotonic()
    asyncio.run(pacer.note(httpx.Response(429, headers=headers)))
    now = pacer.paused_until

    assert now - before == pytest.approx(seconds, abs=0.5)
    assert pacer.delay(now - 1, load_test.Urgency.NOW) == pytest.approx(1)
    # One at a time afterwards, not a burst.
    routine = _turns(pacer, 3, load_test.Urgency.ROUTINE, start=now)
    assert routine == pytest.approx([0, 1.5, 3])


def test_other_answers_stop_nothing() -> None:
    pacer = load_test.Pacer()

    asyncio.run(pacer.note(httpx.Response(503, headers={"Retry-After": "7"})))

    assert pacer.paused_until == 0


def test_turns_go_in_the_order_of_the_web_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(load_test, "UI_PACE_SECONDS", 0.02)
    order: list[str] = []
    routine, news = load_test.Urgency.ROUTINE, load_test.Urgency.NEWS

    async def run() -> None:
        pacer = load_test.Pacer()

        async def wait(name: str, turn: Any) -> None:
            await pacer.wait(turn)
            order.append(name)

        for _ in range(load_test.UI_BURST):
            await pacer.turn()
        turns = {
            name: pacer.join(routine)
            for name in ("given up", "check 1", "check 2", "heard 2nd", "heard 1st")
        }
        tasks = {
            name: asyncio.create_task(wait(name, turn)) for name, turn in turns.items()
        }
        await asyncio.sleep(0)
        tasks.pop("given up").cancel()
        pacer.hurry(turns["heard 1st"], news)
        pacer.hurry(turns["heard 2nd"], news)
        urgent = wait("user", pacer.join(load_test.Urgency.NOW))
        await asyncio.wait_for(asyncio.gather(urgent, *tasks.values()), 5)
        assert len(pacer.taken_at) == load_test.UI_BURST + 5

    asyncio.run(run())

    # News goes in the order it came, and takes turns with the checks.
    assert order == ["user", "heard 1st", "check 1", "heard 2nd", "check 2"]


# --- The simulated page -------------------------------------------------------


def _load(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], Any],
    url: str = "http://gateway.test",
    **intervals: float,
) -> Any:
    """A load of one user whose requests a handler answers."""
    monkeypatch.setattr(load_test, "make_content", lambda *_: b"x")
    for name, value in intervals.items():
        monkeypatch.setattr(load_test, name, value)
    access = SimpleNamespace(token=lambda *_, **__: "token")
    system = SimpleNamespace(url=url, access=access, exited=list)
    args = load_test.parse_args(["--users", "1", "--files", "1", "--ramp-up", "0"])
    load = load_test.Load(args, system)
    load._client = lambda headers: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=url, headers=headers
    )
    return load


def _large_file() -> Any:
    return load_test.PlannedFile("scan.pdf", load_test.KINDS["scan-10m"])


def _accepted(**changes: Any) -> httpx.Response:
    body = {"batch_id": "b1", "jobs": [{"job_id": "a"}], "rejected": []}
    return httpx.Response(201, json=body | changes)


def _upload(load: Any) -> str | None:
    async def run() -> str | None:
        async with load._client({}) as client:
            return await load._upload(client, [_large_file()])

    return asyncio.run(run())


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(503),
        _accepted(jobs=[], rejected=[{"reason": "no"}]),
        httpx.ReadTimeout("slow"),
    ],
    ids=["refused", "file rejected", "no answer"],
)
def test_a_large_upload_that_fails_stays_in_the_percentile(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response | Exception
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    load = _load(monkeypatch, handler)
    _upload(load)

    assert load.upload_large == [math.inf]


def test_the_wait_after_a_429_is_part_of_the_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [httpx.Response(429, headers={"Retry-After": "0.2"}), _accepted()]
    load = _load(monkeypatch, lambda _: answers.pop(0))

    assert _upload(load) == "b1"
    (seconds,) = load.upload_large
    assert 0.2 <= seconds < math.inf


def _status_answer(status: str) -> httpx.Response:
    done = None if status == "processing" else datetime.now(tz=UTC).timestamp()
    body = _batch(status, a=done)
    for job in body["jobs"]:
        job |= {"started_at": job["completed_at"], "error_code": None}
    return httpx.Response(200, json=body)


def _follow(load: Any, *, live: bool) -> Any:
    view = load_test.BatchView("b1", live=live, uploaded_at=0.0)

    async def run() -> None:
        async with load._client({}) as client:
            follow = load._follow(client, view, {}, load_test.Pacer())
            await asyncio.wait_for(follow, 10)

    asyncio.run(run())
    return view


def test_a_panel_stops_asking_about_a_batch_that_is_not_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = _load(monkeypatch, lambda _: httpx.Response(404), UI_POLL_SECONDS=0.01)

    assert _follow(load, live=False).stopped
    assert load.status_requests == 1
    assert load.errors == {"status: HTTP 404": 1}


def test_the_upload_page_checks_the_service_while_it_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.method == "POST":
            return _accepted()
        if request.url.path == "/api/v1/batch/b1":
            done = asked.count("/api/v1/batch/b1") > 8
            return _status_answer("completed" if done else "processing")
        return httpx.Response(200, json={})

    _unpaced(monkeypatch)
    load = _load(
        monkeypatch, handler, UI_POLL_SECONDS=0.02, UI_HEALTH_POLL_SECONDS=0.02
    )
    load.args.ws_listeners = 0

    asyncio.run(load.run())

    assert asked.count("/health/ready") > 2
    assert not load.errors


def test_a_panel_waits_for_its_turn_however_often_it_wants_to_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        asked.append(time.monotonic())
        return _status_answer("completed" if len(asked) == 5 else "processing")

    load = _load(monkeypatch, handler, UI_POLL_SECONDS=0.001, UI_PACE_SECONDS=0.1)
    monkeypatch.setattr(load_test, "UI_BURST", 2)

    _follow(load, live=False)

    gaps = [later - earlier for earlier, later in pairwise(asked)]
    assert gaps[0] < 0.08
    assert all(gap > 0.08 for gap in gaps[1:])


def test_an_interval_fires_however_often_it_is_looked_at() -> None:
    timer = load_test.Interval()

    assert timer.wait(30.0, now=100.0) == 30.0
    # Requests caused by events in between do not push the next one out.
    timer.tick(now=110.0)
    assert timer.wait(30.0, now=110.0) == 20.0
    timer.tick(now=130.0)
    assert timer.wait(30.0, now=130.0) == 30.0
    # Missed firings count once, and a new period starts over.
    assert timer.wait(30.0, now=255.0) == 0.0
    timer.tick(now=255.0)
    assert timer.wait(30.0, now=255.0) == 25.0
    assert timer.wait(5.0, now=255.0) == 5.0


def test_a_panel_polls_until_its_socket_is_connected_and_follows_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from websockets.asyncio.server import serve

    connected = False
    before_connected = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal before_connected
        before_connected += not connected
        return _status_answer("completed" if connected else "processing")

    async def slow_handshake(*_: object) -> None:
        await asyncio.sleep(0.5)

    async def socket_(connection: Any) -> None:
        nonlocal connected
        await connection.send(json.dumps({"type": "connected"}))
        connected = True
        for event in ("job_completed", "batch_completed"):
            now = datetime.now(tz=UTC).isoformat()
            message = {"event_type": event, "job_id": "a", "timestamp": now}
            await connection.send(json.dumps(message))
        await connection.wait_closed()

    async def run() -> Any:
        async with serve(
            socket_, "127.0.0.1", 0, process_request=slow_handshake
        ) as server:
            port = server.sockets[0].getsockname()[1]
            _unpaced(monkeypatch)
            load = _load(
                monkeypatch,
                handler,
                url=f"http://127.0.0.1:{port}",
                UI_POLL_SECONDS=0.05,
            )
            view = load_test.BatchView("b1", live=True, uploaded_at=0.0)
            async with load._client({}) as client:
                follow = load._follow(client, view, {}, pacer)
                await asyncio.wait_for(follow, 10)
            return load

    pacer = load_test.Pacer()
    load = asyncio.run(run())

    assert before_connected > 2
    assert not load.errors
    assert len(load.event_delay) >= 1
    # The new socket took a turn, like each status request.
    assert len(pacer.taken_at) == load.status_requests + 1


def test_a_panel_asks_soon_after_an_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from websockets.asyncio.server import serve

    sent = 0.0
    asked_after: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        if sent:
            asked_after.append(time.monotonic() - sent)
        return _status_answer("completed" if sent else "processing")

    async def socket_(connection: Any) -> None:
        nonlocal sent
        await connection.send(json.dumps({"type": "connected"}))
        await asyncio.sleep(0.5)
        sent = time.monotonic()
        now = datetime.now(tz=UTC).isoformat()
        for event in ("job_completed", "batch_completed"):
            message = {"event_type": event, "job_id": "a", "timestamp": now}
            await connection.send(json.dumps(message))
        await connection.wait_closed()

    async def run() -> None:
        async with serve(socket_, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            load = _load(monkeypatch, handler, url=url)
            view = load_test.BatchView("b1", live=True, uploaded_at=0.0)
            async with load._client({}) as client:
                follow = load._follow(client, view, {}, load_test.Pacer())
                await asyncio.wait_for(follow, 10)

    asyncio.run(run())

    # The wait that joins a burst of events, not one for an earlier request.
    assert load_test.UI_EVENT_DELAY_SECONDS <= asked_after[0] < 1.0


def test_a_panel_that_loses_its_socket_waits_for_its_next_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from websockets.asyncio.server import serve

    closed = 0.0
    asked_after: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        if closed:
            asked_after.append(time.monotonic() - closed)
        return _status_answer("completed" if closed else "processing")

    async def socket_(connection: Any) -> None:
        nonlocal closed
        await connection.send(json.dumps({"type": "connected"}))
        await asyncio.sleep(0.3)
        closed = time.monotonic()
        await connection.close()

    async def run() -> None:
        async with serve(socket_, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            _unpaced(monkeypatch)
            load = _load(monkeypatch, handler, url=url, UI_POLL_SECONDS=0.5)
            view = load_test.BatchView("b1", live=True, uploaded_at=0.0)
            async with load._client({}) as client:
                follow = load._follow(client, view, {}, load_test.Pacer())
                await asyncio.wait_for(follow, 10)

    asyncio.run(run())

    # The panel does not ask because the socket closed: it polls again from then.
    assert asked_after[0] >= 0.4


def test_a_process_that_ended_makes_the_run_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = _load(monkeypatch, lambda _: httpx.Response(200))
    load.plan = []
    load.system.exited = lambda: ["worker-1"]

    asyncio.run(load_test._drive(load, 10))

    assert load.errors == {"run: exited: worker-1": 1}


def test_the_report_of_a_run_cut_short_says_not_to_use_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = _load(monkeypatch, lambda _: httpx.Response(200))
    load.accepted = 1
    load.errors["run: not finished within 9 s"] += 1
    load.upload_large = [0.1]
    sampler = SimpleNamespace(
        busiest=lambda _: 0.1,
        mean=lambda _: 0.1,
        peak_bytes=dict.fromkeys(
            ("gateway", "worker-1", "worker-2", "worker-documents-1"), 1
        ),
        gateway_main_peak=1,
        queue_peak=1,
        redis_peak=1,
        longest_gap=lambda: 0.3,
    )

    text = load_test.report(load, sampler, 0.0)

    assert "do not use these figures: the run did not finish" in text
    assert "| not judged (see Caution) |" in text
    assert "| met |" not in text
    assert "not drained" in text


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


def test_as_many_document_workers_by_default_as_compose_runs() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    match = re.search(r"\$\{DOCUMENT_WORKER_REPLICAS:-(\d+)\}", compose)
    assert match is not None

    assert load_test.parse_args([]).document_workers == int(match.group(1))


def test_the_workers_for_documents_are_named_apart() -> None:
    args = load_test.parse_args(["--workers", "1", "--document-workers", "2"])

    names = load_test._worker_names(args)

    assert names == ["worker-1", "worker-documents-1", "worker-documents-2"]


def test_a_negative_number_of_document_workers_is_refused() -> None:
    with pytest.raises(SystemExit):
        load_test.parse_args(["--document-workers", "-1"])


def test_the_default_run_is_the_one_of_the_plan() -> None:
    args = load_test.parse_args([])

    assert (args.users, args.files) == (100, 1000)
    assert args.timeout > args.files * args.processing_seconds
