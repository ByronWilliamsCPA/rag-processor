"""Optional error tracking with Sentry.

Set ``SENTRY_DSN`` and install the ``monitoring`` extra to report unhandled
exceptions and ERROR log entries. Without a DSN nothing is imported or sent.

Uploaded documents are confidential and requests carry access tokens, so events
never contain request bodies, query strings, local variables or any header
outside a short allowlist. Log lines are reduced to their event name and a few
IDs, e-mail addresses are masked, and a text that names a file is withheld.

Environment variables:
    SENTRY_DSN: Project DSN; enables reporting.
    SENTRY_ENVIRONMENT: Environment name. Defaults to RAG_PROCESSOR_ENVIRONMENT.
    SENTRY_RELEASE: Release name. Defaults to the package version.
    SENTRY_TRACES_SAMPLE_RATE: Share of requests to trace, 0.0 to 1.0.
    SENTRY_PROFILES_SAMPLE_RATE: Share of traced requests to profile, 0.0 to 1.0.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

from rag_processor import __version__
from rag_processor.core.config import settings
from rag_processor.middleware.correlation import get_correlation_id
from rag_processor.middleware.security import (
    CORRELATION_NOTE,
    handle_unexpected_error,
)
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Generator

    from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint

logger = get_logger(__name__)

_DEFAULT_SAMPLE_RATE = 0.1

# Terminal color codes, which the console log format puts into every message.
_ANSI_CODE = re.compile(r"\x1b\[[0-9;]*m")

# #CRITICAL: Security: these patterns run over text a caller controls, such as
# the URL of an anonymous request, on the thread that reports, which for the API
# is the event loop. A pattern that retries from every character takes minutes on
# a few kilobytes.
# #VERIFY: each repetition is bounded or can only start once per run; see
# test_redaction_does_not_slow_down_on_long_texts.

# An e-mail address, with or without a dot in the host part (dev@localhost), also
# percent-encoded as in a URL. The bounds are those of the mail standards.
_EMAIL = re.compile(
    r"(?:[\w.+%-]|(?<=\w)'(?=\w)){1,64}(?:@|%40)[\w-]{1,63}(?:\.[\w-]{1,63}){0,8}"
)

# An extension of a file a user can upload, at the end of a name. Only the
# extension is matched: a name may hold any character, brackets included.
_FILE_EXTENSION = re.compile(
    r"(?i)(?<=\S)\.(?:pdf|png|jpe?g|gif|webp|tiff?|bmp|heic|mp3|wav|m4[av]|mp4|og[ga]"
    r"|opus|flac|aac|webm|mov|avi|mkv|docx?|xlsx?|pptx?|od[tsp]|rtf|txt|md|markdown"
    r"|csv|zip|html?|json|xml)(?![\w-])"
)

# Names this service gives, which identify nobody: a file called after its job,
# the result files in such a folder, and the API schema.
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OUR_NAME = re.compile(
    rf"(?:(?<![^\s'\"/\\:=()\[\]<>,;{{}}]){_UUID}\.\w+"
    rf"|{_UUID}/(?:result\.json|docling_dom\.json|transcript\.(?:txt|srt|vtt))"
    r"|/openapi\.json)\Z"
)
# More than the longest of those names.
_OUR_NAME_LENGTH = 80

_EMAIL_MASK = "[email]"
_VALUE_MASK = "[redacted]"
_WITHHELD = "[withheld: it named a file]"

# Starts every rendered traceback, in either log format.
_TRACEBACK = "Traceback (most recent call last)"

# Set on an exception once a report from a log line carries it.
_REPORTED = "_rag_processor_reported"

# Where the key=value pairs of a structured console line begin.
_FIRST_PAIR = re.compile(r"(?<!\s)\s+[A-Za-z_]\w*=")

# Fields of a structured log line that hold only IDs and fixed words.
_SAFE_FIELDS = (
    *("job_id", "batch_id", "error_code", "pipeline", "status"),
    *("queue", "queues"),
)
_SAFE_PAIR = re.compile(rf"\b({'|'.join(_SAFE_FIELDS)})=([\w.,-]+)")

# Values that must not leave the process while the current work runs.
_PERSONAL: ContextVar[tuple[str, ...]] = ContextVar("sentry_personal", default=())

# Shorter values would blank out ordinary words.
_MIN_PERSONAL_LENGTH = 3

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


def init_sentry(component: str | None = None) -> bool:
    """Start error reporting if ``SENTRY_DSN`` is set.

    Call this before the application or the worker is created: the integrations
    hook into FastAPI and RQ when Sentry is initialized.

    # #ASSUME: External Resources: sentry-sdk is an optional extra, and a
    # configured DSN without it would silently report nothing.
    # #VERIFY: log a warning when the DSN is set but the SDK is missing.

    Args:
        component (str | None): Which process this is, sent as the ``component``
            tag of every event.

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
    if component:
        sentry_sdk.get_global_scope().set_tag("component", component)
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


@contextmanager
def redacting(*values: str | None) -> Generator[None]:
    """Keep these values out of everything reported inside the block.

    For personal data that no pattern can recognize, such as a file name without
    an extension.

    Args:
        *values (str | None): Values to mask, for example the uploader's file
            name. None and very short values are ignored.

    Yields:
        None: While the values are masked.
    """
    kept = [v for v in values if v and len(v) >= _MIN_PERSONAL_LENGTH]
    # Longest first, so that a file name is masked before its stem.
    token = _PERSONAL.set(
        tuple(sorted({*_PERSONAL.get(), *kept}, key=len, reverse=True))
    )
    try:
        yield
    finally:
        _PERSONAL.reset(token)


def _redact_text(text: str) -> str:
    """Remove personal data from a text that goes into a report.

    # #CRITICAL: Security: exception messages and log lines can quote the file
    # name or e-mail address of a user.
    # #VERIFY: a file name may hold spaces, so no part of a text that names a
    # file can be trusted; the whole text is withheld. Names this service gave
    # (a job ID) are kept.

    Args:
        text (str): The text.

    Returns:
        str: The text with registered values and e-mail addresses masked, or a
        fixed note if it names a user's file.
    """
    for value in _PERSONAL.get():
        text = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", _VALUE_MASK, text)
    text = _EMAIL.sub(_EMAIL_MASK, text)
    for found in _FILE_EXTENSION.finditer(text):
        end = found.end()
        if not _OUR_NAME.search(text[max(0, end - _OUR_NAME_LENGTH) : end]):
            return _WITHHELD
    return text


def _redacted(value: object) -> object:
    """Apply :func:`_redact_text` to every string in a nested structure.

    Args:
        value (object): A string, mapping, sequence or other value.

    Returns:
        object: A copy with the strings redacted.
    """
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, dict):
        return {
            key: _redacted(item)
            for key, item in cast("dict[object, object]", value).items()
        }
    if isinstance(value, list | tuple):
        return [_redacted(item) for item in cast("list[object]", value)]
    return value


def _log_summary(message: str) -> str:
    """Reduce a log line to its event name and the IDs it carries.

    The fields of a structured line hold whatever the caller logged, e-mail
    addresses and file names included, and the line of a logged exception repeats
    the exception text. Only the event name and a few known fields are kept.

    Args:
        message (str): The rendered log line, JSON or console format.

    Returns:
        str: The reduced, redacted line.
    """
    text = _ANSI_CODE.sub("", message)
    fields: dict[str, object] = {}
    record: object = None
    if text.startswith("{"):
        try:
            record = json.loads(text)
        except ValueError:
            record = None
    if isinstance(record, dict) and "event" in record:
        line = cast("dict[str, object]", record)
        name = str(line["event"])
        fields = {key: line[key] for key in _SAFE_FIELDS if key in line}
    else:
        first_line = text.split("\n", 1)[0]
        name = _FIRST_PAIR.split(first_line, maxsplit=1)[0].rstrip()
        fields = dict(_SAFE_PAIR.findall(first_line))
    summary = " ".join([name, *(f"{key}={value}" for key, value in fields.items())])
    return _redact_text(summary)


def _attach_logged_exception(event: Event, record: logging.LogRecord) -> None:
    """Give the report of a logged exception its traceback.

    structlog renders the traceback into the message and passes no exception on,
    so the SDK sees none, and only the first line of the message is kept. The log
    call runs inside the ``except`` block, where the exception is still current.

    Args:
        event (Event): The event made from the log record, changed in place.
        record (logging.LogRecord): The record.
    """
    current = sys.exc_info()
    if current[1] is None or _TRACEBACK not in record.getMessage():
        return
    import sentry_sdk
    from sentry_sdk.utils import event_from_exception

    options = sentry_sdk.get_client().options
    reported, _ = event_from_exception(current, client_options=options)
    exception = reported.get("exception")
    if exception is not None:
        event["exception"] = exception


def _scrub_texts(event: Event, record: logging.LogRecord | None) -> None:
    """Remove personal data from the free text of an event.

    Args:
        event (Event): The event, changed in place.
        record (logging.LogRecord | None): The log record it was made from.
    """
    data = cast("dict[str, Any]", event)
    exceptions = data.get("exception")
    if isinstance(exceptions, dict):
        for value in cast("list[dict[str, Any]]", exceptions.get("values") or []):
            if isinstance(value.get("value"), str):
                value["value"] = _redact_text(value["value"])
    if "logentry" in data:
        entry = cast("dict[str, Any]", data["logentry"])
        line = record.getMessage() if record else str(entry.get("message", ""))
        # Parameters and the formatted line would repeat what is left out.
        data["logentry"] = {"message": _log_summary(line)}
    for key in ("message", "extra", "tags", "spans"):
        if key in data:
            data[key] = _redacted(data[key])
    data.pop("user", None)


def _is_reported(hint: Hint) -> bool:
    """Tell whether a log line has already reported this failure, and note it.

    Code that catches an exception, logs it and raises it again, or answers with
    an ``HTTPException``, would otherwise report one failure two or three times:
    once per log line and once more by the web or queue integration.

    Args:
        hint (Hint): Context from the SDK.

    Returns:
        bool: True if the event repeats an earlier report.
    """
    raised = hint.get("exc_info")
    if raised:
        error = raised[1]
        cause = None if error is None else error.__cause__
        return getattr(error, _REPORTED, False) or getattr(cause, _REPORTED, False)
    record = hint.get("log_record")
    if record is None or _TRACEBACK not in record.getMessage():
        return False
    current = sys.exc_info()[1]
    if current is None:
        return False
    if getattr(current, _REPORTED, False):
        return True
    setattr(current, _REPORTED, True)
    return False


def scrub_event(event: Event, hint: Hint) -> Event | None:
    """Reduce the data of an event and make it findable and readable.

    # #CRITICAL: Security: requests carry the Access JWT in a header or cookie
    # and, for WebSockets, in the query string. Sentry's own filter does not know
    # the Cloudflare header.
    # #VERIFY: copy known-safe fields instead of deleting known-bad ones, so a new
    # credential header cannot leak.

    Args:
        event (Event): The error or transaction event about to be sent.
        hint (Hint): Context from the SDK: the exception or the log record.

    Returns:
        Event | None: The event without bodies, query strings, cookies,
        credentials, e-mail addresses and file names, or None to drop one that
        repeats an earlier report.
    """
    if _is_reported(hint):
        return None
    request = event.get("request")
    if request is not None:
        safe = {
            key: _redacted(request[key]) for key in ("method", "url") if key in request
        }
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

    if record is not None and not event.get("exception"):
        _attach_logged_exception(event, record)
    # Sentry titles an issue with the message, which has to be readable and free
    # of personal data.
    _scrub_texts(event, record)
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
    """Keep the web server's lines and all personal data out of the breadcrumbs.

    Uvicorn logs the full request path, and the query string of a WebSocket
    upgrade holds the access token.

    Args:
        crumb (Breadcrumb): The breadcrumb about to be recorded.
        _hint (BreadcrumbHint): Context from the SDK (unused).

    Returns:
        Breadcrumb | None: The breadcrumb with its texts reduced, or None to drop
        it.
    """
    if str(crumb.get("category", "")).startswith("uvicorn"):
        return None
    message = crumb.get("message")
    if isinstance(message, str):
        crumb["message"] = _log_summary(message)
    if "data" in crumb:
        # The data of a log line is whatever the caller attached to it.
        crumb["data"] = {} if crumb.get("type") == "log" else _redacted(crumb["data"])
    return crumb
