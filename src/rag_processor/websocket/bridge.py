"""Redis pub/sub -> WebSocket bridge.

Background workers publish batch/job events to Redis pub/sub channels
(``batch:{batch_id}:events``) via :mod:`rag_processor.websocket.events`. The API
process, however, is what holds the live WebSocket connections in its in-process
:data:`~rag_processor.websocket.connection_manager.connection_manager`.

This module provides the missing link: an :class:`EventBridge` that subscribes
to the event channels and relays every message to the locally connected clients
for the relevant batch. Without it, events would be published but never reach
the browser.

Redis may be down when the API starts and may go away later. In both cases the
bridge keeps running and subscribes as soon as Redis answers, so the start order
of the two services does not matter.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any

from redis import asyncio as aioredis
from redis.exceptions import RedisError

from rag_processor.core.config import settings
from rag_processor.utils.logging import get_logger
from rag_processor.websocket.connection_manager import connection_manager

if TYPE_CHECKING:
    from redis.asyncio.client import PubSub

logger = get_logger(__name__)

# Glob pattern matching every per-batch event channel.
EVENT_CHANNEL_PATTERN = "batch:*:events"


class EventBridge:
    """Relays Redis pub/sub batch events to local WebSocket connections.

    Args:
        initial_backoff (float): Initial delay (seconds) before the first
            reconnect attempt after a listener error.
        max_backoff (float): Upper bound (seconds) on the exponential reconnect
            backoff.

    Example:
        bridge = EventBridge()
        await bridge.start()
        ...
        await bridge.stop()
    """

    def __init__(
        self,
        *,
        initial_backoff: float = 1.0,
        max_backoff: float = 30.0,
    ) -> None:
        self._redis: aioredis.Redis | None = None
        self._pubsub: PubSub | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._connected = False
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff

    @property
    def running(self) -> bool:
        """Whether the listener task is active.

        Returns:
            bool: True from :meth:`start` until :meth:`stop`, also while Redis is
            unreachable. See :attr:`connected` for whether events arrive.
        """
        return self._running

    @property
    def connected(self) -> bool:
        """Whether the bridge is subscribed to the event channels.

        Returns:
            bool: True while events published to Redis reach this process.
        """
        return self._connected

    async def start(self) -> None:
        """Begin relaying messages in a background task.

        Returns without waiting for Redis, so an unreachable broker neither
        blocks nor fails application startup. The listener subscribes when it
        can, with bounded exponential backoff (see :meth:`_listen`).
        """
        self._running = True
        self._task = asyncio.create_task(self._listen())
        self._task.add_done_callback(self._on_listener_done)
        logger.info("Event bridge started", pattern=EVENT_CHANNEL_PATTERN)

    def _on_listener_done(self, task: asyncio.Task[None]) -> None:
        """Surface an unexpected listener exit instead of failing silently.

        A normal :meth:`stop` cancels the task or lets it return after
        ``_running`` is cleared; both are expected. Any other exception means the
        listener died unexpectedly, so record it and clear both flags so that
        :attr:`running` and :attr:`connected` stop reporting a healthy state.

        Args:
            task (asyncio.Task[None]): The completed listener task.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._running = False
            self._connected = False
            logger.error(
                "Event bridge listener exited unexpectedly",
                error=repr(exc),
            )

    async def stop(self) -> None:
        """Stop relaying and release Redis resources."""
        self._running = False

        if self._task is not None:
            self._task.cancel()
            # Await the task so cancellation fully propagates. gather(...) with
            # return_exceptions=True absorbs the resulting CancelledError instead
            # of re-raising it here.
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

        await self._cleanup()
        logger.info("Event bridge stopped")

    async def _subscribe(self) -> PubSub:
        """(Re)create the Redis client/pub-sub and subscribe to the pattern.

        Returns:
            PubSub: The active pub/sub subscription.
        """
        if self._redis is None:
            self._redis = aioredis.Redis(
                host=settings.redis_host,
                port=settings.redis_port,
                password=settings.redis_password or None,
                db=settings.redis_db,
                decode_responses=True,
            )
        self._pubsub = self._redis.pubsub()
        await self._pubsub.psubscribe(EVENT_CHANNEL_PATTERN)
        self._connected = True
        logger.info("Event bridge subscribed", pattern=EVENT_CHANNEL_PATTERN)
        return self._pubsub

    async def _cleanup(self) -> None:
        """Close the pub/sub subscription and Redis connection."""
        self._connected = False
        if self._pubsub is not None:
            # Closing the connection ends the subscription. Sending PUNSUBSCRIBE
            # first would make the client reconnect, with retries, to a Redis
            # that is down, and hold up shutdown for that long.
            with contextlib.suppress(RedisError, OSError):
                await self._pubsub.aclose()
            self._pubsub = None

        if self._redis is not None:
            with contextlib.suppress(RedisError, OSError):
                await self._redis.aclose()
            self._redis = None

    async def _listen(self) -> None:
        """Subscribe, consume messages and broadcast them to WebSocket clients.

        Resilient to Redis outages: if subscribing fails or the subscription
        drops, the loop tries again with bounded exponential backoff instead of
        exiting permanently, so clients receive events once Redis is available.
        The loop ends only when :meth:`stop` is called (which cancels the task).

        # #EDGE: External Resources: a deployment without Redis keeps this loop
        # retrying for its whole lifetime.
        # #VERIFY: warn once per outage and log the repeats at debug level.

        Raises:
            asyncio.CancelledError: Re-raised when :meth:`stop` cancels the
                listener task, so cancellation propagates instead of being
                swallowed by the reconnect handler.
        """
        backoff = self._initial_backoff
        outage_logged = False
        while self._running:
            try:
                pubsub = (
                    self._pubsub
                    if self._pubsub is not None
                    else await self._subscribe()
                )
                outage_logged = False
                async for message in pubsub.listen():
                    if message.get("type") != "pmessage":
                        continue
                    try:
                        await self._relay(message.get("data"))
                    except Exception:
                        # Resilience boundary: a single bad event (or a client
                        # disconnect during broadcast) must not tear down the
                        # listener. Log and keep consuming so live delivery
                        # survives. CancelledError is a BaseException and is not
                        # caught here, so stop() still cancels cleanly.
                        logger.exception(
                            "Event bridge failed to relay a message; dropping it",
                        )
                    else:
                        # Only a cleanly relayed event resets the backoff window;
                        # a subscription ack alone is not evidence of a healthy
                        # data path.
                        backoff = self._initial_backoff
            except asyncio.CancelledError:
                raise
            except (RedisError, OSError) as e:
                if not self._running:
                    break
                log = logger.debug if outage_logged else logger.warning
                log(
                    "Event bridge cannot reach Redis; live updates are paused",
                    error=str(e),
                    retry_in_seconds=backoff,
                )
                outage_logged = True
                # Drop the broken connection so the next iteration re-subscribes.
                await self._cleanup()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self._max_backoff)

    async def _relay(self, raw: object) -> None:
        """Parse a raw pub/sub payload and broadcast it to the batch's clients.

        Args:
            raw (object): The raw ``data`` field from a pub/sub message (JSON string).
        """
        if not isinstance(raw, str):
            return

        try:
            parsed: object = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Event bridge received malformed event payload")
            return

        # A syntactically valid JSON document can still decode to a non-object
        # (number, array, string, null). Guard before treating it as a mapping so
        # a stray payload cannot raise AttributeError and kill the listener task.
        if not isinstance(parsed, dict):
            logger.warning("Event bridge received non-object event payload")
            return
        event: dict[str, Any] = parsed

        batch_id = event.get("batch_id")
        if not batch_id:
            return

        await connection_manager.broadcast(str(batch_id), event)
