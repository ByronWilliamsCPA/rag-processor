"""GET /metrics: what it reports, what it costs and who can reach it."""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import uuid4

import fakeredis
import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Queue

from rag_processor import metrics
from rag_processor.core.config import settings
from rag_processor.job_outcomes import JOB_OUTCOMES_KEY, OUTCOMES, outcome_counts
from rag_processor.main import create_app
from rag_processor.queue import worker
from rag_processor.queue.client import ALL_QUEUES, queues_for
from rag_processor.websocket.events import EventType, create_job_event, publish_event

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2]

Samples = dict[tuple[str, tuple[tuple[str, str], ...]], float]


def _samples(text: str) -> Samples:
    """Read the text format back into {(name, labels): value}."""
    return {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for family in text_string_to_metric_families(text)
        for sample in family.samples
    }


def _value(samples: Samples, name: str, **labels: str) -> float:
    return samples[name, tuple(sorted(labels.items()))]


@pytest.fixture
def redis_server() -> Iterator[fakeredis.FakeServer]:
    """A Redis that the queue, the events and the scrape all use."""
    server = fakeredis.FakeServer()
    text = fakeredis.FakeRedis(server=server, decode_responses=True)
    with (
        patch.object(settings, "enqueue_enabled", new=True),
        patch.object(metrics, "_redis_client", return_value=text),
        patch(
            "rag_processor.websocket.events._get_shared_redis_client",
            return_value=text,
        ),
    ):
        yield server


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(), raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def fresh_collector() -> None:
    """Forget the Redis client that an earlier test's scrape created."""
    for collector in list(metrics.REGISTRY._collector_to_names):
        if isinstance(collector, metrics.QueueCollector):
            collector._client = None


def _scrape(client: TestClient) -> Samples:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    return _samples(response.text)


def _requests(samples: Samples, route: str, status: str, method: str = "GET") -> float:
    key = (
        "rag_processor_http_request_duration_seconds_count",
        (("method", method), ("route", route), ("status", status)),
    )
    return samples.get(key, 0.0)


class TestHttpRequests:
    def test_counted_by_route_template_and_status(self, client: TestClient) -> None:
        template = "/api/v1/batch/{batch_id}"
        before = _scrape(client)
        batch_id = str(uuid4())
        with patch(
            "rag_processor.api.batch.get_redis_store",
            side_effect=RedisConnectionError("down"),
        ):
            answered = client.get(f"/api/v1/batch/{batch_id}").status_code

        after = _scrape(client)
        status = str(answered)
        assert _requests(after, template, status) == (
            _requests(before, template, status) + 1
        )
        assert batch_id not in client.get("/metrics").text

    def test_unknown_paths_and_methods_share_one_label(
        self, client: TestClient
    ) -> None:
        before = _scrape(client)
        for path in (f"/no/{uuid4()}", f"/no/{uuid4()}"):
            assert client.request("PROPFIND", path).status_code == 404

        after = _scrape(client)
        assert _requests(after, "unmatched", "404", "OTHER") == (
            _requests(before, "unmatched", "404", "OTHER") + 2
        )

    def test_an_error_counts_as_500(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app = create_app()

        @app.get("/fail/{item}")
        async def fail(item: str) -> None:
            raise RuntimeError(item)

        client = TestClient(app, raise_server_exceptions=False)
        before = _scrape(client)
        assert client.get("/fail/x").status_code == 500

        after = _scrape(client)
        assert _requests(after, "/fail/{item}", "500") == (
            _requests(before, "/fail/{item}", "500") + 1
        )

    def test_scrapes_are_not_counted(self, client: TestClient) -> None:
        _scrape(client)

        assert not any(
            dict(labels).get("route") == "/metrics" for _, labels in _scrape(client)
        )


class TestJobOutcomes:
    def test_each_announced_outcome_is_counted_once(
        self, redis_server: fakeredis.FakeServer, client: TestClient
    ) -> None:
        batch = uuid4()
        for event_type, data in (
            (EventType.JOB_PROCESSING, {}),
            (EventType.JOB_COMPLETED, {}),
            (EventType.JOB_FAILED, {"error_code": "worker_lost"}),
            (EventType.JOB_FAILED, {"error_code": "worker_lost"}),
            (EventType.JOB_FAILED, {"error_code": "something new"}),
        ):
            publish_event(create_job_event(event_type, batch, uuid4(), "x", **data))

        samples = _scrape(client)
        name = "rag_processor_jobs_finished_total"
        assert _value(samples, name, outcome="completed", error_code="") == 1
        assert _value(samples, name, outcome="failed", error_code="worker_lost") == 2
        assert _value(samples, name, outcome="failed", error_code="internal_error") == 1
        assert _value(samples, name, outcome="failed", error_code="timeout") == 0
        assert sum(1 for sample, _ in samples if sample == name) == len(OUTCOMES)

    def test_counts_are_kept_without_an_expiry(
        self, redis_server: fakeredis.FakeServer
    ) -> None:
        publish_event(create_job_event(EventType.JOB_COMPLETED, uuid4(), uuid4(), "x"))

        text = fakeredis.FakeRedis(server=redis_server, decode_responses=True)
        assert text.ttl(JOB_OUTCOMES_KEY) == -1
        assert outcome_counts(text.hgetall(JOB_OUTCOMES_KEY))["completed", ""] == 1


class TestDiskSpace:
    SIZE = "rag_processor_disk_size_bytes"
    FREE = "rag_processor_disk_free_bytes"

    @pytest.fixture
    def directories(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> dict[str, Path]:
        paths = {name: tmp_path / name for name in ("uploads", "results")}
        for path in paths.values():
            path.mkdir()
        monkeypatch.setattr(settings, "upload_dir", str(paths["uploads"]))
        monkeypatch.setattr(settings, "result_dir", str(paths["results"]))
        return paths

    def test_size_and_free_space_of_each_data_directory(
        self, directories: dict[str, Path], client: TestClient
    ) -> None:
        disks = {
            str(directories["uploads"]): SimpleNamespace(used=970, free=30),
            str(directories["results"]): SimpleNamespace(used=100, free=4900),
        }

        with patch.object(metrics.shutil, "disk_usage", side_effect=disks.__getitem__):
            samples = _scrape(client)

        assert _value(samples, self.SIZE, directory="uploads") == 1000
        assert _value(samples, self.FREE, directory="uploads") == 30
        assert _value(samples, self.SIZE, directory="results") == 5000
        assert _value(samples, self.FREE, directory="results") == 4900

    def test_reserved_blocks_do_not_make_a_disk_look_full(
        self, directories: dict[str, Path], client: TestClient
    ) -> None:
        """Most of this one is kept for the system: df shows 10 percent used."""
        disk = SimpleNamespace(total=1000, used=10, free=90)

        with patch.object(metrics.shutil, "disk_usage", return_value=disk):
            samples = _scrape(client)

        size = _value(samples, self.SIZE, directory="uploads")
        assert _value(samples, self.FREE, directory="uploads") / size == 0.9

    def test_the_figures_are_those_of_the_disk(
        self, directories: dict[str, Path], client: TestClient
    ) -> None:
        samples = _scrape(client)

        total = shutil.disk_usage(directories["uploads"]).total
        size = _value(samples, self.SIZE, directory="uploads")
        assert 0 < _value(samples, self.FREE, directory="uploads") <= size <= total

    @pytest.mark.parametrize("enqueue", [True, False])
    def test_reported_when_redis_cannot_be_read_and_without_a_queue(
        self, directories: dict[str, Path], client: TestClient, enqueue: bool
    ) -> None:
        """A full disk can stop Redis, so these figures must not depend on it."""
        with (
            patch.object(settings, "enqueue_enabled", new=enqueue),
            patch.object(
                metrics, "_redis_client", side_effect=RedisConnectionError("down")
            ),
        ):
            samples = _scrape(client)

        assert _value(samples, self.FREE, directory="uploads") > 0
        assert _value(samples, self.FREE, directory="results") > 0

    def test_a_directory_that_cannot_be_read_is_left_out(
        self, directories: dict[str, Path], client: TestClient
    ) -> None:
        directories["results"].rmdir()

        samples = _scrape(client)

        assert _value(samples, self.FREE, directory="uploads") > 0
        assert (self.FREE, (("directory", "results"),)) not in samples


class TestQueuesAndWorkers:
    def _start_worker(
        self, server: fakeredis.FakeServer, queues: list[str], state: str
    ) -> worker.PipelineWorker:
        runner = worker.PipelineWorker(
            queues, connection=fakeredis.FakeRedis(server=server)
        )
        runner.register_birth()
        runner.set_state(state)
        runner.heartbeat()
        return runner

    def test_depth_and_age_of_each_queue(
        self, redis_server: fakeredis.FakeServer, client: TestClient
    ) -> None:
        queue = Queue("default", connection=fakeredis.FakeRedis(server=redis_server))
        queue.enqueue(print, "a")
        queue.enqueue(print, "b")

        samples = _scrape(client)

        assert _value(samples, "rag_processor_queue_depth", queue="default") == 2
        assert _value(samples, "rag_processor_queue_depth", queue="high") == 0
        age = "rag_processor_queue_oldest_job_age_seconds"
        assert 0 <= _value(samples, age, queue="default") < 60
        assert _value(samples, age, queue="low") == 0
        assert _value(samples, "rag_processor_redis_up") == 1

    def test_workers_that_are_alive(
        self, redis_server: fakeredis.FakeServer, client: TestClient
    ) -> None:
        self._start_worker(redis_server, ["high", "default", "low"], "busy")
        self._start_worker(redis_server, ["high"], "idle")
        silent = self._start_worker(redis_server, ["low"], "idle")
        # Killed: still registered, but silent for too long.
        fakeredis.FakeRedis(server=redis_server).hset(
            silent.key, "last_heartbeat", "2020-01-01T00:00:00.000000Z"
        )

        samples = _scrape(client)

        assert _value(samples, "rag_processor_workers", state="busy") == 1
        assert _value(samples, "rag_processor_workers", state="idle") == 1
        serving = "rag_processor_queue_workers"
        assert _value(samples, serving, queue="high") == 2
        assert _value(samples, serving, queue="default") == 1
        assert _value(samples, serving, queue="low") == 1

    def test_the_queues_of_recordings_are_reported_too(
        self, redis_server: fakeredis.FakeServer, client: TestClient
    ) -> None:
        """The alerts for a queue without workers and for a backlog read these."""
        raw = fakeredis.FakeRedis(server=redis_server)
        Queue("recordings-low", connection=raw).enqueue(print, "a")
        self._start_worker(redis_server, queues_for(recordings=False), "idle")

        samples = _scrape(client)

        for name in ALL_QUEUES:
            served = 0 if name.startswith("recordings-") else 1
            waiting = 1 if name == "recordings-low" else 0
            assert _value(samples, "rag_processor_queue_workers", queue=name) == served
            assert _value(samples, "rag_processor_queue_depth", queue=name) == waiting
        age = "rag_processor_queue_oldest_job_age_seconds"
        assert 0 < _value(samples, age, queue="recordings-low") < 60

    def test_a_worker_stays_registered_through_an_outage(
        self, redis_server: fakeredis.FakeServer
    ) -> None:
        runner = self._start_worker(redis_server, ["low"], "idle")

        ttl = fakeredis.FakeRedis(server=redis_server).ttl(runner.key)

        assert ttl > worker.WORKER_TTL_SECONDS + 60

    def test_a_worker_that_is_alive_is_never_called_silent(self) -> None:
        idle_heartbeat = worker.WORKER_TTL_SECONDS - 15
        assert 2 * idle_heartbeat <= metrics.WORKER_ALIVE_SECONDS

    def test_a_scrape_scans_no_keys(
        self, redis_server: fakeredis.FakeServer, client: TestClient
    ) -> None:
        self._start_worker(redis_server, ["high"], "idle")
        sent: list[str] = []
        pipeline_class = type(fakeredis.FakeRedis().pipeline())
        execute = pipeline_class.execute

        def record(pipe: Any, *args: Any) -> Any:
            sent.extend(str(command[0][0]) for command in pipe.command_stack)
            return execute(pipe, *args)

        with patch.object(pipeline_class, "execute", record):
            _scrape(client)

        assert "LLEN" in sent
        assert not {"SCAN", "KEYS"} & set(sent)

    def test_redis_that_cannot_be_read(self, client: TestClient) -> None:
        with (
            patch.object(settings, "enqueue_enabled", new=True),
            patch.object(
                metrics, "_redis_client", side_effect=RedisConnectionError("down")
            ),
        ):
            samples = _scrape(client)

        assert _value(samples, "rag_processor_redis_up") == 0
        assert not any(name == "rag_processor_queue_depth" for name, _ in samples)

    def test_no_queue_figures_without_a_queue(self, client: TestClient) -> None:
        with patch.object(settings, "enqueue_enabled", new=False):
            samples = _scrape(client)

        names = {name for name, _ in samples}
        assert "rag_processor_build_info" in names
        assert "rag_processor_redis_up" not in names

    def test_the_real_client_does_not_wait_or_retry(self) -> None:
        kwargs = metrics._redis_client().connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] <= 5
        assert kwargs["socket_connect_timeout"] <= 5
        assert kwargs["retry"].get_retries() == 0


class TestRedisMemory:
    """A full Redis still answers reads, so its memory is reported."""

    USED = "rag_processor_redis_memory_used_bytes"
    LIMIT = "rag_processor_redis_memory_limit_bytes"

    @pytest.mark.parametrize(
        ("info", "expected"),
        [
            ({"used_memory": 900, "maxmemory": 1000}, {USED: 900, LIMIT: 1000}),
            ({"used_memory": 900, "maxmemory": 0}, {USED: 900}),
        ],
        ids=["limited", "no limit"],
    )
    def test_memory_and_its_limit(
        self,
        redis_server: fakeredis.FakeServer,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        info: dict[str, int],
        expected: dict[str, int],
    ) -> None:
        monkeypatch.setattr(fakeredis.FakeRedis, "info", lambda *_: info)

        samples = _scrape(client)

        assert {
            name: value
            for (name, _), value in samples.items()
            if name in (self.USED, self.LIMIT)
        } == expected

    def test_left_out_when_the_server_does_not_tell(
        self, redis_server: fakeredis.FakeServer, client: TestClient
    ) -> None:
        """fakeredis, like a server that forbids it, does not answer INFO."""
        samples = _scrape(client)

        assert _value(samples, "rag_processor_redis_up") == 1
        assert not any(
            name.startswith("rag_processor_redis_memory") for name, _ in samples
        )


class TestWhoCanReachIt:
    @pytest.mark.parametrize(
        "header", ["X-Forwarded-For", "CF-Connecting-IP", "CF-Ray", "Forwarded"]
    )
    def test_refused_through_a_proxy_or_tunnel(
        self, client: TestClient, header: str
    ) -> None:
        response = client.get("/metrics", headers={header: "203.0.113.7"})

        assert response.status_code == 404
        assert "rag_processor" not in response.text

    def test_can_be_turned_off(self, client: TestClient) -> None:
        with patch.object(settings, "metrics_enabled", new=False):
            assert client.get("/metrics").status_code == 404

    def test_the_frontend_does_not_forward_it(self) -> None:
        """nginx serves the public side; it may forward only these paths."""
        config = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        locations = re.findall(
            r"^\s*location\s+(\S+)\s+(\S*?)\s*\{", config, re.MULTILINE
        )
        blocks = re.split(r"^\s*location\s", config, flags=re.MULTILINE)[1:]
        forwarded = [
            (first, second)
            for (first, second), block in zip(locations, blocks, strict=False)
            if "proxy_pass" in block.split("\n    }")[0]
        ]
        assert {"/api/", "/ws/"} <= {path for _, path in forwarded}
        for modifier, path in forwarded:
            # A regular expression or `/` could match the metrics path.
            assert modifier in {"^~", "="}, (modifier, path)
            assert not "/metrics".startswith(path), path
        assert "metrics" not in config

    def test_not_in_the_api_schema(self, client: TestClient) -> None:
        assert "/metrics" not in client.get("/openapi.json").json()["paths"]
