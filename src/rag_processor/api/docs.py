"""Swagger UI and ReDoc pages for the HTTP API.

Both viewers load their code from a CDN, and Swagger UI starts from an inline
script. The gateway's default Content-Security-Policy forbids both, so these two
pages carry a policy of their own that allows exactly what they load. Every other
path keeps the default.
"""

from __future__ import annotations

import base64
import hashlib
import re
from typing import TYPE_CHECKING

from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html

from rag_processor.middleware.security import content_security_policy

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse
    from starlette.requests import Request

DOCS_PATH = "/docs"
REDOC_PATH = "/redoc"

# Passed to FastAPI rather than left to its defaults, so that the pages and their
# policies always name the same files.
_SWAGGER_JS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"
_SWAGGER_CSS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"
_REDOC_JS = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"

_INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)


def _inline_script_hashes(page: bytes) -> str:
    """Compute the CSP sources that allow a page's own inline scripts.

    Args:
        page (bytes): The rendered HTML page.

    Returns:
        str: Space-separated ``'sha256-...'`` sources.
    """
    digests = (
        base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
        for script in _INLINE_SCRIPT.findall(page)
    )
    return " ".join(f"'sha256-{digest}'" for digest in digests)


def add_docs_routes(app: FastAPI) -> None:
    """Serve Swagger UI at ``/docs`` and ReDoc at ``/redoc``.

    Args:
        app (FastAPI): The application. It must serve its schema at
            ``app.openapi_url``.
    """

    def schema_url(request: Request) -> str:
        root_path = str(request.scope.get("root_path", "")).rstrip("/")
        return f"{root_path}{app.openapi_url}"

    async def swagger_ui(request: Request) -> HTMLResponse:
        page = get_swagger_ui_html(
            openapi_url=schema_url(request),
            title=f"{app.title} - Swagger UI",
            swagger_js_url=_SWAGGER_JS,
            swagger_css_url=_SWAGGER_CSS,
        )
        page.headers["Content-Security-Policy"] = content_security_policy(
            script_src=f"{_SWAGGER_JS} {_inline_script_hashes(bytes(page.body))}",
            style_src=f"{_SWAGGER_CSS} 'unsafe-inline'",
        )
        return page

    async def redoc(request: Request) -> HTMLResponse:
        page = get_redoc_html(
            openapi_url=schema_url(request),
            title=f"{app.title} - ReDoc",
            redoc_js_url=_REDOC_JS,
            with_google_fonts=False,
        )
        page.headers["Content-Security-Policy"] = content_security_policy(
            script_src=_REDOC_JS,
            # ReDoc builds its search index in a worker it creates from a blob.
            worker_src="blob:",
        )
        return page

    app.add_route(DOCS_PATH, swagger_ui, include_in_schema=False)
    app.add_route(REDOC_PATH, redoc, include_in_schema=False)
