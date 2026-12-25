"""Refuse an oversized upload before it has been received.

FastAPI reads the whole request body, writing files to the system's temp
directory, before an endpoint runs. A limit checked in the endpoint therefore
comes too late. This route class looks at the declared length before anything is
read, and counts the bytes of a body that declares none.

It is a route class and not an application middleware: it runs inside the whole
middleware stack, so a refusal carries the CORS and security headers, is counted
by the rate limiter, needs a signed-in user and has the usual error shape.

The server still receives what the client goes on to send, and throws it away.
Closing the connection instead could lose the answer on its way to the client.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import HTTPException, Request, status
from fastapi.routing import APIRoute

from rag_processor.core.config import settings

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine
    from typing import Any

    from starlette.responses import Response
    from starlette.types import Message, Receive

# Room for the boundaries, part headers and other fields around the files. The
# endpoint checks the size of the files themselves.
FORM_OVERHEAD_BYTES = 1024 * 1024


def upload_too_large(problem: str) -> HTTPException:
    """Build the refusal of an upload that is too large.

    Args:
        problem (str): Which limit was exceeded.

    Returns:
        HTTPException: 413 with the reason.
    """
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail={"message": "Upload is too large", "errors": [problem]},
    )


def total_size_problem(max_total_mb: int) -> str:
    """Name the limit on the size of one upload.

    Args:
        max_total_mb (int): The limit.

    Returns:
        str: The reason to give.
    """
    return f"Upload exceeds the maximum total size of {max_total_mb}MB"


def _counted(receive: Receive, limit: int) -> Receive:
    """Stop reading a body once it has grown past the limit.

    Args:
        receive (Receive): ASGI receive callable.
        limit (int): Bytes the body may have.

    Returns:
        Receive: The same, raising a 413 when the limit is passed.
    """
    received = 0

    async def counted() -> Message:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > limit:
                raise upload_too_large(total_size_problem(settings.max_upload_total_mb))
        return message

    return counted


class UploadLimitRoute(APIRoute):
    """A route whose request body may not exceed the upload limit."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the endpoint's handler, which reads the body, in the check.

        Returns:
            Callable[[Request], Coroutine[Any, Any, Response]]: The handler.
        """
        handler = super().get_route_handler()

        async def limited(request: Request) -> Response:
            # #CRITICAL: External Resources: the body can fill the temp directory.
            # #VERIFY: nothing is read for a declared length over the limit, and
            # no more than the limit for a body without one.
            limit = settings.max_upload_total_bytes + FORM_OVERHEAD_BYTES
            declared = request.headers.get("content-length", "")
            if declared.isdecimal() and int(declared) > limit:
                raise upload_too_large(total_size_problem(settings.max_upload_total_mb))
            return await handler(
                Request(request.scope, _counted(request.receive, limit))
            )

        return limited
