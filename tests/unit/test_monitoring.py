"""The example dashboard and alert rules only use metrics the gateway serves."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pytest
import yaml
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from rag_processor import metrics
from rag_processor.core.config import settings
from rag_processor.main import create_app
from rag_processor.queue import roster

MONITORING = Path(__file__).resolve().parents[2] / "monitoring"
DASHBOARD = MONITORING / "grafana" / "rag-processor-dashboard.json"
ALERTS = MONITORING / "alerts.yml"

# PromQL words that are not metric names and are not followed by a bracket.
_KEYWORDS = {"and", "or", "unless", "bool", "offset", "by", "without"}


def _dashboard_queries() -> list[str]:
    panels = json.loads(DASHBOARD.read_text(encoding="utf-8"))["panels"]
    return [target["expr"] for panel in panels for target in panel["targets"]]


def _alert_queries() -> list[str]:
    groups = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["groups"]
    return [rule["expr"] for group in groups for rule in group["rules"]]


def _metric_names(query: str) -> set[str]:
    """Return the metric names a PromQL query selects."""
    # Drop strings, label matchers, ranges and lists of grouping labels.
    bare = re.sub(r'"(?:\\.|[^"\\])*"', "", query)
    bare = re.sub(r"\{[^{}]*\}|\[[^\[\]]*\]", "", bare)
    bare = re.sub(r"\b(by|without|on|ignoring)\s*\([^()]*\)", " ", bare)
    words = re.finditer(r"(?<![\w.$])([a-zA-Z_:][a-zA-Z0-9_:]*)\s*(\()?", bare)
    return {
        word.group(1)
        for word in words
        # A word followed by a bracket is a function or an aggregation.
        if not word.group(2) and word.group(1) not in _KEYWORDS
    }


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> set[str]:
    """Every sample name a gateway with a queue and some traffic serves."""
    text = fakeredis.FakeRedis(decode_responses=True)
    # fakeredis has no INFO
    text.info = lambda *_: {"used_memory": 1000, "maxmemory": 2000}
    data = str(tmp_path_factory.mktemp("data"))
    roster.sign_on(text, roster.Member("high", "box", 1))
    with (
        patch.object(settings, "enqueue_enabled", new=True),
        patch.object(settings, "upload_dir", new=data),
        patch.object(settings, "result_dir", new=data),
        patch.object(metrics, "_redis_client", return_value=text),
    ):
        for collector in list(metrics.REGISTRY._collector_to_names):
            if isinstance(collector, metrics.QueueCollector):
                collector._client = None
        client = TestClient(create_app())
        client.get("/health/live")
        body = client.get("/metrics").text
    for collector in list(metrics.REGISTRY._collector_to_names):
        if isinstance(collector, metrics.QueueCollector):
            collector._client = None
    return {
        sample.name
        for family in text_string_to_metric_families(body)
        for sample in family.samples
    }


@pytest.mark.parametrize(
    ("query", "names"),
    [
        ("up", {"up"}),
        ('absent(up{job="x"} == 1)', {"up"}),
        ("sum by (le, route) (rate(a_bucket[5m])) > 0 and b >= 4", {"a_bucket", "b"}),
        (
            'max(increase(c_total{e="by (x)"}[15m])) / max without (y) (d)',
            {"c_total", "d"},
        ),
    ],
)
def test_metric_names_are_found(query: str, names: set[str]) -> None:
    assert _metric_names(query) == names


@pytest.mark.parametrize("query", _dashboard_queries() + _alert_queries())
def test_queries_name_metrics_that_exist(query: str, served: set[str]) -> None:
    names = _metric_names(query)

    assert names, "no metric found in the query"
    # Prometheus itself records `up` for each target.
    assert names <= served | {"up"}, names - served


def test_the_dashboard_shows_queue_depth_and_failure_rate() -> None:
    queries = " ".join(_dashboard_queries())

    assert "rag_processor_queue_depth" in queries
    assert 'rag_processor_jobs_finished_total{outcome="failed"}' in queries


def test_an_alert_watches_the_free_disk_space() -> None:
    groups = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["groups"]
    rules = {rule["alert"]: rule for group in groups for rule in group["rules"]}

    assert _metric_names(rules["RagProcessorDiskNearlyFull"]["expr"]) == {
        "rag_processor_disk_free_bytes",
        "rag_processor_disk_size_bytes",
    }


@pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")
def test_the_alert_rules_behave_as_described() -> None:
    """`monitoring/alerts.test.yml` run by Prometheus itself."""
    promtool = shutil.which("promtool")
    assert promtool
    result = subprocess.run(  # noqa: S603 - fixed command, no user input
        [promtool, "test", "rules", "alerts.test.yml"],
        cwd=MONITORING,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_a_worker_stopped_while_starting_does_not_become_a_lost_one() -> None:
    """As process 1 it would ignore the stop, and be killed after signing on."""
    compose = yaml.safe_load(
        (MONITORING.parent / "docker-compose.yml").read_text(encoding="utf-8")
    )
    workers = [
        service
        for service in compose["services"].values()
        if "rag_processor.queue.worker" in str(service.get("command"))
    ]

    assert len(workers) == 3
    assert all(service.get("init") is True for service in workers)


def test_every_alert_is_explained_in_the_operations_guide() -> None:
    guide = (MONITORING.parent / "docs" / "guides" / "operations.md").read_text(
        encoding="utf-8"
    )
    groups = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["groups"]

    for group in groups:
        for rule in group["rules"]:
            assert f"`{rule['alert']}`" in guide
