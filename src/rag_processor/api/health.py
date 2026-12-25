"""Health check endpoints for Kubernetes and production monitoring.

This module provides standardized health check endpoints following best practices:
- Liveness probe: Is the application running?
- Readiness probe: Can the application serve traffic?
- Startup probe: Has the application fully started?

Implements:
- Kubernetes probe patterns
- Graceful degradation
- Detailed diagnostic information
- OWASP A09 (Security Logging) compliance
"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from rag_processor import __version__
from rag_processor.core.config import settings
from rag_processor.utils.logging import get_logger
from rag_processor.websocket.bridge import EventBridge

logger = get_logger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

# Track application start time for uptime calculation
_START_TIME = time.time()


class HealthStatus(BaseModel):
    """Health check response model."""

    status: str = Field(..., description="Overall status: ok, degraded, or error")
    timestamp: float = Field(default_factory=time.time, description="Unix timestamp")
    uptime_seconds: float = Field(..., description="Application uptime in seconds")
    version: str = Field(
        default_factory=lambda: __version__, description="Application version"
    )


class ReadinessCheck(BaseModel):
    """Individual dependency check result."""

    name: str = Field(..., description="Dependency name")
    healthy: bool = Field(..., description="Whether the dependency is reachable")
    message: str = Field(default="", description="Human-readable check detail")


class ReadinessStatus(BaseModel):
    """Readiness check response with dependency details."""

    status: str = Field(..., description="Overall readiness: ready or unavailable")
    timestamp: float = Field(default_factory=time.time, description="Unix timestamp")
    checks: list[ReadinessCheck] = Field(
        default_factory=list, description="Individual dependency checks"
    )
    uploads_available: bool = Field(
        default=True,
        description=(
            "Whether an upload can be accepted now. False while uploads are queued "
            "and Redis is unreachable, whatever `status` says."
        ),
    )
    version: str = Field(
        default_factory=lambda: __version__, description="Application version"
    )


@router.get(
    "/live",
    response_model=HealthStatus,
    status_code=status.HTTP_200_OK,
    summary="Liveness probe",
    description=(
        "Indicates whether the application process is alive. Intended for "
        "Kubernetes liveness probes. This endpoint is public and does not "
        "require authentication."
    ),
)
async def liveness() -> HealthStatus:
    """Kubernetes liveness probe.

    Returns HTTP 200 whenever the process is responsive. Performs no
    dependency checks, so it should not fail due to transient downstream
    issues. If this fails, Kubernetes will restart the pod.

    Authentication: Public endpoint, no authentication required.

    Returns:
        HealthStatus: HealthStatus with current `status`, `uptime_seconds`, and
        application version.
    """
    return HealthStatus(
        status="ok",
        uptime_seconds=time.time() - _START_TIME,
    )


async def check_redis() -> ReadinessCheck:
    """Check Redis connectivity by issuing a PING.

    Uses the shared synchronous Redis client (offloaded to a worker thread so
    the probe does not block the event loop). Never raises: connectivity
    failures are reported as an unhealthy check so the readiness handler can
    decide whether to fail the probe.

    Returns:
        ReadinessCheck: ReadinessCheck reflecting the real Redis reachability.
    """
    from rag_processor.core.redis import get_redis_client

    try:
        client = get_redis_client(decode_responses=True)
        pong = await asyncio.to_thread(client.ping)
    except Exception as exc:
        # Readiness must report status, not raise; capture any connectivity error.
        # The probe is public and the error text names the Redis host and port, so
        # the detail goes to the log only.
        logger.warning("Readiness check could not reach Redis", error=str(exc))
        return ReadinessCheck(
            name="redis",
            healthy=False,
            message="Redis unreachable",
        )
    healthy = bool(pong)
    return ReadinessCheck(
        name="redis",
        healthy=healthy,
        message="Redis reachable" if healthy else "Redis PING returned no response",
    )


def check_event_bridge(request: Request) -> ReadinessCheck:
    """Report whether live batch events reach this process.

    Args:
        request (Request): The probe request, used to reach the application state.

    Returns:
        ReadinessCheck: ReadinessCheck that is healthy while the bridge is
        subscribed to the Redis event channels.
    """
    bridge = getattr(request.app.state, "event_bridge", None)
    healthy = isinstance(bridge, EventBridge) and bridge.connected
    return ReadinessCheck(
        name="event_bridge",
        healthy=healthy,
        message=(
            "Receiving live events"
            if healthy
            else "Not subscribed; live updates are unavailable"
        ),
    )


@router.get(
    "/ready",
    response_model=ReadinessStatus,
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Application is ready to serve traffic"},
        503: {"description": "Application is not ready (dependencies unavailable)"},
    },
    summary="Readiness probe",
    description=(
        "Reports whether Redis is reachable and whether live batch events "
        "are being received. Only Redis can fail the probe, and only when "
        "`RAG_PROCESSOR_READINESS_REQUIRE_REDIS` is true. Intended for "
        "Kubernetes readiness probes. This endpoint is public and does not "
        "require authentication."
    ),
)
async def readiness(request: Request) -> ReadinessStatus:
    """Kubernetes readiness probe.

    Runs the dependency checks (Redis and the live event bridge) and
    aggregates their results. Returns HTTP 503 if a required dependency is
    unavailable; if this fails, Kubernetes will stop routing traffic to
    this pod.

    Authentication: Public endpoint, no authentication required.

    Args:
        request (Request): The probe request.

    Returns:
        ReadinessStatus: ReadinessStatus with overall health and per-dependency
        check results.

    Raises:
        HTTPException: 503 when a required dependency check fails.
    """
    # Run all readiness checks. Each check reports its real status; whether a
    # failing check fails the probe is decided below based on configuration.
    checks = [
        await check_redis(),
        check_event_bridge(request),
    ]

    # A check only fails readiness if it is "required". Redis is required only
    # when settings.readiness_require_redis is set, so deployments/CI without a
    # Redis dependency still report ready while the check stays truthful. The
    # event bridge is never required: without it uploads and status queries work
    # and it reconnects by itself, so taking the instance out of service would
    # only make things worse.
    required_names: set[str] = set()
    if settings.readiness_require_redis:
        required_names.add("redis")

    all_required_healthy = all(
        check.healthy for check in checks if check.name in required_names
    )

    # Queued uploads need Redis, whether or not the probe is told to require it
    uploads_available = not settings.enqueue_enabled or all(
        check.healthy for check in checks if check.name == "redis"
    )

    if not all_required_healthy:
        # Use the declared response schema for the error body too, so the 503
        # payload matches ReadinessStatus instead of an ad-hoc dict (L5).
        unavailable = ReadinessStatus(
            status="unavailable",
            timestamp=time.time(),
            checks=checks,
            uploads_available=uploads_available,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=unavailable.model_dump(),
        )

    return ReadinessStatus(
        status="ready",
        timestamp=time.time(),
        checks=checks,
        uploads_available=uploads_available,
    )


@router.get(
    "/startup",
    response_model=HealthStatus,
    status_code=status.HTTP_200_OK,
    summary="Startup probe",
    description=(
        "Indicates whether the application has completed startup. Intended "
        "for Kubernetes startup probes that delay liveness and readiness "
        "checks during slow initialization. This endpoint is public and "
        "does not require authentication."
    ),
)
async def startup() -> HealthStatus:
    """Kubernetes startup probe.

    Returns HTTP 200 once the application has finished initializing.
    Kubernetes uses this to defer liveness and readiness checks during
    boot so that slow startups don't trigger restarts.

    Authentication: Public endpoint, no authentication required.

    Returns:
        HealthStatus: HealthStatus indicating startup completion and uptime.
    """
    # Add any startup checks here (e.g., database migrations completed)
    # For most applications, being alive means startup is complete

    return HealthStatus(
        status="started",
        uptime_seconds=time.time() - _START_TIME,
    )


# Registered with and without the trailing slash: load balancers count the
# redirect that FastAPI would send from one to the other as a failure.
@router.get(
    "",
    response_model=HealthStatus,
    include_in_schema=False,
)
@router.get(
    "/",
    response_model=HealthStatus,
    status_code=status.HTTP_200_OK,
    summary="Basic health check",
    description=(
        "Compatibility alias for `/health/live`. Provided for load "
        "balancers and monitors that expect a `/health` endpoint. "
        "Public endpoint, no authentication required."
    ),
    include_in_schema=False,  # Hide from OpenAPI docs (use /live instead)
)
async def health() -> HealthStatus:
    """Basic health check endpoint.

    Compatibility alias for `/health/live`, intended for load balancers
    and monitoring systems that expect a `/health` path.

    Authentication: Public endpoint, no authentication required.

    Returns:
        HealthStatus: HealthStatus from the liveness check.
    """
    return await liveness()


# =============================================================================
# Kubernetes Probe Configuration Examples
# =============================================================================
"""
Add to your Kubernetes Deployment YAML:

apiVersion: apps/v1
kind: Deployment
metadata:
  name: rag_processor
spec:
  template:
    spec:
      containers:
      - name: app
        image: rag_processor:latest
        ports:
        - containerPort: 8000

        # Liveness probe - restart if fails
        livenessProbe:
          httpGet:
            path: /health/live
            port: 8000
          initialDelaySeconds: 30
          periodSeconds: 10
          timeoutSeconds: 3
          failureThreshold: 3

        # Readiness probe - stop traffic if fails
        readinessProbe:
          httpGet:
            path: /health/ready
            port: 8000
          initialDelaySeconds: 10
          periodSeconds: 5
          timeoutSeconds: 3
          failureThreshold: 3

        # Startup probe - delay other probes during startup
        startupProbe:
          httpGet:
            path: /health/startup
            port: 8000
          initialDelaySeconds: 0
          periodSeconds: 5
          timeoutSeconds: 3
          failureThreshold: 30  # 30 * 5s = 150s max startup time
"""
