"""Run a request once, however often the client sends it.

A client that loses the connection cannot tell whether its upload arrived. With an
``Idempotency-Key`` header it can send the same request again: the first one does
the work, and repeats get the response of the first.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextvars import ContextVar
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

from fastapi import Header, HTTPException, status
from pydantic import BaseModel
from redis.exceptions import RedisError

from rag_processor.core.redis import get_redis_client
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from redis.client import Pipeline

logger = get_logger(__name__)

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        pattern=r"^[A-Za-z0-9._:-]{1,128}$",
        description=(
            "Optional. A unique value chosen by the client, for example a UUID, that "
            "makes the upload safe to repeat: within 24 hours, the same upload with "
            "the same key returns the original response. Has no effect when "
            "background processing is turned off."
        ),
    ),
]

# How long a key stays blocked if the process dies during the request.
RUNNING_SECONDS = 20 * 60
# How often a running request renews its claim. A request has no upper bound on how
# long it takes: its PDFs wait their turn behind those of other uploads.
RENEW_SECONDS = RUNNING_SECONDS / 4
# How long the response is kept for repeats.
COMPLETED_SECONDS = 24 * 60 * 60


class _Claim(BaseModel):
    """What Redis holds for a key.

    Attributes:
        owner (str): Identifies the request that did, or is doing, the work.
        fingerprint (str): Identifies what was requested.
        response (str | None): Response body as JSON, or None while running.
    """

    owner: str
    fingerprint: str
    response: str | None = None


# Said when the key cannot be read, so the upload is not queued.
_UNAVAILABLE = (
    "The service is not available right now, so the upload was not started. "
    "Try again in a few minutes."
)
# The Redis key and claim of the request being handled, if it came with a key.
_current: ContextVar[tuple[str, _Claim] | None] = ContextVar(
    "idempotency_claim", default=None
)


def _digest(*parts: str) -> str:
    """Hash a list of strings unambiguously.

    Args:
        *parts (str): Strings to hash.

    Returns:
        str: SHA-256 digest in hexadecimal.
    """
    digest = hashlib.sha256()
    for part in parts:
        encoded = part.encode("utf-8", "surrogatepass")
        digest.update(f"{len(encoded)}:".encode() + encoded)
    return digest.hexdigest()


async def run_once(
    user: str,
    key: str,
    request: list[str],
    work: Callable[[], Awaitable[str]],
) -> str:
    """Do the work for a key, or return what it produced the first time.

    Args:
        user (str): Identifies the authenticated user. Keys of different users are
            independent.
        key (str): Value of the ``Idempotency-Key`` header.
        request (list[str]): What the client asked for. Only has to be different
            for requests that are not repeats of each other.
        work (Callable[[], Awaitable[str]]): Handles the request and returns the
            response body as JSON.

    Returns:
        str: The response body as JSON.

    Raises:
        HTTPException: 409 while the first request is still running, 422 if the key
            was used for a different request, 503 if Redis is not available.
    """
    redis_key = f"idempotency:{_digest(user, key)}"
    claim = _Claim(owner=str(uuid4()), fingerprint=_digest(*request))

    try:
        existing = await asyncio.to_thread(_claim_key, redis_key, claim)
    except (RedisError, OSError) as exc:
        logger.exception("Could not check the idempotency key")
        # The claim may have been written although its reply was lost, and it
        # would answer every repeat with 409 while nothing is running.
        await asyncio.to_thread(_settle_claim, redis_key, claim, None)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_UNAVAILABLE
        ) from exc

    if existing is not None:
        if existing.fingerprint != claim.fingerprint:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="This Idempotency-Key was already used for a different upload.",
            )
        if existing.response is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The first request with this Idempotency-Key is still running.",
            )
        return existing.response

    # #CRITICAL: Concurrency: a claim that is not settled blocks retries until it
    # expires.
    # #VERIFY: ``finally`` also runs when the request is cancelled, and ``shield``
    # keeps a second cancellation from stopping the update. The update runs in a
    # worker thread because the Redis client blocks.
    response: str | None = None
    renewal = asyncio.create_task(_keep_claim(redis_key, claim))
    token = _current.set((redis_key, claim))
    try:
        response = await work()
        return response
    finally:
        _current.reset(token)
        renewal.cancel()
        update = asyncio.get_running_loop().run_in_executor(
            None, _settle_claim, redis_key, claim, response
        )
        await asyncio.shield(update)


async def confirm_claim() -> None:
    """Make sure the request still holds its key, just before it creates anything.

    A claim can expire while its request runs, if Redis is out of reach for long
    enough, and a repeat can then take the key. Call this right before the step
    that a repeat must not do as well. It gives the claim its full time again, so
    no repeat can take the key during that step. It does nothing for a request
    without a key.

    Raises:
        HTTPException: 503 if the request no longer holds the key, or Redis is not
            available.
    """
    current = _current.get()
    if current is None:
        return
    try:
        held = await asyncio.to_thread(_extend_claim, *current)
    except (RedisError, OSError) as exc:
        logger.exception("Could not confirm the idempotency key")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_UNAVAILABLE
        ) from exc
    if not held:
        logger.warning("The request no longer holds its idempotency key")
        # Not 409: the web page reads that as "the first attempt is still running"
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "The service lost track of this upload, so it did not queue "
                "anything. Send it again."
            ),
        )


def _claim_key(redis_key: str, claim: _Claim) -> _Claim | None:
    """Claim a key unless another request already has.

    Args:
        redis_key (str): Redis key of the claim.
        claim (_Claim): Claim of the current request.

    Returns:
        _Claim | None: The existing claim, or None if the key is ours now.
    """
    client = get_redis_client()
    while not client.set(
        redis_key, claim.model_dump_json(), nx=True, ex=RUNNING_SECONDS
    ):
        existing = client.get(redis_key)
        if existing is not None:  # It can expire or be released in between.
            return _Claim.model_validate_json(str(existing))
    return None


async def _keep_claim(redis_key: str, claim: _Claim) -> None:
    """Renew a claim until cancelled, which its request does when it ends.

    Args:
        redis_key (str): Redis key of the claim.
        claim (_Claim): Claim of the current request.
    """
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        await asyncio.to_thread(_renew_claim, redis_key, claim)


def _renew_claim(redis_key: str, claim: _Claim) -> None:
    """Give a running claim its full time again, if the key still holds it.

    Never raises: the request goes on, and the next renewal may get through.

    Args:
        redis_key (str): Redis key of the claim.
        claim (_Claim): Claim of the current request.
    """
    try:
        _extend_claim(redis_key, claim)
    except (RedisError, OSError) as exc:
        logger.warning("Could not renew the idempotency key", error=str(exc))


def _extend_claim(redis_key: str, claim: _Claim) -> bool:
    """Give a running claim its full time again, if the key still holds it.

    Args:
        redis_key (str): Redis key of the claim.
        claim (_Claim): Claim of the current request.

    Returns:
        bool: True if the key still held the claim.
    """
    running = claim.model_dump_json()
    is_ours = False

    # #CRITICAL: Concurrency: this can run late, after the claim was settled or
    # taken over. It must not give a stored response the shorter time, nor take
    # back a key that was released.
    # #VERIFY: only an expiry is written, and the value is compared under WATCH;
    # test_idempotency.py.
    def extend(pipe: Pipeline) -> None:
        nonlocal is_ours
        is_ours = pipe.get(redis_key) == running
        pipe.multi()
        if is_ours:
            pipe.expire(redis_key, RUNNING_SECONDS)

    get_redis_client().transaction(extend, redis_key)
    return is_ours


def _settle_claim(redis_key: str, claim: _Claim, response: str | None) -> None:
    """Store the response of a finished request, or free the key of a failed one.

    Never raises: the outcome of the request is decided by now.

    Args:
        redis_key (str): Redis key of the claim.
        claim (_Claim): Claim of the current request.
        response (str | None): Response body as JSON, or None if the request failed.
    """
    running = claim.model_dump_json()

    def settle(pipe: Pipeline) -> None:
        # If this request outlived its claim, the key belongs to a newer request.
        is_ours = pipe.get(redis_key) == running
        pipe.multi()
        if not is_ours:
            return
        if response is None:
            pipe.delete(redis_key)
        else:
            settled = claim.model_copy(update={"response": response})
            pipe.set(redis_key, settled.model_dump_json(), ex=COMPLETED_SECONDS)

    try:
        get_redis_client().transaction(settle, redis_key)
    except (RedisError, OSError) as exc:
        logger.warning(
            "Could not settle the idempotency key; it stays blocked until it expires",
            error=str(exc),
        )
