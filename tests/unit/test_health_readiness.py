"""Tests for the readiness probe: real Redis check + schema-consistent 503."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from rag_processor import __version__
from rag_processor.api.health import (
    ReadinessStatus,
    check_event_bridge,
    check_redis,
    readiness,
)
from rag_processor.main import create_app
from rag_processor.websocket.bridge import EventBridge


def _probe(bridge: object = None) -> MagicMock:
    """A readiness request to an app holding this event bridge."""
    request = MagicMock()
    request.app.state = SimpleNamespace(event_bridge=bridge)
    return request


def _redis_client(*, ping_result: object = True) -> MagicMock:
    client = MagicMock()
    client.ping.return_value = ping_result
    return client


class TestCheckRedis:
    @pytest.mark.asyncio
    async def test_healthy_when_ping_succeeds(self) -> None:
        with patch(
            "rag_processor.core.redis.get_redis_client",
            return_value=_redis_client(ping_result=True),
        ):
            check = await check_redis()
        assert check.name == "redis"
        assert check.healthy is True

    @pytest.mark.asyncio
    async def test_unhealthy_when_ping_raises(self) -> None:
        client = MagicMock()
        client.ping.side_effect = ConnectionError("refused")
        with patch("rag_processor.core.redis.get_redis_client", return_value=client):
            check = await check_redis()
        assert check.healthy is False
        assert check.message == "Redis unreachable"

    @pytest.mark.asyncio
    async def test_the_public_message_hides_the_server_address(self) -> None:
        client = MagicMock()
        client.ping.side_effect = ConnectionError(
            "Error 111 connecting to redis.internal:6379. Connection refused."
        )
        with patch("rag_processor.core.redis.get_redis_client", return_value=client):
            check = await check_redis()
        assert "redis.internal" not in check.model_dump_json()


class TestCheckEventBridge:
    @pytest.mark.parametrize("connected", [True, False])
    def test_follows_the_subscription(self, connected: bool) -> None:
        bridge = EventBridge()
        bridge._connected = connected
        assert check_event_bridge(_probe(bridge)).healthy is connected

    def test_an_app_without_a_bridge_is_not_subscribed(self) -> None:
        assert check_event_bridge(_probe()).healthy is False


class TestHealthAlias:
    @pytest.mark.parametrize("path", ["/health", "/health/"])
    def test_answers_without_a_redirect(self, path: str) -> None:
        response = TestClient(create_app()).get(path, follow_redirects=False)
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert "python_version" not in response.json()


class TestReadiness:
    @pytest.mark.asyncio
    async def test_ready_when_redis_healthy(self) -> None:
        with patch(
            "rag_processor.core.redis.get_redis_client",
            return_value=_redis_client(ping_result=True),
        ):
            result = await readiness(_probe())
        assert result.status == "ready"
        assert any(c.name == "redis" and c.healthy for c in result.checks)

    @pytest.mark.asyncio
    async def test_a_disconnected_event_bridge_does_not_fail_the_probe(self) -> None:
        with (
            patch(
                "rag_processor.core.redis.get_redis_client",
                return_value=_redis_client(),
            ),
            patch("rag_processor.api.health.settings") as mock_settings,
        ):
            mock_settings.readiness_require_redis = True
            result = await readiness(_probe(EventBridge()))
        assert result.status == "ready"
        assert any(c.name == "event_bridge" and not c.healthy for c in result.checks)

    @pytest.mark.asyncio
    async def test_returns_ready_when_redis_down_but_not_required(self) -> None:
        client = MagicMock()
        client.ping.side_effect = ConnectionError("refused")
        with (
            patch("rag_processor.core.redis.get_redis_client", return_value=client),
            patch("rag_processor.api.health.settings") as mock_settings,
        ):
            mock_settings.readiness_require_redis = False
            result = await readiness(_probe())
        # Truthful check (unhealthy) but probe still ready since Redis not required.
        assert result.status == "ready"
        assert any(c.name == "redis" and not c.healthy for c in result.checks)

    @pytest.mark.asyncio
    async def test_503_with_schema_body_when_required_redis_down(self) -> None:
        client = MagicMock()
        client.ping.side_effect = ConnectionError("refused")
        with (
            patch("rag_processor.core.redis.get_redis_client", return_value=client),
            patch("rag_processor.api.health.settings") as mock_settings,
        ):
            mock_settings.readiness_require_redis = True
            with pytest.raises(HTTPException) as exc:
                await readiness(_probe())

        assert exc.value.status_code == 503
        # The 503 body must conform to the ReadinessStatus schema (L5).
        detail = exc.value.detail
        assert ReadinessStatus.model_validate(detail).status == "unavailable"


class TestUploadsAvailable:
    """What the web page needs to know: would an upload work now?"""

    @pytest.mark.parametrize(
        ("redis_up", "enqueue_enabled", "available"),
        [
            (True, True, True),
            (False, True, False),
            # Without queueing, uploads do not need Redis
            (False, False, True),
        ],
    )
    @pytest.mark.parametrize("require_redis", [True, False])
    @pytest.mark.asyncio
    async def test_report_says_whether_uploads_work(
        self,
        redis_up: bool,
        enqueue_enabled: bool,
        available: bool,
        require_redis: bool,
    ) -> None:
        client = _redis_client()
        if not redis_up:
            client.ping.side_effect = ConnectionError("refused")
        with (
            patch("rag_processor.core.redis.get_redis_client", return_value=client),
            patch("rag_processor.api.health.settings") as mock_settings,
        ):
            mock_settings.readiness_require_redis = require_redis
            mock_settings.enqueue_enabled = enqueue_enabled
            try:
                report = (await readiness(_probe())).model_dump()
            except HTTPException as exc:
                report = exc.detail

        assert report["uploads_available"] is available
        assert report["version"] == __version__
