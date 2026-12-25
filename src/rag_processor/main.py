"""FastAPI application entry point for RAG Processor Gateway.

This module exposes an application factory, :func:`create_app`, which builds and
configures a fully wired FastAPI application with:

- Health check endpoints for Kubernetes probes
- Correlation ID middleware for distributed tracing
- CORS middleware for frontend integration (single source of truth)
- Security middleware (headers, rate limiting, SSRF prevention)
- Cloudflare Access authentication middleware
- Optional error reporting to Sentry
- A Redis pub/sub -> WebSocket bridge for real-time batch events
- The centralized exception hierarchy mapped to HTTP responses

A module-level ``app`` instance is created from the factory for uvicorn
(``uvicorn rag_processor.main:app``). Tests can call :func:`create_app` directly
to build isolated instances with overridden dependencies.
"""

from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from rag_processor import __version__
from rag_processor.api import health_router
from rag_processor.api.batch import router as batch_router
from rag_processor.api.docs import DOCS_PATH, add_docs_routes
from rag_processor.api.ingest import router as ingest_router
from rag_processor.api.user import router as user_router
from rag_processor.auth.cloudflare import CloudflareAuthMiddleware
from rag_processor.core.config import settings
from rag_processor.core.exceptions import (
    ConfigurationError,
    ProjectBaseError,
    http_status_for,
)
from rag_processor.core.pipeline_config import get_pipeline_config
from rag_processor.core.redis import close_redis_pools
from rag_processor.core.sentry import init_sentry
from rag_processor.metrics import HttpMetricsMiddleware
from rag_processor.metrics import router as metrics_router
from rag_processor.middleware import (
    CORRELATION_ID_HEADER,
    REQUEST_ID_HEADER,
    SPAN_ID_HEADER,
    TRACE_ID_HEADER,
    CorrelationMiddleware,
    OriginCheckMiddleware,
    SecurityConfig,
    add_security_middleware,
    get_correlation_id,
    redact_tokens_in_server_logs,
)
from rag_processor.queue.sweeper import StaleJobSweeper
from rag_processor.utils.logging import get_logger, setup_logging
from rag_processor.websocket.bridge import EventBridge
from rag_processor.websocket.router import router as websocket_router

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

# Configure structured logging once at import time so that any module-level
# logging during application construction is formatted consistently.
setup_logging(
    level=settings.log_level,
    json_logs=settings.json_logs,
    include_timestamp=settings.include_timestamp,
)

logger = get_logger(__name__)

# Statuses at or above this value are server-class errors whose ``details``
# must be withheld from clients to avoid leaking internal infrastructure.
_SERVER_ERROR_THRESHOLD = 500

# Versioned API mount point shared by the user, ingest, and batch routers.
_API_V1_PREFIX = "/api/v1"

# A host name with at least two labels and nothing else.
_HOST_NAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+", re.IGNORECASE)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler for startup and shutdown events.

    On startup it checks the authentication settings, then launches the Redis
    pub/sub -> WebSocket :class:`EventBridge` so that events published by
    background workers are relayed to connected clients, and the
    :class:`StaleJobSweeper` when jobs are queued. On shutdown both are stopped
    and the shared Redis pools are released cleanly.

    Args:
        app (FastAPI): The FastAPI application instance.

    Yields:
        None: After startup; cleanup runs after yield on shutdown.
    """
    validate_auth_settings()
    # Settings ignores unknown names, so a deployment that still sets this would
    # quietly put all its users in one rate-limit bucket.
    if "RAG_PROCESSOR_RATE_LIMIT_TRUST_PROXY" in os.environ:
        logger.warning(
            "RAG_PROCESSOR_RATE_LIMIT_TRUST_PROXY is no longer read; list the "
            "proxy networks in RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES"
        )
    logger.info(
        "Starting RAG Processor Gateway",
        version=__version__,
        environment=settings.environment,
        log_level=settings.log_level,
        cloudflare_enabled=settings.cloudflare_enabled,
    )

    # Fail at startup, not on the first upload, if the file is missing or broken.
    # Checked before anything is started, so there is nothing left to clean up.
    if settings.enqueue_enabled:
        get_pipeline_config()

    # Start the event bridge. It connects in the background and keeps trying, so
    # a missing broker never blocks application startup.
    bridge = EventBridge()
    await bridge.start()
    app.state.event_bridge = bridge

    # Only a deployment that queues jobs can have jobs to recover.
    sweeper = StaleJobSweeper(settings.stale_job_sweep_interval_seconds)
    if settings.enqueue_enabled:
        sweeper.start()

    yield

    # Shutdown
    await sweeper.stop()
    await bridge.stop()
    logger.info("Shutting down RAG Processor Gateway")
    close_redis_pools()


def validate_auth_settings() -> None:
    """Refuse to start with authentication settings that cannot be right.

    # #CRITICAL: Security: an unset variable must not produce a deployment that
    # looks healthy but rejects every user, nor a production deployment that
    # treats every caller as the development user.
    # #VERIFY: called from the lifespan, so the server exits before it accepts a
    # connection.

    Raises:
        ConfigurationError: If the settings are incomplete or unsafe. The message
            lists every problem.
    """
    problems: list[str] = []
    if settings.cloudflare_enabled:
        if not _HOST_NAME.fullmatch(settings.cloudflare_team_domain):
            problems.append(
                "RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN must be a host name such as "
                "myteam.cloudflareaccess.com, without https:// or a path"
            )
        if not settings.cloudflare_audience_tag.strip():
            problems.append("RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG must be set")
        if problems and settings.environment != "production":
            problems.append(
                "for local development without Cloudflare, set "
                "RAG_PROCESSOR_CLOUDFLARE_ENABLED=false"
            )
    elif settings.environment == "production":
        problems.append(
            "RAG_PROCESSOR_CLOUDFLARE_ENABLED=false is not allowed when "
            "RAG_PROCESSOR_ENVIRONMENT=production"
        )
    if problems:
        msg = f"Invalid authentication settings: {'; '.join(problems)}"
        raise ConfigurationError(msg)


def _resolve_cors_origins() -> list[str]:
    """Resolve and validate the configured CORS origins.

    Wildcard ``"*"`` is forbidden because the gateway sends credentials; reject
    it loudly rather than silently producing an insecure configuration.

    Returns:
        list[str]: The explicit list of allowed CORS origins.

    Raises:
        RuntimeError: If the wildcard origin is configured.
    """
    cors_origins = list(settings.cors_allowed_origins)
    if "*" in cors_origins:
        msg = (
            "CORS allow_origins=['*'] is not permitted with allow_credentials=True. "
            "Set RAG_PROCESSOR_CORS_ALLOWED_ORIGINS to an explicit list of origins."
        )
        raise RuntimeError(msg)
    return cors_origins


async def handle_project_error(
    request: Request,  # noqa: ARG001 - required by FastAPI handler signature
    exc: ProjectBaseError,
) -> JSONResponse:
    """Translate domain exceptions into consistent JSON error responses.

    Wires the centralized exception hierarchy into the app so any
    ``ProjectBaseError`` raised by a handler or dependency is rendered with the
    appropriate HTTP status and a structured body, instead of surfacing as a
    generic 500.

    Args:
        request (Request): The incoming request (unused).
        exc (ProjectBaseError): The raised project exception.

    Returns:
        JSONResponse: A JSON response with the mapped status code and the exception payload.
    """
    status = http_status_for(exc)
    correlation_id = get_correlation_id()

    # Server-class failures (5xx) must never leak internal infrastructure
    # context (e.g. service_name, status_code, database operation/table held in
    # ``details``) to clients. Return only the safe error/message/code fields
    # and keep the full context in server-side logs for troubleshooting.
    if status >= _SERVER_ERROR_THRESHOLD:
        logger.error(
            "Request failed with server error",
            correlation_id=correlation_id,
            status=status,
            error=exc.__class__.__name__,
            error_code=exc.error_code,
            details=exc.details,
        )
        payload: dict[str, object] = {
            "error": exc.__class__.__name__,
            "message": exc.message,
        }
        if exc.error_code:
            payload["code"] = exc.error_code
        return JSONResponse(status_code=status, content=payload)

    logger.warning(
        "Request failed with client error",
        correlation_id=correlation_id,
        status=status,
        error=exc.__class__.__name__,
        error_code=exc.error_code,
    )
    return JSONResponse(status_code=status, content=exc.to_dict())


async def root() -> dict[str, str]:
    """API information.

    Returns metadata about the running gateway: service name, version,
    and, if it is served, the URL of the interactive OpenAPI documentation.

    Authentication: Requires a valid Cloudflare Access JWT in the
    `Cf-Access-Jwt-Assertion` header when Cloudflare auth is enabled.

    Returns:
        dict[str, str]: Dictionary with `name`, `version`, and `docs` URL.
    """
    info = {"name": "RAG Processor Gateway", "version": __version__}
    if settings.docs_enabled:
        info["docs"] = DOCS_PATH
    return info


def _add_middleware(app: FastAPI) -> None:
    """Assemble the middleware stack.

    From the outside in: correlation, CORS, security headers, rate limiting, SSRF
    prevention, origin check, authentication. Starlette puts each added middleware
    outside the ones added before it, so the calls below run in the opposite order.

    # #CRITICAL: Security: a layer only affects responses created further in.
    # CORS must be outside authentication, because preflight requests never carry
    # a token and browsers hide a 401 or 429 without CORS headers from the UI.
    # Correlation must be outside everything so rejected requests can be traced.
    # #VERIFY: tests/unit/test_middleware_order.py checks the headers of 200, 401,
    # 429 and 500 responses and of preflights.

    Args:
        app (FastAPI): The application to configure.
    """
    cors_origins = _resolve_cors_origins()

    # Cloudflare Access authentication middleware.
    app.add_middleware(CloudflareAuthMiddleware)

    # The Access cookie travels with requests that other sites start, so writes
    # are accepted only from the gateway's own origin and the CORS origins.
    app.add_middleware(OriginCheckMiddleware, allowed_origins=cors_origins)

    # Security middleware (headers, rate limiting, SSRF prevention). CORS is
    # intentionally NOT delegated here to avoid a second, conflicting layer;
    # see middleware.security.add_security_middleware.
    add_security_middleware(
        app,
        SecurityConfig(
            enable_rate_limiting=settings.rate_limiting_enabled,
            rate_limit_rpm=settings.rate_limit_rpm,
            trusted_proxies=tuple(settings.rate_limit_trusted_proxies),
            client_ip_header=settings.rate_limit_client_ip_header,
        ),
    )

    # CORS middleware (single source of truth). Origins come from settings so
    # production deployments override via RAG_PROCESSOR_CORS_ALLOWED_ORIGINS.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Correlation-ID",
            "X-Request-ID",
            "Cf-Access-Jwt-Assertion",
            "Idempotency-Key",
        ],
        # Without this a UI on another origin cannot read a download's file name
        # or the IDs to quote when something fails.
        expose_headers=[
            "Content-Disposition",
            CORRELATION_ID_HEADER,
            REQUEST_ID_HEADER,
            TRACE_ID_HEADER,
            SPAN_ID_HEADER,
        ],
    )

    # Correlation ID middleware for distributed tracing.
    app.add_middleware(CorrelationMiddleware)

    # Outermost, so that every answer is counted, the refusals included. It only
    # watches and adds nothing to a response.
    app.add_middleware(HttpMetricsMiddleware)


def create_app() -> FastAPI:
    """Build and configure the FastAPI application.

    This is the single place where middleware ordering, CORS, routers, and the
    exception hierarchy are assembled. Building the app inside a factory (rather
    than at import time) keeps construction explicit and lets tests create
    isolated instances with overridden dependencies.

    Returns:
        FastAPI: A fully configured FastAPI application.
    """
    # First, because the Sentry integrations hook into route registration.
    init_sentry("api")
    redact_tokens_in_server_logs()

    app = FastAPI(
        title="RAG Processor Gateway",
        description="API Gateway for RAG file ingestion pipeline",
        version=__version__,
        # The built-in pages cannot run under the default Content-Security-Policy;
        # add_docs_routes serves them with one that fits.
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        lifespan=lifespan,
    )
    if settings.docs_enabled:
        add_docs_routes(app)

    _add_middleware(app)

    # Routers
    app.include_router(health_router)
    app.include_router(metrics_router)
    app.include_router(user_router, prefix=_API_V1_PREFIX)
    app.include_router(ingest_router, prefix=_API_V1_PREFIX)
    app.include_router(batch_router, prefix=_API_V1_PREFIX)
    app.include_router(websocket_router)

    # Wire the centralized exception hierarchy into the app so any
    # ``ProjectBaseError`` is rendered with the mapped HTTP status.
    app.add_exception_handler(ProjectBaseError, handle_project_error)  # type: ignore[arg-type]

    app.add_api_route(
        "/",
        root,
        methods=["GET"],
        tags=["root"],
        summary="API information",
        description=(
            "Returns basic API metadata including the service name, version, "
            "and, if enabled, the path to the interactive OpenAPI docs. "
            "Requires Cloudflare "
            "Access authentication when `CLOUDFLARE_ENABLED=true`."
        ),
    )
    return app


# Application instance for uvicorn (uvicorn rag_processor.main:app).
app = create_app()

# Export app for uvicorn
__all__ = ["app", "create_app"]
