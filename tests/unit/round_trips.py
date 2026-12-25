"""Watch what a test sends to Redis, one round trip at a time.

A pipeline or script is one round trip. The count does not depend on how the
caller talks to Redis, so a test can use it to interrupt an operation between any
two of its steps, or to check that its cost does not grow with the data.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from redis.connection import AbstractConnection

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@contextmanager
def round_trips(
    before_each: Callable[[int], None] | None = None,
) -> Iterator[list[int]]:
    """Count round trips, and optionally act before each of them.

    What `before_each` itself sends is neither counted nor interrupted.

    Args:
        before_each (Callable[[int], None] | None): Called with the number of the
            round trip that is about to be made, starting at 1.

    Yields:
        list[int]: One element, the number of round trips so far.
    """
    send = AbstractConnection.send_packed_command
    sent = [0]
    acting = False

    def counted(connection: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal acting
        if not acting:
            sent[0] += 1
            if before_each is not None:
                acting = True
                try:
                    before_each(sent[0])
                finally:
                    acting = False
        return send(connection, *args, **kwargs)

    with patch.object(AbstractConnection, "send_packed_command", counted):
        yield sent
