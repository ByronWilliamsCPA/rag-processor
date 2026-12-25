"""WebSocket connection manager.

Manages active WebSocket connections per batch for broadcasting events.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import WebSocketDisconnect

from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from uuid import UUID

    from fastapi import WebSocket

logger = get_logger(__name__)


class ConnectionManager:
    """Manages WebSocket connections grouped by batch.

    Tracks active connections per batch_id and provides
    methods to broadcast messages to all connected clients.

    Concurrency invariant (no lock by design): correctness relies on every
    read-then-write of ``self._connections`` in ``connect``/``disconnect`` being
    free of an intervening ``await``. On CPython's single-threaded event loop a
    coroutine can only be preempted at an ``await`` point, so those mutations are
    atomic with respect to other coroutines today (``connect`` awaits
    ``accept()`` *before* it mutates; ``disconnect`` is fully synchronous). The
    only awaited section is the per-client ``send_json`` in ``broadcast``, which
    is made safe by iterating a snapshot and using non-resurrecting cleanup. If
    an ``await`` is ever introduced between a read and a write of
    ``self._connections``, this invariant breaks and an ``asyncio.Lock`` becomes
    necessary.

    Example:
        manager = ConnectionManager()
        await manager.connect(websocket, batch_id)
        await manager.broadcast(batch_id, {"status": "processing"})
        manager.disconnect(websocket, batch_id)

    Initializes the connection manager with an empty connections dict.
    """

    def __init__(self) -> None:
        # Map batch_id -> set of WebSocket connections.
        #
        # A plain dict (not defaultdict) is used deliberately: defaultdict would
        # resurrect a batch key on any read-style access (e.g. during broadcast
        # cleanup), undoing a concurrent disconnect that emptied and removed it.
        self._connections: dict[str, set[WebSocket]] = {}
        # Live events kept back for connections that are still being caught up.
        self._held: dict[WebSocket, list[dict[str, Any]]] = {}

    async def connect(self, websocket: WebSocket, batch_id: UUID | str) -> None:
        """Accept a WebSocket connection and track it for the batch.

        Args:
            websocket (WebSocket): WebSocket connection to accept.
            batch_id (UUID | str): Batch identifier.
        """
        await websocket.accept()
        self.track(websocket, batch_id)

    def track(self, websocket: WebSocket, batch_id: UUID | str) -> None:
        """Track a connection that has already been accepted.

        Args:
            websocket (WebSocket): Accepted WebSocket connection.
            batch_id (UUID | str): Batch identifier.
        """
        batch_key = str(batch_id)
        # setdefault + add are synchronous, so they are atomic with respect to
        # other coroutines on the single-threaded event loop.
        self._connections.setdefault(batch_key, set()).add(websocket)

        logger.info(
            "WebSocket connected",
            batch_id=batch_key,
            total_connections=len(self._connections[batch_key]),
        )

    def hold(self, websocket: WebSocket) -> None:
        """Keep broadcasts to a connection back until ``release`` is called.

        Lets the caller send older events first. Call it before ``track``.

        Args:
            websocket (WebSocket): WebSocket connection to hold.
        """
        self._held[websocket] = []

    async def release(self, websocket: WebSocket, after: int) -> None:
        """Send the broadcasts that were held, then let new ones through.

        Args:
            websocket (WebSocket): WebSocket connection to release.
            after (int): Number of the last event the client has been sent. Held
                events up to this number are dropped.
        """
        held = self._held.get(websocket, [])
        while held:
            event = held.pop(0)
            # An event without a number comes from a worker on an older release.
            if event.get("sequence", after + 1) > after:
                await self.send_personal(websocket, event)
        # No await since the list was found empty, so nothing can be left in it.
        self._held.pop(websocket, None)

    def disconnect(self, websocket: WebSocket, batch_id: UUID | str) -> None:
        """Remove a WebSocket connection from tracking.

        Args:
            websocket (WebSocket): WebSocket connection to remove.
            batch_id (UUID | str): Batch identifier.
        """
        self._held.pop(websocket, None)
        batch_key = str(batch_id)
        connections = self._connections.get(batch_key)
        if connections is None:
            return

        connections.discard(websocket)

        # Clean up empty batch entries without recreating the key.
        if not connections:
            self._connections.pop(batch_key, None)

        logger.info(
            "WebSocket disconnected",
            batch_id=batch_key,
            remaining_connections=len(self._connections.get(batch_key, set())),
        )

    async def broadcast(
        self,
        batch_id: UUID | str,
        message: dict[str, str | int | float | bool | None],
    ) -> int:
        """Broadcast a message to all connections for a batch.

        A connection on hold gets the message when it is released.

        Args:
            batch_id (UUID | str): Batch identifier.
            message (dict[str, str | int | float | bool | None]): JSON-serializable message to send.

        Returns:
            int: Number of clients that received the message.
        """
        batch_key = str(batch_id)
        # Iterate over a snapshot, not the live set. The sends below are awaited,
        # so a concurrent connect/disconnect could otherwise mutate the set
        # mid-iteration and raise "Set changed size during iteration".
        connections = list(self._connections.get(batch_key, ()))

        if not connections:
            return 0

        sent_count = 0
        disconnected: list[WebSocket] = []

        for websocket in connections:
            if (held := self._held.get(websocket)) is not None:
                held.append(message)
                continue
            try:
                await websocket.send_json(message)
                sent_count += 1
            except (RuntimeError, OSError, WebSocketDisconnect) as e:
                # WebSocketDisconnect subclasses only Exception (not OSError), so
                # without it an abrupt client disconnect mid-broadcast would abort
                # delivery to the remaining clients and propagate to callers.
                logger.warning(
                    "Failed to send WebSocket message",
                    batch_id=batch_key,
                    error=str(e),
                )
                disconnected.append(websocket)

        # Clean up disconnected clients. Use .get (not defaultdict access) so a
        # batch already removed by a concurrent disconnect is not resurrected.
        if disconnected:
            live = self._connections.get(batch_key)
            if live is not None:
                for ws in disconnected:
                    live.discard(ws)
                if not live:
                    self._connections.pop(batch_key, None)

        logger.debug(
            "Broadcast sent",
            batch_id=batch_key,
            sent_count=sent_count,
            failed_count=len(disconnected),
        )

        return sent_count

    async def send_personal(
        self,
        websocket: WebSocket,
        message: dict[str, str | int | float | bool | None],
    ) -> bool:
        """Send a message to a specific WebSocket connection.

        Args:
            websocket (WebSocket): Target WebSocket connection.
            message (dict[str, str | int | float | bool | None]): JSON-serializable message to send.

        Returns:
            bool: True if message sent successfully, False otherwise.
        """
        try:
            await websocket.send_json(message)
        except (RuntimeError, OSError) as e:
            logger.warning("Failed to send personal message", error=str(e))
            return False
        else:
            return True

    def get_connection_count(self, batch_id: UUID | str) -> int:
        """Get the number of connections for a batch.

        Args:
            batch_id (UUID | str): Batch identifier.

        Returns:
            int: Number of active connections.
        """
        batch_key = str(batch_id)
        return len(self._connections.get(batch_key, set()))

    def get_all_batch_ids(self) -> list[str]:
        """Get all batch IDs with active connections.

        Returns:
            list[str]: List of batch IDs.
        """
        return list(self._connections.keys())

    def clear_all(self) -> None:
        """Clear all tracked connections."""
        self._connections.clear()
        self._held.clear()
        logger.warning("All WebSocket connections cleared")


# Global connection manager instance
connection_manager = ConnectionManager()
