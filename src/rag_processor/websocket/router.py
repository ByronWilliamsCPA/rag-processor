"""WebSocket router for real-time status updates.

Provides WebSocket endpoints for batch status streaming.
"""

from __future__ import annotations

import asyncio
import time
from typing import Annotated, cast
from urllib.parse import urlsplit
from uuid import UUID  # noqa: TC003 - Used at runtime by FastAPI

import jwt
from fastapi import (
    APIRouter,
    Cookie,
    Header,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)

from rag_processor.auth.cloudflare import CF_ACCESS_JWT_HEADER, verify_cloudflare_token
from rag_processor.auth.dependencies import batch_is_owned_by
from rag_processor.core.config import settings
from rag_processor.queue.jobs import get_batch_status_async
from rag_processor.utils.logging import get_logger
from rag_processor.websocket.connection_manager import connection_manager
from rag_processor.websocket.events import get_event_history_async

logger = get_logger(__name__)

router = APIRouter(tags=["websocket"])

# Close codes for reasons the client has to act on. Browsers report a refused
# handshake as a plain network error, so these are sent after accepting it.
WS_UNAUTHENTICATED = 4401
WS_BATCH_NOT_FOUND = 4404

# Cookie in which Cloudflare Access keeps the same JWT in the user's browser.
CF_ACCESS_JWT_COOKIE = "CF_Authorization"

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_is_allowed(origin: str | None, host: str | None) -> bool:
    """Check whether a page on ``origin`` may open a connection.

    # #CRITICAL: Security: browsers let any site open a WebSocket to this service
    # and send the user's Cloudflare cookie along, and CORS does not apply. The
    # Origin header is the only thing that tells such a connection apart.
    # #VERIFY: browsers always send Origin and scripts cannot change it. Programs
    # that are not browsers may leave it out; they carry no ambient login.
    # #ASSUME: External Resources: the reverse proxy passes the public Host on.
    # #VERIFY: if it does not, list the public origin in
    # RAG_PROCESSOR_CORS_ALLOWED_ORIGINS. X-Forwarded-Host is not used, because
    # nothing guarantees that a proxy set it.

    Args:
        origin (str | None): Origin header.
        host (str | None): Host header.

    Returns:
        bool: True without an Origin, for the service's own host, and for origins
        in ``cors_allowed_origins``.
    """
    if origin is None or origin in settings.cors_allowed_origins:
        return True
    try:
        page = urlsplit(origin)
        service = urlsplit(f"//{host}")
        default_port = _DEFAULT_PORTS[page.scheme]
        page_address = (page.hostname, page.port or default_port)
        service_address = (service.hostname, service.port or default_port)
    except (KeyError, ValueError):
        return False
    return page_address == service_address


def _seconds_until_expiry(token: str | None) -> float | None:
    """Return how long a verified token remains valid.

    Args:
        token (str | None): Token that ``verify_ws_token`` has accepted.

    Returns:
        float | None: Seconds left, or None if authentication is off or the token
        has no expiry.
    """
    if token is None or not settings.cloudflare_enabled:
        return None
    try:
        # The signature was checked a moment ago. This only reads one more claim.
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError:
        return None
    expires_at = claims.get("exp")
    return None if expires_at is None else float(expires_at) - time.time()


async def verify_ws_token(token: str | None) -> dict[str, str] | None:
    """Verify WebSocket authentication token.

    Args:
        token (str | None): Cloudflare Access JWT sent with the handshake.

    Returns:
        dict[str, str] | None: User info dict if valid, None otherwise.
    """
    if not settings.cloudflare_enabled:
        # Bypass mode. The returned identity MUST match
        # CloudflareAuthMiddleware._get_bypass_user() so that a batch created
        # over HTTP in dev mode can be subscribed to over WebSocket. (Previously
        # this returned "anonymous@local" / "local" which broke ownership
        # checks after batch_is_owned_by was introduced.) Mirror the middleware's
        # CRITICAL log so production misconfiguration is loud on every WS upgrade.
        logger.critical(
            "Cloudflare auth is DISABLED - WebSocket upgrade authenticated "
            "as bypass user. This must only be used for local development.",
        )
        return {"email": "dev@localhost", "user_id": "dev-user-001"}

    if not token:
        return None

    try:
        # Verify token with Cloudflare.
        return await verify_cloudflare_token(token)
    except (jwt.InvalidTokenError, jwt.ExpiredSignatureError) as e:
        logger.warning("WebSocket token verification failed", error=str(e))
        return None
    except Exception as e:  # noqa: BLE001
        # JWKS fetch failures (httpx.ConnectError, TimeoutException,
        # HTTPStatusError) and json.JSONDecodeError aren't JWT exceptions and
        # would otherwise propagate, closing the WS with 1011 (internal error)
        # instead of 4401 (unauthenticated). Mirror the HTTP middleware which
        # already handles this with a broad except.
        logger.warning("WebSocket token verification error", error=str(e))
        return None


async def _replay_events(
    websocket: WebSocket,
    batch_id: UUID,
    last_event_id: str,
) -> None:
    """Replay missed events to a reconnecting client.

    Sends everything that is stored if the last event is not in the history: more
    events were missed than are kept, or the history has expired. Then sends the
    live events that arrived in the meantime.

    Args:
        websocket (WebSocket): WebSocket connection.
        batch_id (UUID): Batch identifier.
        last_event_id (str): Last event ID received by client.
    """
    # Non-blocking read via the shared async wrapper (offloads the sync Redis
    # call off the event loop); see websocket.events.
    history = await get_event_history_async(batch_id)
    event_ids = [event.get("event_id") for event in history]
    start = event_ids.index(last_event_id) + 1 if last_event_id in event_ids else 0
    for event in history[start:]:
        await connection_manager.send_personal(websocket, event)
    last_sequence = history[-1].get("sequence", 0) if history else 0
    await connection_manager.release(websocket, after=last_sequence)


async def _handle_client_message(websocket: WebSocket, data: object) -> None:
    """Handle incoming message from client.

    Args:
        websocket (WebSocket): WebSocket connection.
        data (object): Decoded JSON from the client, or None if it was not JSON.
    """
    if not isinstance(data, dict):
        await connection_manager.send_personal(
            websocket,
            {
                "type": "error",
                "message": "Messages must be JSON objects sent as text",
            },
        )
        return

    # Handle ping
    message = cast("dict[str, object]", data)
    if message.get("type") == "ping":
        # Only a number is echoed. JSON can carry strings that have no UTF-8 form,
        # and sending one back would end the connection.
        timestamp = message.get("timestamp")
        await connection_manager.send_personal(
            websocket,
            {
                "type": "pong",
                "timestamp": timestamp if isinstance(timestamp, int | float) else None,
            },
        )


async def _receive_json(websocket: WebSocket) -> object:
    """Receive one message, tolerating frames that do not contain JSON.

    Args:
        websocket (WebSocket): WebSocket connection.

    Returns:
        object: The decoded JSON value, or None if the frame has none.
    """
    try:
        return await websocket.receive_json()
    except (KeyError, TypeError, ValueError, RecursionError):
        # Binary frame, invalid JSON, or JSON nested too deeply to decode.
        return None


async def _websocket_message_loop(websocket: WebSocket) -> None:
    """Main message loop for WebSocket connection.

    Args:
        websocket (WebSocket): WebSocket connection.
    """
    while True:
        try:
            # Wait for messages (client can send ping or other commands)
            data = await asyncio.wait_for(
                _receive_json(websocket),
                timeout=30.0,
            )
            await _handle_client_message(websocket, data)

        except TimeoutError:
            # Send keepalive ping
            try:
                await connection_manager.send_personal(
                    websocket,
                    {"type": "ping"},
                )
            except (RuntimeError, ConnectionError, OSError):
                break


async def _stream_events(
    websocket: WebSocket,
    batch_id: UUID,
    last_event_id: str | None,
) -> None:
    """Greet a registered client, catch it up and serve it until it leaves.

    Args:
        websocket (WebSocket): WebSocket connection.
        batch_id (UUID): Batch identifier.
        last_event_id (str | None): Last event ID received by client.
    """
    await connection_manager.send_personal(
        websocket,
        {
            "type": "connected",
            "batch_id": str(batch_id),
            "message": "Connected to batch status stream",
        },
    )

    # Replay missed events if last_event_id provided
    if last_event_id:
        await _replay_events(websocket, batch_id, last_event_id)

    await _websocket_message_loop(websocket)


@router.websocket("/ws/batch/{batch_id}")
async def websocket_batch_status(
    websocket: WebSocket,
    batch_id: UUID,
    *,
    cf_access_token: Annotated[str | None, Header(alias=CF_ACCESS_JWT_HEADER)] = None,
    cf_access_cookie: Annotated[str | None, Cookie(alias=CF_ACCESS_JWT_COOKIE)] = None,
    origin: Annotated[str | None, Header()] = None,
    host: Annotated[str | None, Header()] = None,
    last_event_id: Annotated[str | None, Query()] = None,
) -> None:
    """WebSocket endpoint for real-time batch status updates.

    Connect to receive job status updates for a specific batch.

    Authentication: Cloudflare Access JWT, which Cloudflare adds to the handshake as
    the `Cf-Access-Jwt-Assertion` header. The `CF_Authorization` cookie is used if
    the header is missing. A token in the URL is not accepted, because URLs end up
    in access logs and browser history.

    Close codes:

    - 1008 (handshake refused): the page's origin is not allowed.
    - 4401: no valid token, or the token has expired. Log in again.
    - 4404: the batch does not exist or belongs to someone else.

    Args:
        websocket (WebSocket): WebSocket connection.
        batch_id (UUID): Batch to subscribe to.
        cf_access_token (Annotated[str | None, Header(alias=CF_ACCESS_JWT_HEADER)]): Cloudflare Access JWT set by the proxy.
        cf_access_cookie (Annotated[str | None, Cookie(alias=CF_ACCESS_JWT_COOKIE)]): Cloudflare Access JWT from the browser.
        origin (Annotated[str | None, Header()]): Origin of the page that connects.
        host (Annotated[str | None, Header()]): Host the client addressed.
        last_event_id (Annotated[str | None, Query()]): Last received event ID for replay.
    """
    if not _origin_is_allowed(origin, host):
        logger.warning("WebSocket refused: origin not allowed", origin=origin)
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()

    # Verify authentication
    token = cf_access_token or cf_access_cookie
    user = await verify_ws_token(token)
    if user is None:
        await websocket.close(code=WS_UNAUTHENTICATED)
        return

    # Verify batch exists and the caller owns it. Treat "not found" and
    # "not authorized" identically to avoid leaking batch IDs.
    batch, _ = await get_batch_status_async(batch_id)
    if batch is None:
        await websocket.close(code=WS_BATCH_NOT_FOUND)
        return

    # Shared ownership helper. user_id-takes-precedence semantics: a matching
    # email with a mismatched user_id is NOT enough to grant access.
    requester_user_id = user.get("user_id") or None
    requester_email = user.get("email") or None
    if not batch_is_owned_by(
        batch,
        requester_user_id=requester_user_id,
        requester_email=requester_email,
    ):
        # Minimal log context: opaque IDs only. Don't leak owner identity.
        logger.warning(
            "Unauthorized WebSocket batch access attempt",
            batch_id=str(batch_id),
            requester_user_id=requester_user_id,
        )
        await websocket.close(code=WS_BATCH_NOT_FOUND)
        return

    # #CRITICAL: Timing: live events reach a client only once it is registered.
    # #VERIFY: register before the "connected" message and the replay, so an event
    # published in between arrives twice at worst, never not at all. Live events
    # are held until the replay is done, because clients skip lower numbers.
    if last_event_id:
        connection_manager.hold(websocket)
    await connection_manager.connect(websocket, batch_id)

    logger.info(
        "WebSocket connection established",
        batch_id=str(batch_id),
        requester_user_id=requester_user_id,
    )

    try:
        async with asyncio.timeout(_seconds_until_expiry(token)):
            await _stream_events(websocket, batch_id, last_event_id)

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected", batch_id=str(batch_id))
    except TimeoutError:
        logger.info("WebSocket closed: login expired", batch_id=str(batch_id))
        await websocket.close(code=WS_UNAUTHENTICATED)
    except (RuntimeError, ConnectionError, OSError) as e:
        logger.exception("WebSocket error", batch_id=str(batch_id), error=str(e))
    finally:
        connection_manager.disconnect(websocket, batch_id)
