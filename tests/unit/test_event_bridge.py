"""Unit tests for the Redis pub/sub -> WebSocket :class:`EventBridge`.

These tests verify the bridge correctly relays well-formed events to the
connection manager, ignores malformed/irrelevant payloads, and starts/stops
gracefully even when Redis is unavailable.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from rag_processor.websocket.bridge import EventBridge

if TYPE_CHECKING:
    from collections.abc import Callable


async def _until(condition: Callable[[], bool]) -> None:
    """Wait for the listener task to reach a state, for at most two seconds."""
    async with asyncio.timeout(2):
        while not condition():  # noqa: ASYNC110 - the bridge sets no event
            await asyncio.sleep(0.005)


@pytest.mark.unit
class TestEventBridgeRelay:
    """Tests for payload parsing and relaying to the connection manager."""

    @pytest.mark.asyncio
    async def test_relay_broadcasts_well_formed_event(self) -> None:
        """A valid event payload is broadcast to its batch's connections."""
        bridge = EventBridge()
        event = {
            "event_type": "job_completed",
            "batch_id": "11111111-1111-1111-1111-111111111111",
            "job_id": "22222222-2222-2222-2222-222222222222",
            "status": "completed",
            "data": {"filename": "doc.pdf"},
        }

        with patch(
            "rag_processor.websocket.bridge.connection_manager.broadcast",
            new=AsyncMock(return_value=1),
        ) as mock_broadcast:
            await bridge._relay(json.dumps(event))

        mock_broadcast.assert_awaited_once()
        args = mock_broadcast.await_args.args
        assert args[0] == event["batch_id"]
        assert args[1]["event_type"] == "job_completed"

    @pytest.mark.asyncio
    async def test_relay_ignores_non_string_payload(self) -> None:
        """Non-string payloads (e.g. None) are ignored without broadcasting."""
        bridge = EventBridge()
        with patch(
            "rag_processor.websocket.bridge.connection_manager.broadcast",
            new=AsyncMock(),
        ) as mock_broadcast:
            await bridge._relay(None)

        mock_broadcast.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_relay_ignores_malformed_json(self) -> None:
        """Malformed JSON is logged and ignored, never broadcast."""
        bridge = EventBridge()
        with patch(
            "rag_processor.websocket.bridge.connection_manager.broadcast",
            new=AsyncMock(),
        ) as mock_broadcast:
            await bridge._relay("{not valid json")

        mock_broadcast.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_relay_ignores_event_without_batch_id(self) -> None:
        """An event lacking a batch_id cannot be routed and is dropped."""
        bridge = EventBridge()
        with patch(
            "rag_processor.websocket.bridge.connection_manager.broadcast",
            new=AsyncMock(),
        ) as mock_broadcast:
            await bridge._relay(json.dumps({"status": "ok"}))

        mock_broadcast.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            json.dumps([1, 2, 3]),
            json.dumps(5),
            json.dumps("just a string"),
            json.dumps(None),
        ],
    )
    async def test_relay_ignores_valid_non_dict_json(self, payload: str) -> None:
        """Valid JSON that is not an object is dropped without raising.

        Regression: json.loads can return a list/int/str/None; calling .get()
        on those raises AttributeError, which is not caught by the listener and
        would permanently kill it. The relay must drop non-object payloads.
        """
        bridge = EventBridge()
        with patch(
            "rag_processor.websocket.bridge.connection_manager.broadcast",
            new=AsyncMock(),
        ) as mock_broadcast:
            # Must not raise.
            await bridge._relay(payload)

        mock_broadcast.assert_not_awaited()


@pytest.mark.unit
class TestEventBridgeLifecycle:
    """Tests for graceful start/stop behavior."""

    @pytest.mark.asyncio
    async def test_redis_down_at_start_up_is_recovered_from(self) -> None:
        """The API may start before Redis; live updates begin once it answers."""
        from fakeredis import FakeServer
        from fakeredis.aioredis import FakeRedis

        server = FakeServer()
        server.connected = False

        with (
            patch(
                "rag_processor.websocket.bridge.aioredis.Redis",
                side_effect=lambda **_: FakeRedis(server=server, decode_responses=True),
            ),
            patch(
                "rag_processor.websocket.bridge.connection_manager.broadcast",
                new=AsyncMock(return_value=1),
            ) as mock_broadcast,
        ):
            bridge = EventBridge(initial_backoff=0.01, max_backoff=0.01)
            await bridge.start()
            await asyncio.sleep(0.05)
            assert bridge.running is True
            assert bridge.connected is False

            server.connected = True
            await _until(lambda: bridge.connected)

            publisher = FakeRedis(server=server, decode_responses=True)
            await publisher.publish(
                "batch:late:events", json.dumps({"batch_id": "late"})
            )
            await _until(lambda: mock_broadcast.await_count == 1)
            await publisher.aclose()
            await bridge.stop()

        assert mock_broadcast.await_args.args[0] == "late"
        assert bridge.connected is False

    @pytest.mark.asyncio
    async def test_stop_does_not_wait_for_the_backoff(self) -> None:
        from fakeredis import FakeServer
        from fakeredis.aioredis import FakeRedis

        server = FakeServer()
        server.connected = False

        with patch(
            "rag_processor.websocket.bridge.aioredis.Redis",
            side_effect=lambda **_: FakeRedis(server=server, decode_responses=True),
        ):
            bridge = EventBridge(initial_backoff=60, max_backoff=60)
            await bridge.start()
            await asyncio.sleep(0.05)
            async with asyncio.timeout(1):
                await bridge.stop()

        assert bridge.running is False

    @pytest.mark.asyncio
    async def test_start_listen_relay_stop_end_to_end(self) -> None:
        """A published event is consumed by the listener and broadcast, then stop() cleans up."""
        from fakeredis import FakeServer
        from fakeredis.aioredis import FakeRedis

        server = FakeServer()

        def _fake_redis(*_args: object, **_kwargs: object) -> FakeRedis:
            return FakeRedis(server=server, decode_responses=True)

        with (
            patch(
                "rag_processor.websocket.bridge.aioredis.Redis",
                side_effect=_fake_redis,
            ),
            patch(
                "rag_processor.websocket.bridge.connection_manager.broadcast",
                new=AsyncMock(return_value=1),
            ) as mock_broadcast,
        ):
            bridge = EventBridge()
            await bridge.start()
            assert bridge.running is True
            await _until(lambda: bridge.connected)

            publisher = FakeRedis(server=server, decode_responses=True)
            await publisher.publish(
                "batch:xyz:events",
                json.dumps({"batch_id": "xyz", "event_type": "job_completed"}),
            )

            # Give the listener task time to receive and relay the message.
            for _ in range(50):
                if mock_broadcast.await_count:
                    break
                await asyncio.sleep(0.02)

            await publisher.aclose()
            await bridge.stop()

        mock_broadcast.assert_awaited()
        assert mock_broadcast.await_args.args[0] == "xyz"
        assert bridge.running is False

    @pytest.mark.asyncio
    async def test_listen_reconnects_after_transient_error(self) -> None:
        """A transient listener error triggers re-subscribe and resumed relaying."""
        from redis.exceptions import ConnectionError as RedisConnectionError

        bridge = EventBridge(initial_backoff=0, max_backoff=0)
        bridge._running = True

        class _FlakyPubSub:
            """First listen() drops the connection; the second relays one event."""

            def __init__(self) -> None:
                self.attempt = 0

            async def listen(self):
                self.attempt += 1
                if self.attempt == 1:
                    raise RedisConnectionError("connection dropped")
                yield {
                    "type": "pmessage",
                    "data": json.dumps(
                        {"batch_id": "b1", "event_type": "job_completed"}
                    ),
                }
                # Stop the loop after the first successful relay.
                bridge._running = False

        fake = _FlakyPubSub()

        with (
            patch.object(bridge, "_subscribe", new=AsyncMock(return_value=fake)),
            patch.object(bridge, "_cleanup", new=AsyncMock()),
            patch(
                "rag_processor.websocket.bridge.connection_manager.broadcast",
                new=AsyncMock(return_value=1),
            ) as mock_broadcast,
        ):
            await bridge._listen()

        # Despite the first-attempt failure, the event was relayed after retry.
        mock_broadcast.assert_awaited_once()
        assert mock_broadcast.await_args.args[0] == "b1"
        assert fake.attempt == 2
