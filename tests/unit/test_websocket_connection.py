"""WebSocket tests that go through a real handshake.

``test_websocket_router.py`` calls the endpoint function with mocks. These tests
connect with a client, so they cover what the function alone cannot show: where
the token is read from, what a browser on another site gets, and which frames the
connection survives.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from rag_processor.main import app
from rag_processor.models.batch import Batch
from rag_processor.websocket.connection_manager import connection_manager
from rag_processor.websocket.events import (
    EventType,
    create_batch_event,
    get_event_history,
    publish_event,
)
from rag_processor.websocket.router import websocket_batch_status

if TYPE_CHECKING:
    from collections.abc import Generator
    from uuid import UUID

    import fakeredis

ROUTER = "rag_processor.websocket.router"
HEADER = "Cf-Access-Jwt-Assertion"
COOKIE = "CF_Authorization"


@pytest.fixture
def batch() -> Batch:
    """Return the batch that exists, owned by the authenticated user."""
    return Batch(
        created_by_email="user@example.com",
        created_by_user_id="user-123",
        total_files=1,
    )


@pytest.fixture(autouse=True)
def router_settings() -> Generator[MagicMock, None, None]:
    """Turn authentication on and allow one other origin."""
    with patch(f"{ROUTER}.settings") as mock:
        mock.cloudflare_enabled = True
        mock.cors_allowed_origins = ["https://ui.example.com"]
        yield mock


@pytest.fixture(autouse=True)
def verify_token() -> Generator[AsyncMock, None, None]:
    """Accept every token except ``bad``."""

    async def verify(token: str) -> dict[str, str]:
        if token == "bad":
            raise jwt.InvalidTokenError
        return {"email": "user@example.com", "user_id": "user-123"}

    with patch(f"{ROUTER}.verify_cloudflare_token", side_effect=verify) as mock:
        yield mock


@pytest.fixture(autouse=True)
def find_batch(batch: Batch) -> Generator[AsyncMock, None, None]:
    """Find ``batch`` by its ID and nothing else."""

    async def find(batch_id: object) -> tuple[Batch | None, list[object]]:
        return (batch if batch_id == batch.batch_id else None), []

    with patch(f"{ROUTER}.get_batch_status_async", side_effect=find) as mock:
        yield mock


@pytest.fixture
def client() -> TestClient:
    """Create a client that addresses the service as ``testserver``."""
    return TestClient(app)


def _url(batch: Batch, query: str = "") -> str:
    return f"/ws/batch/{batch.batch_id}{query}"


def _close_code(client: TestClient, url: str, **kwargs: Any) -> int:
    """Return the close code of a connection that is accepted and then closed."""
    with (
        client.websocket_connect(url, **kwargs) as socket,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        socket.receive_json()
    return closed.value.code


class TestIdentity:
    """The token comes from where Cloudflare Access puts it."""

    @pytest.mark.parametrize(
        ("headers", "used"),
        [
            ({HEADER: "from-header"}, "from-header"),
            ({"Cookie": f"{COOKIE}=from-cookie"}, "from-cookie"),
            ({HEADER: "from-header", "Cookie": f"{COOKIE}=other"}, "from-header"),
        ],
        ids=["header", "cookie", "header-wins"],
    )
    def test_accepted(
        self,
        client: TestClient,
        batch: Batch,
        verify_token: AsyncMock,
        headers: dict[str, str],
        used: str,
    ) -> None:
        """The proxy header is used first, then the cookie browsers send."""
        with client.websocket_connect(_url(batch), headers=headers) as socket:
            assert socket.receive_json()["type"] == "connected"

        verify_token.assert_awaited_once_with(used)

    @pytest.mark.parametrize(
        ("query", "headers"),
        [
            ("", {}),
            ("?token=from-query", {}),
            ("", {HEADER: "bad"}),
            ("", {"Cookie": f"{COOKIE}=bad"}),
        ],
        ids=["no-token", "token-in-url", "invalid-header", "invalid-cookie"],
    )
    def test_refused_with_4401(
        self,
        client: TestClient,
        batch: Batch,
        find_batch: AsyncMock,
        query: str,
        headers: dict[str, str],
    ) -> None:
        """A browser only sees the close code if the handshake succeeded."""
        assert _close_code(client, _url(batch, query), headers=headers) == 4401
        find_batch.assert_not_called()

    def test_closed_when_the_token_expires(
        self, client: TestClient, batch: Batch, verify_token: AsyncMock
    ) -> None:
        """A connection must not outlive the login it was opened with."""
        verify_token.side_effect = None
        verify_token.return_value = {
            "email": "user@example.com",
            "user_id": "user-123",
            "expires_at": time.time() + 1,
        }

        with client.websocket_connect(_url(batch), headers={HEADER: "good"}) as socket:
            assert socket.receive_json()["type"] == "connected"
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()

        assert closed.value.code == 4401


class TestOrigin:
    """Browsers send cookies with cross-site WebSockets, so Origin decides."""

    @pytest.mark.parametrize(
        "origin",
        [
            None,
            "http://testserver",
            "http://testserver:80",
            "https://testserver",
            "https://ui.example.com",
        ],
    )
    def test_allowed(
        self, client: TestClient, batch: Batch, origin: str | None
    ) -> None:
        """Programs without an Origin, our own host and listed origins connect."""
        headers = {HEADER: "good"} | ({"Origin": origin} if origin else {})

        with client.websocket_connect(_url(batch), headers=headers) as socket:
            assert socket.receive_json()["type"] == "connected"

    @pytest.mark.parametrize("auth_enabled", [True, False])
    @pytest.mark.parametrize(
        "origin",
        [
            "https://evil.example",
            "http://testserver.evil.example",
            "http://testserver@evil.example",
            "http://testserver:8080",
            "http://ui.example.com",
            "null",
            "testserver",
            "http://testserver:notaport",
            "http://[",
            "",
        ],
    )
    def test_refused_before_the_handshake(
        self,
        client: TestClient,
        batch: Batch,
        router_settings: MagicMock,
        verify_token: AsyncMock,
        origin: str,
        auth_enabled: bool,
    ) -> None:
        """Another site never gets an open connection, even in local development."""
        router_settings.cloudflare_enabled = auth_enabled

        with (
            pytest.raises(WebSocketDisconnect) as refused,
            client.websocket_connect(
                _url(batch), headers={HEADER: "good", "Origin": origin}
            ),
        ):
            pytest.fail("the handshake was accepted")

        assert refused.value.code == 1008
        verify_token.assert_not_called()

    @pytest.mark.parametrize(
        ("host", "origin", "accepted"),
        [
            ("app.example.com", "https://app.example.com", True),
            ("app.example.com:443", "https://app.example.com", True),
            ("app.example.com:8000", "http://app.example.com:8000", True),
            ("APP.example.com", "https://app.example.com", True),
            ("[::1]:8000", "http://[::1]:8000", True),
            ("app.example.com:8000", "http://app.example.com", False),
            ("[::1", "http://[::1]", False),
        ],
    )
    def test_host_and_port_are_compared(
        self,
        client: TestClient,
        batch: Batch,
        host: str,
        origin: str,
        accepted: bool,
    ) -> None:
        """Default ports may be left out on either side."""
        headers = {HEADER: "good", "Host": host, "Origin": origin}
        try:
            with client.websocket_connect(_url(batch), headers=headers) as socket:
                assert socket.receive_json()["type"] == "connected"
        except WebSocketDisconnect:
            assert not accepted
        else:
            assert accepted


class TestBatchAccess:
    """Whether a batch exists is not revealed to people who do not own it."""

    def test_unknown_batch(self, client: TestClient) -> None:
        """An unknown batch closes with 4404."""
        url = f"/ws/batch/{uuid4()}"

        assert _close_code(client, url, headers={HEADER: "good"}) == 4404

    def test_batch_of_someone_else(self, client: TestClient, batch: Batch) -> None:
        """Someone else's batch looks exactly like an unknown one."""
        batch.created_by_user_id = "someone-else"

        assert _close_code(client, _url(batch), headers={HEADER: "good"}) == 4404


class TestFrames:
    """No frame a client can send may end the connection."""

    @pytest.mark.parametrize(
        "frame",
        [
            "not json",
            "",
            "[]",
            "1",
            "null",
            "[" * 200_000,
            "9" * 5_000,
            b"\x00\xff",
            b'{"type":"ping"}',
        ],
        ids=[
            "text",
            "empty",
            "array",
            "number",
            "null",
            "deeply-nested",
            "huge-number",
            "binary",
            "binary-json",
        ],
    )
    def test_malformed_frame_gets_an_error(
        self, client: TestClient, batch: Batch, frame: str | bytes
    ) -> None:
        """The client is told, and the connection still works afterwards."""
        with client.websocket_connect(_url(batch), headers={HEADER: "good"}) as socket:
            assert socket.receive_json()["type"] == "connected"
            if isinstance(frame, bytes):
                socket.send_bytes(frame)
            else:
                socket.send_text(frame)
            assert socket.receive_json() == {
                "type": "error",
                "message": "Messages must be JSON objects sent as text",
            }
            socket.send_json({"type": "ping", "timestamp": 5})
            assert socket.receive_json() == {"type": "pong", "timestamp": 5}

    def test_ping_echoes_numbers_only(self, client: TestClient, batch: Batch) -> None:
        """Text that has no UTF-8 form cannot be sent back, so it is not tried."""
        with client.websocket_connect(_url(batch), headers={HEADER: "good"}) as socket:
            socket.receive_json()
            socket.send_text('{"type": "ping", "timestamp": "\\ud800"}')
            assert socket.receive_json() == {"type": "pong", "timestamp": None}


class TestReplay:
    """A reconnecting client ends up with every event that is still stored."""

    @pytest.fixture
    def published(self, batch: Batch, event_redis: fakeredis.FakeRedis) -> list[str]:
        """Publish three events and return their IDs."""
        events = [
            create_batch_event(EventType.BATCH_CREATED, batch.batch_id, "processing")
            for _ in range(3)
        ]
        for event in events:
            publish_event(event)
        return [str(event.event_id) for event in events]

    @pytest.mark.parametrize(
        ("last_seen", "expected"), [(0, [1, 2]), (2, []), (None, [0, 1, 2])]
    )
    def test_events_after_the_last_one_seen(
        self,
        client: TestClient,
        batch: Batch,
        published: list[str],
        last_seen: int | None,
        expected: list[int],
    ) -> None:
        """An ID that is no longer stored means events were missed, so send all."""
        last_event_id = str(uuid4()) if last_seen is None else published[last_seen]
        received: list[str] = []

        with client.websocket_connect(
            _url(batch, f"?last_event_id={last_event_id}"), headers={HEADER: "good"}
        ) as socket:
            assert socket.receive_json()["type"] == "connected"
            socket.send_json({"type": "ping", "timestamp": 1})
            while "event_id" in (message := socket.receive_json()):
                received.append(message["event_id"])

        assert received == [published[i] for i in expected]

    @pytest.mark.asyncio
    async def test_live_events_wait_for_the_replay(
        self, batch: Batch, published: list[str]
    ) -> None:
        """Events that arrive during the replay are sent after it, and only once."""
        socket = AsyncMock(spec=WebSocket, application_state=WebSocketState.CONNECTED)

        async def relay_new_event() -> None:
            """Do what a worker and the event bridge do together."""
            publish_event(
                create_batch_event(EventType.JOB_QUEUED, batch.batch_id, "queued")
            )
            await connection_manager.broadcast(
                batch.batch_id, get_event_history(batch.batch_id)[-1]
            )

        async def read_history(batch_id: UUID) -> list[dict[str, Any]]:
            await relay_new_event()
            history = get_event_history(batch_id)
            await relay_new_event()
            return history

        async def message_loop(_: WebSocket) -> None:
            await relay_new_event()

        with (
            patch(f"{ROUTER}.get_event_history_async", read_history),
            patch(f"{ROUTER}._websocket_message_loop", message_loop),
        ):
            await websocket_batch_status(
                socket,
                batch.batch_id,
                cf_access_token="good",
                last_event_id=published[0],
            )

        sent = [call.args[0] for call in socket.send_json.await_args_list]
        assert [m.get("sequence", m.get("type")) for m in sent] == [
            "connected",
            *[2, 3, 4, 5, 6],
        ]
