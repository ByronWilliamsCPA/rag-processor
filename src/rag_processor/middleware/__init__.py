"""Security middleware for API applications.

This package provides production-ready security middleware implementing
OWASP best practices for web applications.
"""

from __future__ import annotations

from rag_processor.middleware.correlation import (
    CORRELATION_ID_HEADER,
    REQUEST_ID_HEADER,
    SPAN_ID_HEADER,
    TRACE_ID_HEADER,
    CorrelationMiddleware,
    correlation_context_processor,
    generate_correlation_id,
    get_correlation_id,
    get_request_id,
    get_span_id,
    get_trace_id,
    set_correlation_id,
)
from rag_processor.middleware.log_redaction import redact_tokens_in_server_logs
from rag_processor.middleware.origin import OriginCheckMiddleware, is_origin_allowed
from rag_processor.middleware.security import (
    RateLimitMiddleware,
    SecurityConfig,
    SecurityHeadersMiddleware,
    SSRFPreventionMiddleware,
    add_security_middleware,
)

__all__ = [
    "CORRELATION_ID_HEADER",
    "REQUEST_ID_HEADER",
    "SPAN_ID_HEADER",
    "TRACE_ID_HEADER",
    "CorrelationMiddleware",
    "OriginCheckMiddleware",
    "RateLimitMiddleware",
    "SSRFPreventionMiddleware",
    "SecurityConfig",
    "SecurityHeadersMiddleware",
    "add_security_middleware",
    "correlation_context_processor",
    "generate_correlation_id",
    "get_correlation_id",
    "get_request_id",
    "get_span_id",
    "get_trace_id",
    "is_origin_allowed",
    "redact_tokens_in_server_logs",
    "set_correlation_id",
]
