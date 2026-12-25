"""The example dashboard and alert rules only use metrics the gateway serves."""

from __future__ import annotations

import json
import re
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
def served() -> set[str]:
    """Every sample name a gateway with a queue and some traffic serves."""
    text = fakeredis.FakeRedis(decode_responses=True)
    with (
        patch.object(settings, "enqueue_enabled", new=True),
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


def test_every_alert_is_explained_in_the_operations_guide() -> None:
    guide = (MONITORING.parent / "docs" / "guides" / "operations.md").read_text(
        encoding="utf-8"
    )
    groups = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["groups"]

    for group in groups:
        for rule in group["rules"]:
            assert f"`{rule['alert']}`" in guide
