"""The time estimate against the real gateway, worker and RQ, with known durations.

See `conftest.py` for what runs. The stand-ins take as long as a test says, so
what the estimate promised can be compared with when the batch was done. The
files are PNG images of sizes that no other test uses, because the gateway
learns durations from every run it has seen.
"""

from __future__ import annotations

import time
import uuid
import zlib
from typing import TYPE_CHECKING, Any

import pytest

from rag_processor.queue.estimate import MIN_RUNS
from tests.e2e.conftest import wait_for
from tests.e2e.test_full_flow import finished_batch, upload

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx

    from tests.e2e.conftest import Stack

pytestmark = pytest.mark.integration

PNG = "image/png"
# What a stand-in takes per file.
SECONDS = 1.0
# Lenient, for a busy CI machine: this checks that the chain works, not the
# precision of the estimate.
TOLERANCE = 3.0


def png(size: int) -> bytes:
    """Build a one-pixel PNG of a chosen size.

    Args:
        size (int): Bytes, padded after the image.

    Returns:
        bytes: The file.
    """

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return len(data).to_bytes(4) + body + zlib.crc32(body).to_bytes(4)

    image = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", (1).to_bytes(4) * 2 + bytes([8, 0, 0, 0, 0]))
        + chunk(b"IDAT", zlib.compress(b"\0\0"))
        + chunk(b"IEND", b"")
    )
    return image.ljust(size, b"\0")


@pytest.fixture
def client(stack: Stack) -> Iterator[httpx.Client]:
    token = stack.access.token(f"eta-{uuid.uuid4().hex[:8]}@example.com")
    with stack.client(token) as signed_in:
        yield signed_in


def _pages(stack: Stack, count: int, size: int) -> list[tuple[str, bytes, str]]:
    files = [(f"page-{uuid.uuid4().hex[:8]}.png", png(size), PNG) for _ in range(count)]
    for name, _, _ in files:
        stack.doc.take(name, SECONDS)
    return files


def test_a_running_batch_says_how_long_is_left(
    stack: Stack, client: httpx.Client
) -> None:
    learnt, _ = upload(client, *_pages(stack, MIN_RUNS, 1_000_000))
    assert finished_batch(stack, client, learnt)[0] == "completed"

    batch_id, _ = upload(client, *_pages(stack, 4, 1_000_000))

    def estimated() -> tuple[float, dict[str, Any]] | None:
        batch = client.get(f"/api/v1/batch/{batch_id}").json()
        left = batch["time_remaining"]
        return (time.monotonic(), left) if left else None

    asked_at, left = wait_for("an estimate", estimated)
    assert finished_batch(stack, client, batch_id)[0] == "completed"
    took = time.monotonic() - asked_at

    assert left["low_seconds"] - TOLERANCE <= took
    assert took <= left["high_seconds"] + TOLERANCE
    # Something is left of 4 files of a second each, but not minutes
    assert 1 <= left["high_seconds"] <= 4 * SECONDS + TOLERANCE


def test_no_estimate_for_a_file_unlike_any_processed_before(
    stack: Stack, client: httpx.Client
) -> None:
    name = f"poster-{uuid.uuid4().hex[:8]}.png"
    held = stack.doc.hold(name)

    batch_id, _ = upload(client, (name, png(9_000_000), PNG))
    assert held.arrived.wait(30)
    batch = client.get(f"/api/v1/batch/{batch_id}").json()
    held.release.set()

    assert batch["status"] == "processing"
    assert batch["time_remaining"] is None
    assert finished_batch(stack, client, batch_id)[0] == "completed"
