"""Cloudflare Access JWT validation middleware.

Validates JWT tokens from Cloudflare Access and extracts user context.
Supports bypass mode for local development without Cloudflare.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, ClassVar

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey  # noqa: TC002
from jwt.algorithms import RSAAlgorithm
from pydantic import ValidationError as ClaimsValidationError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from rag_processor.auth.models import CloudflareUser, TokenClaims
from rag_processor.core.config import settings
from rag_processor.core.exceptions import AuthorizationError, ExternalServiceError
from rag_processor.utils.logging import get_logger

UTC = timezone.utc  # noqa: UP017

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request
    from starlette.responses import Response

logger = get_logger(__name__)

# Header name for Cloudflare Access JWT
CF_ACCESS_JWT_HEADER = "Cf-Access-Jwt-Assertion"

# Type alias for JWKS structure
JWKSData = dict[str, Any]

# While cached keys are usable, the minimum time between two JWKS fetches that a
# request can provoke: a forced refresh for an unknown key ID, or a retry after a
# failed fetch.
_JWKS_COOLDOWN_SECONDS = 30.0

# Without usable keys nobody can sign in, so try again much sooner, but not once
# per request.
_JWKS_RETRY_SECONDS = 5.0

# Shown to clients when a token cannot be checked for lack of keys.
_JWKS_UNAVAILABLE = "Authentication service unavailable"
_JWKS_SERVICE = "cloudflare-access"


class _JWKSCache:
    """Simple cache for JWKS keys."""

    def __init__(self) -> None:
        self.data: JWKSData = {}
        self.timestamp: float = 0
        self.ttl: float = 3600  # 1 hour
        self.cooldown_until: float = 0
        self.retry_at: float = 0

    def is_valid(self) -> bool:
        """Check if cache is still valid.

        Returns:
            bool: True if cache has data and TTL hasn't expired.
        """
        return bool(self.data) and (time.time() - self.timestamp) < self.ttl

    def is_usable(self) -> bool:
        """Check if the keys may still verify tokens when no refresh is possible.

        Returns:
            bool: True until ``jwks_stale_seconds`` after the TTL has expired.
        """
        max_age = self.ttl + settings.jwks_stale_seconds
        return bool(self.data) and (time.time() - self.timestamp) < max_age

    def start_cooldown(self) -> None:
        """Hold back further provoked fetches for the cooldown period."""
        self.cooldown_until = time.time() + _JWKS_COOLDOWN_SECONDS

    def update(self, data: JWKSData) -> None:
        """Update cache with new data.

        Args:
            data (JWKSData): JWKS data to cache.
        """
        self.data = data
        self.timestamp = time.time()

    def clear(self) -> None:
        """Clear the cache."""
        self.data = {}
        self.timestamp = 0
        self.cooldown_until = 0
        self.retry_at = 0


_jwks_cache = _JWKSCache()

# Serializes concurrent JWKS refreshes so a cache miss under load triggers a
# single upstream fetch instead of a stampede against Cloudflare's endpoint.
#
# Created at import time. On Python 3.10+ this binds to the running loop lazily
# on first await, and the app runs a single event loop, so this is safe in
# production. The only latent risk is tests that spin up multiple event loops
# and share this module-level lock across them; if that ever arises, construct
# the lock inside the loop (e.g. a lazily-initialised per-loop lock) instead.
_jwks_lock = asyncio.Lock()

# Leeway (seconds) applied to JWT exp/iat/nbf to tolerate minor clock skew.
# Shared by the HTTP middleware and the WebSocket verification path so both
# accept exactly the same tokens.
_JWT_LEEWAY_SECONDS = 5


async def _load_jwks(*, force_refresh: bool = False) -> JWKSData:
    """Return JWKS, fetching from Cloudflare on cache miss under a lock.

    Uses double-checked locking: the common case (valid cache) returns without
    acquiring the lock; on a miss, the lock is taken and the cache re-checked so
    only one coroutine performs the upstream fetch.

    # #CRITICAL: External Resources: anyone can send a token with a made-up key
    # ID, and the certs endpoint can be down when the cache expires. Neither may
    # turn into a stream of upstream fetches or lock out users whose keys are
    # still cached.
    # #VERIFY: start a cooldown after every forced or failed fetch, fall back to
    # the cached keys for at most ``jwks_stale_seconds`` past their TTL, and
    # without usable keys fetch at most once per retry interval.

    Args:
        force_refresh (bool): If True, refetch even if the cached value is valid,
            unless the cooldown is running.

    Returns:
        JWKSData: The JWKS dictionary with public keys.

    Raises:
        ExternalServiceError: If the keys cannot be fetched and no cached keys are
            usable.
    """
    if not force_refresh:
        if _jwks_cache.is_valid():
            return _jwks_cache.data
        # A refresh is running. Waiting for it could take until the fetch times
        # out, so verify with the keys at hand.
        if _jwks_lock.locked() and _jwks_cache.is_usable():
            return _jwks_cache.data

    # Snapshot before contending for the lock so we can detect a fetch that
    # another coroutine completed while we waited (covers the force_refresh
    # path too, where the is_valid() re-check alone would not short-circuit).
    cache_ts_before_lock = _jwks_cache.timestamp

    async with _jwks_lock:
        # Another coroutine may have refreshed while we waited for the lock. For
        # a normal load a valid cache is enough; for a forced refresh, only a
        # refresh newer than our snapshot counts as fresh enough to reuse.
        refreshed_during_wait = _jwks_cache.timestamp != cache_ts_before_lock
        if _jwks_cache.is_valid() and (not force_refresh or refreshed_during_wait):
            return _jwks_cache.data

        if _jwks_cache.is_usable():
            if time.time() < _jwks_cache.cooldown_until:
                return _jwks_cache.data
        elif time.time() < _jwks_cache.retry_at:
            # Also ends the wait of requests that queued behind a failed fetch,
            # which would otherwise each sit through their own timeout in turn.
            raise ExternalServiceError(_JWKS_UNAVAILABLE, service_name=_JWKS_SERVICE)

        return await _refresh_jwks(forced=force_refresh)


async def _refresh_jwks(*, forced: bool) -> JWKSData:
    """Fetch the JWKS and update the cache, or fall back to usable cached keys.

    Must be called with ``_jwks_lock`` held.

    Args:
        forced (bool): Whether the fetch was provoked by an unknown key ID.

    Returns:
        JWKSData: The fetched keys, or the cached ones if the fetch failed.

    Raises:
        ExternalServiceError: If the fetch failed and no cached keys are usable.
    """
    try:
        jwks, keys_count = await _fetch_jwks()
    except (httpx.HTTPError, ValueError, jwt.InvalidTokenError) as exc:
        _jwks_cache.start_cooldown()
        _jwks_cache.retry_at = time.time() + _JWKS_RETRY_SECONDS
        serve_cached = _jwks_cache.is_usable()
        logger.warning(
            "Could not refresh JWKS",
            error=str(exc),
            error_type=exc.__class__.__name__,
            serving_cached_keys=serve_cached,
        )
        if serve_cached:
            return _jwks_cache.data
        raise ExternalServiceError(
            _JWKS_UNAVAILABLE, service_name=_JWKS_SERVICE
        ) from exc

    _jwks_cache.update(jwks)
    if forced:
        _jwks_cache.start_cooldown()
    logger.debug("Refreshed JWKS cache", keys_count=keys_count)
    return jwks


async def _fetch_jwks() -> tuple[JWKSData, int]:
    """Fetch and validate the JWKS from Cloudflare's certs endpoint.

    Returns:
        tuple[JWKSData, int]: The validated JWKS document and its key count.
    """
    jwks_url = f"https://{settings.cloudflare_team_domain}/cdn-cgi/access/certs"
    async with httpx.AsyncClient() as client:  # nosec B113 - timeout below
        response = await client.get(jwks_url, timeout=10.0)
        response.raise_for_status()
        raw_payload: object = response.json()
    return _parse_jwks_payload(raw_payload)


def _parse_jwks_payload(payload: object) -> tuple[JWKSData, int]:
    """Validate a raw JWKS payload at the trust boundary before caching.

    Cloudflare's certs endpoint is trusted, but the response is still untyped
    JSON entering the auth path. Reject anything that is not an object with a
    ``keys`` list of objects each carrying a string ``kid`` so malformed data
    fails fast here instead of surfacing later during key resolution.

    Args:
        payload (object): The decoded JSON body from the JWKS endpoint.

    Returns:
        tuple[JWKSData, int]: A tuple of the validated JWKS document and its key count.

    Raises:
        jwt.InvalidTokenError: If the payload shape is invalid.
    """
    if not isinstance(payload, dict):
        msg = "JWKS payload is not a JSON object"
        raise jwt.InvalidTokenError(msg)
    raw_keys: object = payload.get("keys")
    if not isinstance(raw_keys, list):
        msg = "JWKS payload missing 'keys' list"
        raise jwt.InvalidTokenError(msg)
    keys: list[dict[str, object]] = []
    for key in raw_keys:
        if not isinstance(key, dict) or not isinstance(key.get("kid"), str):
            msg = "JWKS key entry missing string 'kid'"
            raise jwt.InvalidTokenError(msg)
        keys.append(key)
    return {"keys": keys}, len(keys)


async def _resolve_signing_key(jwks: JWKSData, token: str) -> RSAPublicKey:
    """Resolve a token's signing key, refreshing JWKS once on a key miss.

    Cloudflare rotates Access signing keys within the cache TTL. On a missing
    ``kid`` we force-refresh the JWKS and retry once so a valid token signed
    with a freshly rotated key is not rejected until the cache expires.

    # #CRITICAL: Security: auth flow: a stale JWKS cache must not reject
    # tokens signed by a freshly rotated Cloudflare key (user-facing outage).
    # #VERIFY: force-refresh and retry key resolution exactly once on a miss.

    Args:
        jwks (JWKSData): The currently cached JWKS document.
        token (str): The JWT whose signing key is being resolved.

    Returns:
        RSAPublicKey: The matching RSA public key.

    Raises:
        jwt.InvalidTokenError: If the key is missing even after a refresh.
    """
    try:
        return _resolve_key_or_raise(jwks, token)
    except jwt.InvalidTokenError as exc:
        if "not found in JWKS" not in str(exc):
            raise
        refreshed = await _load_jwks(force_refresh=True)
        return _resolve_key_or_raise(refreshed, token)


def _select_rsa_key(jwks: JWKSData, kid: str) -> RSAPublicKey | None:
    """Find the RSA public key matching ``kid`` in a JWKS document.

    Args:
        jwks (JWKSData): JWKS dictionary.
        kid (str): Key ID to find.

    Returns:
        RSAPublicKey | None: The RSA public key, or None if no key matches.
    """
    keys_list: list[dict[str, Any]] = jwks.get("keys", [])
    for key in keys_list:
        if key.get("kid") == kid:
            return RSAAlgorithm.from_jwk(key)  # type: ignore[return-value]
    return None


def _decode_cf_jwt(token: str, rsa_key: RSAPublicKey) -> dict[str, Any]:
    """Validate and decode a Cloudflare Access JWT.

    Single source of truth for signature/audience/issuer validation and clock
    skew handling, shared by the HTTP middleware and the WebSocket path.

    Args:
        token (str): The JWT string.
        rsa_key (RSAPublicKey): The RSA public key to verify the signature against.

    Returns:
        dict[str, Any]: The decoded token payload (claims).
    """
    return jwt.decode(
        token,
        rsa_key,
        algorithms=["RS256"],
        audience=settings.cloudflare_audience_tag,
        issuer=f"https://{settings.cloudflare_team_domain}",
        leeway=_JWT_LEEWAY_SECONDS,
    )


async def _authenticate(jwks: JWKSData, token: str) -> CloudflareUser:
    """Verify a token and return the user it identifies.

    The one path from token to user, shared by the HTTP middleware and the
    WebSocket endpoint so both accept exactly the same tokens.

    Args:
        jwks (JWKSData): The currently cached JWKS document.
        token (str): The JWT string.

    Returns:
        CloudflareUser: The authenticated user.

    Raises:
        AuthorizationError: If the token belongs to a service token, not a user.
        jwt.InvalidTokenError: If the token is invalid or lacks required claims.
    """
    rsa_key = await _resolve_signing_key(jwks, token)
    payload = _decode_cf_jwt(token, rsa_key)

    # Cloudflare identifies a service token by its client ID in common_name and
    # sends no email and an empty sub. Batches are owned by a user, so there is
    # nobody to attribute its uploads to.
    if payload.get("common_name") and not payload.get("email"):
        logger.warning("Rejected service token", common_name=payload["common_name"])
        msg = "Service tokens are not supported; sign in as a user"
        raise AuthorizationError(msg)

    try:
        return TokenClaims(**payload).to_user()
    except ClaimsValidationError as exc:
        # The error text quotes claim values, so keep only which claims failed.
        fields = sorted({str(error["loc"][0]) for error in exc.errors()})
        msg = f"Unexpected token claims: {', '.join(fields)}"
        raise jwt.InvalidTokenError(msg) from None


def _resolve_key_or_raise(jwks: JWKSData, token: str) -> RSAPublicKey:
    """Extract the ``kid`` from a token and resolve its RSA key.

    Args:
        jwks (JWKSData): JWKS dictionary.
        token (str): The JWT string (header is read unverified to get the ``kid``).

    Returns:
        RSAPublicKey: The matching RSA public key.

    Raises:
        jwt.InvalidTokenError: If the token has no ``kid`` or no key matches.
    """
    unverified_header = jwt.get_unverified_header(token)
    kid = unverified_header.get("kid")
    if not kid:
        msg = "Token missing key ID"
        raise jwt.InvalidTokenError(msg)

    rsa_key = _select_rsa_key(jwks, kid)
    if not rsa_key:
        msg = f"Key {kid} not found in JWKS"
        raise jwt.InvalidTokenError(msg)
    return rsa_key


class CloudflareAuthMiddleware(BaseHTTPMiddleware):
    """Middleware to validate Cloudflare Access JWT tokens.

    Validates the JWT signature using Cloudflare's JWKS endpoint and
    extracts user information into request.state.user.

    For local development, set CLOUDFLARE_ENABLED=false to use bypass mode
    which creates a mock user without requiring Cloudflare authentication.
    """

    # Paths that don't require authentication
    PUBLIC_PATHS: ClassVar[set[str]] = {
        "/health",
        "/health/",
        "/health/live",
        "/health/ready",
        "/health/startup",
        "/metrics",
        "/docs",
        "/openapi.json",
        "/redoc",
    }

    async def dispatch(  # noqa: PLR0911 - Multiple returns for clarity
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Process request and validate JWT if required.

        Args:
            request (Request): Incoming HTTP request.
            call_next (Callable[[Request], Awaitable[Response]]): Next middleware or route handler.

        Returns:
            Response: Response from downstream handler, or an error: 401 for a
            missing or invalid token, 403 for a service token, 503 when the
            signing keys are unavailable.
        """
        # Skip auth for public paths
        if self._is_public_path(request.url.path):
            return await call_next(request)

        # Bypass mode for local development. This grants every request a fixed
        # mock identity with the "developers" group, so it must never be enabled
        # in production. Log a critical warning on every request to make
        # misconfiguration obvious in production logs.
        if not settings.cloudflare_enabled:
            logger.critical(
                "Cloudflare auth is DISABLED - all requests are authenticated as "
                "the bypass user. This must only be used for local development.",
                path=request.url.path,
            )
            request.state.user = self._get_bypass_user()
            return await call_next(request)

        # Extract JWT from header
        token = request.headers.get(CF_ACCESS_JWT_HEADER)
        if not token:
            return self._unauthorized_response("Missing authentication token")

        # Validate token and extract user
        try:
            user = await self._validate_token(token)
            request.state.user = user
        except AuthorizationError as e:
            return self._error_response(403, e.message)
        except ExternalServiceError as e:
            return self._error_response(503, e.message)
        except jwt.ExpiredSignatureError:
            return self._unauthorized_response("Token has expired")
        except jwt.InvalidAudienceError:
            return self._unauthorized_response("Invalid token audience")
        except jwt.InvalidTokenError as e:
            logger.warning("Invalid JWT token", error=str(e))
            return self._unauthorized_response("Invalid authentication token")
        except Exception:
            logger.exception("Unexpected error during token validation")
            return self._unauthorized_response("Authentication failed")

        return await call_next(request)

    def _is_public_path(self, path: str) -> bool:
        """Check if path is public and doesn't require auth.

        Args:
            path (str): Request URL path.

        Returns:
            bool: True if path is public.
        """
        # Exact match, or anything in the /health/ folder
        return path in self.PUBLIC_PATHS or path.startswith("/health/")

    def _get_bypass_user(self) -> CloudflareUser:
        """Create mock user for local development bypass mode.

        Returns:
            CloudflareUser: Mock CloudflareUser for development.
        """
        now = datetime.now(tz=UTC)
        return CloudflareUser(
            email="dev@localhost",
            user_id="dev-user-001",
            groups=["developers"],
            issued_at=now,
            expires_at=now,
        )

    async def _validate_token(self, token: str) -> CloudflareUser:
        """Validate JWT token and extract user.

        Args:
            token (str): JWT token string from header.

        Returns:
            CloudflareUser: CloudflareUser extracted from token claims.
        """
        return await _authenticate(await self._get_jwks(), token)

    async def _get_jwks(self) -> JWKSData:
        """Fetch JWKS from Cloudflare with caching.

        Thin wrapper around the shared :func:`_load_jwks` loader. Kept as an
        instance method so it remains an overridable seam for tests.

        Returns:
            JWKSData: JWKS dictionary with public keys.
        """
        return await _load_jwks()

    def _find_key(self, jwks: JWKSData, kid: str) -> RSAPublicKey | None:
        """Find RSA key by key ID in JWKS.

        Args:
            jwks (JWKSData): JWKS dictionary.
            kid (str): Key ID to find.

        Returns:
            RSAPublicKey | None: RSA public key or None if not found.
        """
        return _select_rsa_key(jwks, kid)

    def _unauthorized_response(self, detail: str) -> JSONResponse:
        """Create 401 Unauthorized response.

        Args:
            detail (str): Error detail message.

        Returns:
            JSONResponse: JSONResponse with 401 status.
        """
        return self._error_response(401, detail)

    def _error_response(self, status_code: int, detail: str) -> JSONResponse:
        """Create an error response.

        Args:
            status_code (int): HTTP status code.
            detail (str): Error detail message, shown to the client.

        Returns:
            JSONResponse: The response.
        """
        return JSONResponse(status_code=status_code, content={"detail": detail})


def clear_jwks_cache() -> None:
    """Clear the JWKS cache.

    Useful for testing or forcing a refresh.
    """
    _jwks_cache.clear()


async def verify_cloudflare_token(token: str) -> dict[str, Any]:
    """Verify a Cloudflare Access JWT token.

    Standalone function for verifying tokens outside the middleware context,
    such as WebSocket connections.

    Args:
        token (str): JWT token string.

    Returns:
        dict[str, Any]: Dictionary with user info (email, user_id) and when the
        token expires (expires_at, seconds since the epoch, or None).
    """
    user = await _authenticate(await _load_jwks(), token)
    return {
        "email": user.email,
        "user_id": user.user_id,
        # Seconds since the epoch; the WebSocket closes itself when this passes.
        "expires_at": user.expires_at.timestamp(),
    }
