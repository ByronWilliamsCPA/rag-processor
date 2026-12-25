"""Optional error tracking with Sentry.

Set ``SENTRY_DSN`` and install the ``monitoring`` extra to report unhandled
exceptions and ERROR log entries. Without a DSN nothing is imported or sent.

Uploaded documents are confidential and requests carry access tokens, so events
never contain request bodies, query strings, local variables or any header
outside a short allowlist.

Environment variables:
    SENTRY_DSN: Project DSN; enables reporting.
    SENTRY_ENVIRONMENT: Environment name. Defaults to RAG_PROCESSOR_ENVIRONMENT.
    SENTRY_RELEASE: Release name. Defaults to the package version.
    SENTRY_TRACES_SAMPLE_RATE: Share of requests to trace, 0.0 to 1.0.
    SENTRY_PROFILES_SAMPLE_RATE: Share of traced requests to profile, 0.0 to 1.0.
"""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING

from rag_processor import __version__
from rag_processor.core.config import settings
from rag_processor.middleware.correlation import get_correlation_id
from rag_processor.middleware.security import (
    CORRELATION_NOTE,
    handle_unexpected_error,
)
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint

logger = get_logger(__name__)

_DEFAULT_SAMPLE_RATE = 0.1

# Terminal color codes, which the console log format puts into every message.
_ANSI_CODE = re.compile(r"\x1b\[[0-9;]*m")

# Request headers that help to diagnose an error and identify nobody.
_REPORTED_HEADERS = frozenset(
    {
        "accept",
        "content-length",
        "content-type",
        "host",
        "user-agent",
        "x-correlation-id",
        "x-request-id",
    }
)


def init_sentry() -> bool:
    """Start error reporting if ``SENTRY_DSN`` is set.

    Call this before the application or the worker is created: the integrations
    hook into FastAPI and RQ when Sentry is initialized.

    # #ASSUME: External Resources: sentry-sdk is an optional extra, and a
    # configured DSN without it would silently report nothing.
    # #VERIFY: log a warning when the DSN is set but the SDK is missing.

    Returns:
        bool: True if errors are being reported. False without a DSN, without
        the SDK, or with a DSN that the SDK cannot read.
    """
    dsn = os.getenv("SENTRY_DSN")
    if not dsn:
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger
        from sentry_sdk.integrations.rq import RqIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration
        from sentry_sdk.utils import BadDsn
    except ImportError:
        logger.warning(
            "SENTRY_DSN is set but sentry-sdk is not installed, so no errors are "
            "reported. Install the 'monitoring' extra."
        )
        return False

    environment = os.getenv("SENTRY_ENVIRONMENT") or settings.environment
    release = os.getenv("SENTRY_RELEASE") or f"rag_processor@{__version__}"
    traces_sample_rate = _sample_rate("SENTRY_TRACES_SAMPLE_RATE")
    profiles_sample_rate = _sample_rate("SENTRY_PROFILES_SAMPLE_RATE")

    try:
        sentry_sdk.init(
            dsn=dsn,
            environment=environment,
            release=release,
            traces_sample_rate=traces_sample_rate,
            profiles_sample_rate=profiles_sample_rate,
            # Named explicitly, so that a library that merely happens to be
            # installed does not switch on an integration nobody chose.
            auto_enabling_integrations=False,
            integrations=[
                LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
                StarletteIntegration(transaction_style="endpoint"),
                FastApiIntegration(transaction_style="endpoint"),
                RqIntegration(),
            ],
            send_default_pii=False,
            max_request_body_size="never",
            include_local_variables=False,
            before_send=scrub_event,
            before_send_transaction=scrub_event,
            before_breadcrumb=drop_server_breadcrumbs,
        )
    except BadDsn as exc:
        # Error reporting is optional, so a typing mistake in it must not stop
        # the gateway. The value holds a key and is not logged.
        logger.error(  # noqa: TRY400 - the traceback would add nothing
            "SENTRY_DSN is not a valid DSN, so no errors are reported",
            reason=exc.__class__.__name__,
        )
        return False

    # The handler for unhandled exceptions logs one line about an exception that
    # the integrations report with its traceback.
    ignore_logger(handle_unexpected_error.__module__)
    logger.info(
        "Sentry enabled",
        environment=environment,
        release=release,
        traces_sample_rate=traces_sample_rate,
        profiles_sample_rate=profiles_sample_rate,
    )
    return True


def _sample_rate(variable: str) -> float:
    """Read a sample rate from the environment.

    Args:
        variable (str): Name of the environment variable.

    Returns:
        float: The rate, or the default if the variable is unset or is not a
        number between 0 and 1.
    """
    raw = os.getenv(variable)
    if not raw:
        return _DEFAULT_SAMPLE_RATE
    try:
        rate = float(raw)
    except ValueError:
        rate = -1.0
    if 0.0 <= rate <= 1.0:
        return rate
    logger.warning(
        "Ignoring invalid sample rate; expected a number from 0.0 to 1.0",
        variable=variable,
        value=raw,
        using=_DEFAULT_SAMPLE_RATE,
    )
    return _DEFAULT_SAMPLE_RATE


def scrub_event(event: Event, hint: Hint) -> Event:
    """Reduce the request data of an event and make it findable and readable.

    # #CRITICAL: Security: requests carry the Access JWT in a header or cookie
    # and, for WebSockets, in the query string. Sentry's own filter does not know
    # the Cloudflare header.
    # #VERIFY: copy known-safe fields instead of deleting known-bad ones, so a new
    # credential header cannot leak.

    Args:
        event (Event): The error or transaction event about to be sent.
        hint (Hint): Context from the SDK: the exception or the log record.

    Returns:
        Event: The event without bodies, query strings, cookies and credentials.
    """
    request = event.get("request")
    if request is not None:
        safe = {key: request[key] for key in ("method", "url") if key in request}
        headers = request.get("headers")
        if isinstance(headers, dict):
            safe["headers"] = {
                name: value
                for name, value in headers.items()
                if name.lower() in _REPORTED_HEADERS
            }
        event["request"] = safe

    # The note names the request that raised. Unhandled errors are captured
    # outside the correlation middleware, where any ID still set is someone else's.
    correlation_id = _noted_correlation_id(hint) or get_correlation_id()
    if correlation_id:
        event.setdefault("tags", {})["correlation_id"] = correlation_id

    # A log message is rendered with timestamps and IDs in it, so grouping by
    # text would open a new issue for every occurrence. Group by call site.
    record = hint.get("log_record")
    if record is not None and "exception" not in event:
        event["fingerprint"] = [record.name, record.funcName, str(record.lineno)]

    # Sentry titles an issue with the message; color codes make it unreadable.
    entry = event.get("logentry")
    if entry is not None:
        event["logentry"] = {
            key: _ANSI_CODE.sub("", value) if isinstance(value, str) else value
            for key, value in entry.items()
        }
    return event


def _noted_correlation_id(hint: Hint) -> str | None:
    """Read the correlation ID that the error handler wrote on an exception.

    Unhandled exceptions are captured outside the correlation middleware, where
    the ID of the request is no longer set.

    Args:
        hint (Hint): Context from the SDK.

    Returns:
        str | None: The ID, or None if the event carries no such note.
    """
    exc_info = hint.get("exc_info")
    if exc_info is None:
        return None
    for note in getattr(exc_info[1], "__notes__", []):
        if note.startswith(CORRELATION_NOTE):
            return note.removeprefix(CORRELATION_NOTE)
    return None


def drop_server_breadcrumbs(
    crumb: Breadcrumb, _hint: BreadcrumbHint
) -> Breadcrumb | None:
    """Keep the web server's own log lines out of the breadcrumbs.

    Uvicorn logs the full request path, and the query string of a WebSocket
    upgrade holds the access token.

    Args:
        crumb (Breadcrumb): The breadcrumb about to be recorded.
        _hint (BreadcrumbHint): Context from the SDK (unused).

    Returns:
        Breadcrumb | None: The breadcrumb without color codes, or None to drop it.
    """
    if str(crumb.get("category", "")).startswith("uvicorn"):
        return None
    message = crumb.get("message")
    if isinstance(message, str):
        crumb["message"] = _ANSI_CODE.sub("", message)
    return crumb
