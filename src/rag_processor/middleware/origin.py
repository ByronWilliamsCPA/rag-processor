"""Refuse state-changing requests that a foreign web page makes a browser send.

A browser attaches the Cloudflare Access cookie to any request for the gateway,
whichever page started it, and CORS only stops that page from reading the answer:
a form post or an upload still happens. Browsers name the page's origin in the
``Origin`` header of such requests, so the gateway accepts them only from its own
origin or from one listed in ``cors_allowed_origins``. Clients that are not
browsers send no ``Origin`` and are not affected.

WebSocket endpoints are not covered by :class:`OriginCheckMiddleware` and call
:func:`is_origin_allowed` themselves.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable

    from starlette.types import ASGIApp, Receive, Scope, Send

logger = get_logger(__name__)

_CHECKED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Browsers leave these out of Origin, but a proxy may keep them in Host.
_DEFAULT_PORTS = {"http": ":80", "https": ":443"}


def is_origin_allowed(
    origin: str | None, host: str | None, allowed_origins: Iterable[str]
) -> bool:
    """Tell whether a browser request comes from a page the gateway accepts.

    # #CRITICAL: Security: the Host header is compared as the app receives it, so
    # every proxy in front must pass on the Host the browser sent, or the public
    # origin must be listed in ``cors_allowed_origins``. Otherwise the gateway's
    # own UI cannot upload.
    # #VERIFY: nginx needs ``proxy_set_header Host $http_host`` (``$host`` drops
    # the port); the Vite dev proxy must not set ``changeOrigin``.

    Args:
        origin (str | None): The ``Origin`` header, or None if there is none.
        host (str | None): The ``Host`` header.
        allowed_origins (Iterable[str]): Further origins to accept, written as
            browsers send them (``https://ui.example.com``).

    Returns:
        bool: True without an origin, for a listed origin, and for an origin
        with the same host and port as the request.
    """
    if origin is None or origin in allowed_origins:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    default_port = _DEFAULT_PORTS.get(parts.scheme)
    if default_port is None or not parts.netloc or not host:
        # Includes "null", which sandboxed frames and local files send.
        return False
    return parts.netloc.lower().removesuffix(default_port) == host.lower().removesuffix(
        default_port
    )


class OriginCheckMiddleware:
    """Answer 403 to POST, PUT, PATCH and DELETE requests from foreign origins.

    Args:
        app (ASGIApp): The ASGI application to wrap.
        allowed_origins (Iterable[str]): Origins accepted besides the request's
            own host.
    """

    def __init__(self, app: ASGIApp, allowed_origins: Iterable[str] = ()) -> None:
        self.app = app
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on unless a foreign page sent it.

        Args:
            scope (Scope): ASGI connection scope.
            receive (Receive): ASGI receive callable.
            send (Send): ASGI send callable.
        """
        if scope["type"] == "http" and scope["method"] in _CHECKED_METHODS:
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            host = headers.get("host")
            if not is_origin_allowed(origin, host, self.allowed_origins):
                logger.warning(
                    "Refused a cross-origin request",
                    method=scope["method"],
                    path=scope["path"],
                    origin=origin,
                    host=host,
                )
                response = JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin request refused"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
