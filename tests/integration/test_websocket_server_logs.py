"""What a real server writes to its log for WebSocket upgrades.

Starlette's test client skips the server, so these tests run uvicorn itself.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

import pytest
import uvicorn
from fastapi import FastAPI, WebSocket
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from rag_processor.middleware import RateLimitMiddleware, redact_tokens_in_server_logs

if TYPE_CHECKING:
    from collections.abc import Iterator

SERVER_LOGGERS = ("uvicorn.access", "uvicorn.error")


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def server_log() -> Iterator[_Records]:
    handler = _Records()
    loggers = [logging.getLogger(name) for name in SERVER_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    yield handler
    for logger, level in zip(loggers, levels, strict=True):
        logger.removeHandler(handler)
        logger.setLevel(level)


@pytest.fixture
def address() -> Iterator[str]:
    """Serve a WebSocket route that allows one upgrade per minute.

    Yields:
        str: Host and port of the running server.
    """
    app = FastAPI()

    @app.websocket("/ws")
    async def accept(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.close()

    app.add_middleware(RateLimitMiddleware, requests_per_minute=1)
    redact_tokens_in_server_logs()
    server = uvicorn.Server(
        uvicorn.Config(app, port=0, log_config=None, lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.mark.integration
def test_refused_upgrades_log_no_errors_and_no_tokens(
    address: str, server_log: _Records
) -> None:
    url = f"ws://{address}/ws?token=header.claims.signature&last_event_id=7"
    with connect(url, proxy=None) as socket:
        socket.close()
    for _ in range(3):
        with pytest.raises(InvalidStatus) as refused, connect(url, proxy=None):
            pass
        assert refused.value.response.status_code == 403
    # The server logs the end of a refused upgrade after the client has seen it.
    time.sleep(0.2)

    messages = [record.getMessage() for record in server_log.records]
    errors = [r.getMessage() for r in server_log.records if r.levelno >= logging.ERROR]
    assert errors == []
    upgrades = [message for message in messages if '"WebSocket /ws' in message]
    assert upgrades
    assert all("?token=[redacted]&last_event_id=7" in line for line in upgrades)
    assert not any("claims" in message for message in messages)
