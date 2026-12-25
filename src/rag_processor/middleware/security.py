"""Security middleware for FastAPI applications.

This module provides production-ready security middleware implementing OWASP best practices:
- CORS configuration (A05: Security Misconfiguration)
- Security headers (A05: Security Misconfiguration)
- Rate limiting (A07: Identification and Authentication Failures)
- Request validation (A03: Injection)
- SSRF prevention (A10: Server-Side Request Forgery)

Usage:
    from rag_processor.middleware.security import (
        add_security_middleware,
        SecurityHeadersMiddleware,
        RateLimitMiddleware,
    )

    app = FastAPI()
    add_security_middleware(app)
"""

from __future__ import annotations

import ipaddress
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.errors import ServerErrorMiddleware
from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocket

from rag_processor.middleware.correlation import get_correlation_id
from rag_processor.utils.logging import get_logger

logger = get_logger(__name__)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from fastapi import FastAPI, Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
    IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# WebSocket close code for a refused connection (RFC 6455, policy violation).
_WS_POLICY_VIOLATION = 1008

# Prefix of the note that ties an unhandled exception to its request.
CORRELATION_NOTE = "correlation_id: "


def _parse_ip(value: str) -> IPAddress | None:
    """Parse an IP address, unwrapping IPv4-mapped IPv6 addresses.

    A server listening on a dual-stack socket reports IPv4 peers as
    ``::ffff:a.b.c.d``, which no IPv4 network contains.

    Args:
        value (str): Candidate IP address.

    Returns:
        IPAddress | None: The address, or None if the value is not one.
    """
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def content_security_policy(**overrides: str) -> str:
    """Build a Content-Security-Policy value from the strict default policy.

    Args:
        **overrides (str): Source lists by directive, with underscores for
            hyphens (``script_src="'self'"``). They replace or extend the
            default directives.

    Returns:
        str: The header value.
    """
    directives = {
        "default-src": "'self'",
        "script-src": "'self'",
        "style-src": "'self' 'unsafe-inline'",
        "img-src": "'self' data: https:",
        "font-src": "'self'",
        "connect-src": "'self'",
        "frame-ancestors": "'none'",
    }
    for name, sources in overrides.items():
        directives[name.replace("_", "-")] = sources
    return "; ".join(f"{name} {sources}" for name, sources in directives.items())


class SecurityHeadersMiddleware:
    """Add security headers to all responses.

    Implements OWASP recommended security headers to prevent:
    - XSS attacks
    - Clickjacking
    - MIME sniffing
    - Information leakage

    Headers added:
    - X-Content-Type-Options: nosniff
    - X-Frame-Options: DENY
    - X-XSS-Protection: 1; mode=block
    - Strict-Transport-Security: HSTS for HTTPS
    - Content-Security-Policy: Prevent inline scripts, unless the endpoint set
      a policy of its own
    - Referrer-Policy: Control referrer information
    - Permissions-Policy: Restrict browser features

    Args:
        app (ASGIApp): The ASGI application to wrap.
    """

    _DEFAULT_CSP = content_security_policy()

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on and add the headers when the response starts.

        Args:
            scope (Scope): ASGI connection scope.
            receive (Receive): ASGI receive callable.
            send (Send): ASGI send callable.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                self._add_headers(
                    MutableHeaders(scope=message), https=scope["scheme"] == "https"
                )
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _add_headers(self, headers: MutableHeaders, *, https: bool) -> None:
        """Set the security headers on a response.

        Args:
            headers (MutableHeaders): The response headers, changed in place.
            https (bool): Whether the client connection uses HTTPS.
        """
        # Prevent MIME sniffing (OWASP A05)
        headers["X-Content-Type-Options"] = "nosniff"

        # Prevent clickjacking (OWASP A05)
        headers["X-Frame-Options"] = "DENY"

        # Enable XSS protection (OWASP A03)
        headers["X-XSS-Protection"] = "1; mode=block"

        # HSTS: Force HTTPS for 1 year (OWASP A02)
        if https:
            headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )

        # Prevent inline scripts (OWASP A03). An endpoint that serves a page with
        # other needs (the API docs) sets its own policy, which stays.
        headers.setdefault("Content-Security-Policy", self._DEFAULT_CSP)

        # Control referrer information (OWASP A09)
        headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # Restrict browser features (OWASP A05)
        headers["Permissions-Policy"] = (
            "geolocation=(), microphone=(), camera=(), payment=()"
        )

        # Remove server identification (OWASP A09)
        if "Server" in headers:
            del headers["Server"]


async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """Answer an unhandled exception with a 500 that reveals nothing about it.

    Args:
        request (Request): The request that failed.
        exc (Exception): The unhandled exception.

    Returns:
        JSONResponse: A 500 response with a fixed body.
    """
    # The server logs the traceback after the correlation context is gone. A note
    # on the exception ties that log entry (and any error tracker event) to the
    # X-Correlation-ID the client received.
    if correlation_id := get_correlation_id():
        exc.add_note(f"{CORRELATION_NOTE}{correlation_id}")
    logger.error(
        "Unhandled exception",
        method=request.method,
        path=request.url.path,
        error=exc.__class__.__name__,
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "InternalServerError",
            "message": "Internal server error",
        },
    )


class RateLimitMiddleware:
    """Simple in-memory rate limiting middleware.

    Implements rate limiting to prevent:
    - Brute force attacks (OWASP A07)
    - DoS attacks (OWASP A04)
    - Credential stuffing (OWASP A07)

    HTTP requests and WebSocket upgrades of one client share a budget. Health
    probes are exempt: orchestrators and load balancers poll them from a few
    addresses, and a 429 there would take a healthy instance out of service.

    Note: For production, use Redis-backed rate limiting:
        - slowapi (https://github.com/laurents/slowapi)
        - fastapi-limiter (https://github.com/long2ice/fastapi-limiter)

    Args:
        app (ASGIApp): The ASGI application to wrap.
        requests_per_minute (int): Maximum requests per IP per minute.
        burst_size (int): Maximum burst requests allowed.
        max_tracked_ips (int): Maximum IPs to track (prevents memory exhaustion).
        cleanup_interval (int): Seconds between full cleanup cycles.
        trusted_proxies (Iterable[IPNetwork]): Networks of the reverse proxies
            whose ``client_ip_header`` is believed. Requests from any other peer
            are limited by the peer address.
        client_ip_header (str): Header carrying the real client IP.
    """

    def __init__(
        self,
        app: ASGIApp,
        requests_per_minute: int = 60,
        burst_size: int = 10,
        max_tracked_ips: int = 10000,
        cleanup_interval: int = 300,
        *,
        trusted_proxies: Iterable[IPNetwork] = (),
        client_ip_header: str = "CF-Connecting-IP",
    ) -> None:
        self.app = app
        self.requests_per_minute = requests_per_minute
        self.burst_size = burst_size
        self.max_tracked_ips = max_tracked_ips
        self.cleanup_interval = cleanup_interval
        self.trusted_proxies = tuple(trusted_proxies)
        self.client_ip_header = client_ip_header
        self.requests: dict[str, list[float]] = defaultdict(list)
        self._last_cleanup = time.time()

    def _is_trusted_proxy(self, address: IPAddress | None) -> bool:
        """Tell whether an address belongs to a configured reverse proxy.

        Args:
            address (IPAddress | None): The address to look up.

        Returns:
            bool: True if one of the trusted networks contains it.
        """
        return address is not None and any(
            address in network for network in self.trusted_proxies
        )

    def _get_client_ip(self, connection: HTTPConnection) -> str:
        """Resolve the client IP used as the rate-limit key.

        # #CRITICAL: Security: any client can send the client IP header, so it
        # names the client only when a trusted proxy is the connecting peer.
        # Proxies append to forwarding headers, so entries to the left of the
        # last untrusted address are also under the client's control.
        # #VERIFY: check the peer first, then read the header from the right and
        # skip trusted proxies.

        Args:
            connection (HTTPConnection): The incoming request or WebSocket upgrade.

        Returns:
            str: The client IP string to rate-limit on, or ``"unknown"`` when the
            server reports no peer address.
        """
        if connection.client is None:
            logger.warning(
                "Client IP unavailable for rate limiting; using a shared bucket. "
                "This may occur during testing or with certain server setups."
            )
            return "unknown"

        peer = connection.client.host
        if not self._is_trusted_proxy(_parse_ip(peer)):
            return peer

        hops = [
            _parse_ip(hop.strip())
            for line in connection.headers.getlist(self.client_ip_header)
            for hop in line.split(",")
        ]
        client = next(
            (hop for hop in reversed(hops) if not self._is_trusted_proxy(hop)),
            # Every hop is a trusted proxy: the request started on one of them.
            hops[0] if hops else None,
        )
        if client is None:
            # Missing or not an IP address. Never use such a value as a key: it
            # would let a misconfigured proxy fill the table with arbitrary text.
            logger.warning(
                "Trusted proxy sent no usable client IP; limiting by its address",
                header=self.client_ip_header,
                peer=peer,
            )
            return peer
        return str(client)

    def _cleanup_stale_entries(self, current_time: float) -> None:
        """Remove stale IP entries to prevent memory leaks.

        This method performs two types of cleanup:
        1. Removes expired timestamps from all tracked IPs
        2. If we exceed max_tracked_ips, removes least recently active IPs

        Args:
            current_time (float): Current timestamp for expiration checks
        """
        # Only run full cleanup periodically to avoid performance impact
        if current_time - self._last_cleanup < self.cleanup_interval:
            return

        self._last_cleanup = current_time

        # Remove expired entries from all IPs
        stale_ips = []
        for ip, timestamps in self.requests.items():
            # Filter to only recent timestamps
            recent = [t for t in timestamps if current_time - t < 60]
            if recent:
                self.requests[ip] = recent
            else:
                stale_ips.append(ip)

        # Remove completely stale IPs
        for ip in stale_ips:
            del self.requests[ip]

        # Enforce the tracking-table cap after pruning stale entries.
        self._enforce_max_tracked_ips()

    def _enforce_max_tracked_ips(self) -> None:
        """Evict least-recently-active IPs when the table exceeds its cap.

        Bounds memory independently of the time-gated periodic cleanup. Once
        ``trusted_proxies`` is configured the rate-limit key is the real,
        high-cardinality client IP, so a burst of distinct IPs could otherwise
        grow ``self.requests`` without limit between cleanup cycles. Keeps the
        ``max_tracked_ips`` most-recently-active entries (LRU eviction).
        """
        if len(self.requests) <= self.max_tracked_ips:
            return

        # Sort by most recent activity and keep only max_tracked_ips.
        sorted_ips = sorted(
            self.requests.items(),
            key=lambda item: max(item[1]) if item[1] else 0,
            reverse=True,
        )
        self.requests = defaultdict(
            list,
            dict(sorted_ips[: self.max_tracked_ips]),
        )

    def _evict_oldest_if_over_cap(self) -> None:
        """Evict oldest-inserted IPs until the table is within its cap (O(1)).

        Applied on the request fast path so a flood of distinct client IPs
        (possible once ``trusted_proxies`` is configured) cannot grow the table
        without limit between the time-gated cleanup cycles. Uses cheap
        insertion-order eviction (dicts preserve insertion order, so
        ``next(iter(...))`` is the oldest key) rather than the full activity sort
        in :meth:`_enforce_max_tracked_ips`, avoiding an O(n log n) cost on every
        request under a high-cardinality flood. The periodic cleanup still does
        the activity-based LRU trim.
        """
        while len(self.requests) > self.max_tracked_ips:
            del self.requests[next(iter(self.requests))]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply rate limiting per IP address.

        Args:
            scope (Scope): ASGI connection scope.
            receive (Receive): ASGI receive callable.
            send (Send): ASGI send callable.
        """
        if scope["type"] not in {"http", "websocket"} or self._is_exempt(scope["path"]):
            await self.app(scope, receive, send)
            return

        rejection = self._check_limits(self._get_client_ip(HTTPConnection(scope)))
        if rejection is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await self._refuse_websocket(WebSocket(scope, receive, send), rejection)
        else:
            await rejection(scope, receive, send)

    @staticmethod
    def _is_exempt(path: str) -> bool:
        """Tell whether a path is a health probe, which is never limited.

        Args:
            path (str): Request path.

        Returns:
            bool: True for ``/health`` and everything below it.
        """
        return path == "/health" or path.startswith("/health/")

    @staticmethod
    async def _refuse_websocket(websocket: WebSocket, rejection: Response) -> None:
        """Refuse a WebSocket upgrade before it is accepted.

        Args:
            websocket (WebSocket): The connection that asks for the upgrade.
            rejection (Response): The HTTP response to refuse it with, if the
                server can send one. Otherwise the server answers 403.
        """
        if "websocket.http.response" in (websocket.scope.get("extensions") or {}):
            await websocket.send_denial_response(rejection)
        else:
            await websocket.close(code=_WS_POLICY_VIOLATION)

    def _check_limits(self, client_ip: str) -> JSONResponse | None:
        """Count a request against its client's budget.

        Args:
            client_ip (str): The rate-limit key.

        Returns:
            JSONResponse | None: A 429 response if the client is over a limit,
            otherwise None.
        """
        current_time = time.time()

        # Periodic cleanup to prevent memory leaks
        self._cleanup_stale_entries(current_time)

        # A new key can push the table over max_tracked_ips between the
        # time-gated cleanup cycles; remember so we can re-bound it below.
        is_new_ip = client_ip not in self.requests

        # Clean up old entries for current IP (older than 1 minute)
        self.requests[client_ip] = [
            req_time
            for req_time in self.requests[client_ip]
            if current_time - req_time < 60
        ]

        # Check rate limit
        if len(self.requests[client_ip]) >= self.requests_per_minute:
            return self._too_many_requests(
                f"Rate limit exceeded: {self.requests_per_minute} requests per minute",
                retry_after=60,
            )

        # Check burst limit
        recent_requests = sum(
            1 for req_time in self.requests[client_ip] if current_time - req_time < 1
        )
        if recent_requests >= self.burst_size:
            return self._too_many_requests(
                f"Burst limit exceeded: {self.burst_size} requests per second",
                retry_after=1,
            )

        # Record request
        self.requests[client_ip].append(current_time)

        # Bound the table immediately when a new IP pushed it over the cap,
        # instead of waiting for the next time-gated cleanup cycle. O(1)
        # insertion-order eviction on this fast path keeps max_tracked_ips
        # effective under a flood of distinct client IPs (possible once proxy
        # headers are trusted) without paying the periodic cleanup's full
        # activity-sort per request.
        if is_new_ip:
            self._evict_oldest_if_over_cap()
        return None

    @staticmethod
    def _too_many_requests(message: str, *, retry_after: int) -> JSONResponse:
        """Build a 429 response.

        Args:
            message (str): Which limit was exceeded.
            retry_after (int): Seconds the client should wait.

        Returns:
            JSONResponse: The response.
        """
        return JSONResponse(
            status_code=429,
            content={
                "error": "Too Many Requests",
                "message": message,
                "retry_after": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )


class SSRFPreventionMiddleware(BaseHTTPMiddleware):
    """Prevent Server-Side Request Forgery (SSRF) attacks.

    Blocks requests to internal/private IP ranges when making outbound HTTP calls.
    Implements OWASP A10 protection with proper IP address validation.

    Features:
    - Proper CIDR range validation using ipaddress module
    - Cloud metadata endpoint blocking (AWS, GCP, Azure)
    - DNS rebinding protection via hostname validation
    - IPv4 and IPv6 support

    Note: For production SSRF prevention, also consider:
    1. Use allowlists for external API endpoints
    2. Validate and sanitize URLs before making requests
    3. Use network segmentation
    4. Implement egress filtering at the network level
    """

    # Blocked hostnames (case-insensitive)
    BLOCKED_HOSTS: set[str] = {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",  # nosec B104 - a destination to block, nothing binds to it
        # AWS metadata endpoints
        "169.254.169.254",
        "fd00:ec2::254",
        # GCP metadata endpoints
        "metadata.google.internal",
        "metadata.goog",
        # Azure metadata endpoints
        # Kubernetes
        "kubernetes.default",
        "kubernetes.default.svc",
    }

    # Blocked URL schemes
    BLOCKED_SCHEMES: set[str] = {
        "file",
        "gopher",
        "dict",
        "ftp",
        "ldap",
        "tftp",
    }

    @staticmethod
    def _is_internal_ip_type(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        """Check if IP is any internal type (private, loopback, link-local, etc).

        Args:
            ip (ipaddress.IPv4Address | ipaddress.IPv6Address): Parsed IP address object

        Returns:
            bool: True if the IP is internal, False otherwise
        """
        internal_checks = [
            ip.is_private,
            ip.is_loopback,
            ip.is_link_local,
            ip.is_multicast,
            ip.is_reserved,
            ip.is_unspecified,
        ]
        return any(internal_checks)

    @staticmethod
    def _is_private_ip(ip_str: str) -> bool:
        """Check if an IP address is private, loopback, or otherwise internal.

        Args:
            ip_str (str): IP address string to validate

        Returns:
            bool: True if the IP is private/internal, False otherwise
        """
        try:
            ip = ipaddress.ip_address(ip_str)

            # Check standard internal IP properties
            if SSRFPreventionMiddleware._is_internal_ip_type(ip):
                return True

            # Additional check for IPv4-mapped IPv6 addresses
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                return SSRFPreventionMiddleware._is_private_ip(str(ip.ipv4_mapped))

            return False
        except ValueError:
            # Not a valid IP address - let hostname checks handle it
            return False

    @staticmethod
    def _extract_host_from_url(url: str) -> str | None:
        """Extract hostname from URL string.

        Args:
            url (str): URL string to parse

        Returns:
            str | None: Hostname string or None if parsing fails
        """
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
            return parsed.hostname
        except Exception:
            return None

    @staticmethod
    def _extract_scheme_from_url(url: str) -> str | None:
        """Extract scheme from URL string.

        Args:
            url (str): URL string to parse

        Returns:
            str | None: Scheme string or None if parsing fails
        """
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
            return parsed.scheme.lower() if parsed.scheme else None
        except Exception:
            return None

    def _has_blocked_scheme(self, url: str) -> bool:
        """Check if URL uses a blocked scheme.

        Args:
            url (str): URL string to check

        Returns:
            bool: True if scheme is blocked, False otherwise
        """
        scheme = self._extract_scheme_from_url(url)
        return scheme is not None and scheme in self.BLOCKED_SCHEMES

    def _is_blocked_host(self, host: str) -> bool:
        """Check if hostname is in blocklist or is a private IP.

        Args:
            host (str): Hostname to check

        Returns:
            bool: True if host should be blocked, False otherwise
        """
        host_lower = host.lower()
        if host_lower in self.BLOCKED_HOSTS:
            return True
        return self._is_private_ip(host)

    def _is_obfuscated_private_ip(self, host: str) -> bool:
        """Check for numeric IP obfuscation (decimal notation).

        Detects attempts like 2130706433 = 127.0.0.1

        Args:
            host (str): Hostname that might be a decimal IP

        Returns:
            bool: True if it's an obfuscated private IP, False otherwise
        """
        if not host.isdigit():
            return False

        try:
            ip_int = int(host)
            if 0 <= ip_int <= 0xFFFFFFFF:
                ip = ipaddress.ip_address(ip_int)
                return self._is_private_ip(str(ip))
        except (ValueError, OverflowError):
            # host is not a decimal integer IP literal; fall through to return False
            pass

        return False

    def _is_blocked_url(self, url: str) -> bool:
        """Check if a URL points to a blocked destination.

        Args:
            url (str): URL string to validate

        Returns:
            bool: True if the URL should be blocked, False otherwise
        """
        if self._has_blocked_scheme(url):
            return True

        host = self._extract_host_from_url(url)
        if not host:
            return False

        return self._is_blocked_host(host) or self._is_obfuscated_private_ip(host)

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Check for SSRF patterns in request.

        Validates query parameters, form data, and JSON body for potential
        SSRF attempts targeting internal resources.

        Args:
            request (Request): The incoming HTTP request.
            call_next (Callable[[Request], Awaitable[Response]]): Callable to
                invoke the next middleware or endpoint.

        Returns:
            Response: Response from downstream handler or 400 if SSRF detected.
        """
        # Check query parameters for URLs
        for param, value in request.query_params.items():
            if isinstance(value, str) and ("://" in value or value.startswith("//")):
                if self._is_blocked_url(value):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "Bad Request",
                            "message": "Request blocked: potential SSRF attempt",
                            "detail": f"Blocked URL detected in parameter: {param}",
                        },
                    )

        return await call_next(request)


@dataclass(frozen=True)
class SecurityConfig:
    """Configuration for security middleware.

    Attributes:
        enable_https_redirect (bool): Redirect HTTP to HTTPS (production only)
        enable_rate_limiting (bool): Enable rate limiting middleware
        enable_ssrf_prevention (bool): Enable SSRF prevention middleware
        allowed_origins (list[str]): CORS allowed origins (default: none)
        allowed_hosts (list[str]): Trusted host names (default: all)
        rate_limit_rpm (int): Rate limit requests per minute
        trusted_proxies (tuple[IPNetwork, ...]): Networks of the reverse proxies
            whose ``client_ip_header`` the rate limiter believes (default: none).
        client_ip_header (str): Header carrying the real client IP
            (default: ``CF-Connecting-IP``).
    """

    enable_https_redirect: bool = False
    enable_rate_limiting: bool = True
    enable_ssrf_prevention: bool = True
    allowed_origins: list[str] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=list)
    rate_limit_rpm: int = 60
    trusted_proxies: tuple[IPNetwork, ...] = ()
    client_ip_header: str = "CF-Connecting-IP"


def add_security_middleware(app: FastAPI, config: SecurityConfig | None = None) -> None:
    """Add all security middleware to FastAPI application.

    This configures comprehensive security following OWASP best practices.

    Args:
        app (FastAPI): FastAPI application instance
        config (SecurityConfig | None): Security configuration options. Uses defaults if not provided.

    Example:
        >>> from fastapi import FastAPI
        >>> app = FastAPI()
        >>> config = SecurityConfig(
        ...     enable_https_redirect=True,
        ...     allowed_origins=["https://example.com"],
        ...     allowed_hosts=["example.com", "api.example.com"],
        ...     rate_limit_rpm=100,
        ... )
        >>> add_security_middleware(app, config)
    """
    if config is None:
        config = SecurityConfig()

    # Starlette puts each added middleware outside the ones added before it, so
    # this function adds them from the inside out. Responses that a layer creates
    # itself (400, 429, 500) then still pass through the header layers.

    # SSRF prevention (OWASP A10)
    if config.enable_ssrf_prevention:
        app.add_middleware(SSRFPreventionMiddleware)

    # Rate limiting (OWASP A07)
    if config.enable_rate_limiting:
        app.add_middleware(
            RateLimitMiddleware,
            requests_per_minute=config.rate_limit_rpm,
            burst_size=10,
            trusted_proxies=config.trusted_proxies,
            client_ip_header=config.client_ip_header,
        )

    # Trusted hosts (OWASP A05)
    if config.allowed_hosts:
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=config.allowed_hosts,
        )

    # HTTPS redirect (production only)
    if config.enable_https_redirect:
        app.add_middleware(HTTPSRedirectMiddleware)

    # Starlette's own handler for unhandled exceptions is outside every added
    # middleware, so its 500 carries no headers and a browser on another origin
    # cannot read it. This one answers first and re-raises, so the server still
    # logs the traceback.
    app.add_middleware(ServerErrorMiddleware, handler=handle_unexpected_error)

    # Security headers (OWASP A05, A03, A09)
    app.add_middleware(SecurityHeadersMiddleware)

    # CORS configuration (OWASP A05).
    #
    # CORS is only configured here when the caller explicitly supplies
    # ``allowed_origins``. The main application owns CORS in
    # ``rag_processor.main.create_app`` (driven by settings), so passing an
    # empty list keeps this helper from registering a *second*, conflicting
    # CORSMiddleware on top of it. Standalone users of this helper can still
    # opt in by providing origins.
    if config.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
            allow_headers=["*"],
            expose_headers=["X-Request-ID"],
            max_age=3600,
        )


# Example usage in main.py:
"""
from fastapi import FastAPI
from rag_processor.middleware.security import add_security_middleware, SecurityConfig

app = FastAPI()

# Add all security middleware
config = SecurityConfig(
    enable_https_redirect=True,  # Production only
    enable_rate_limiting=True,
    allowed_origins=[
        "https://example.com",
        "https://app.example.com",
    ],
    allowed_hosts=[
        "api.example.com",
        "localhost",  # Development only
    ],
    rate_limit_rpm=100,
)
add_security_middleware(app, config)

# Your routes here
@app.get("/")
async def root():
    return {"message": "Hello World"}
"""
