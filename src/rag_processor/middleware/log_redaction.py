"""Keep access tokens out of the web server's log lines.

A browser cannot set headers on a WebSocket, so the UI passes the Cloudflare
Access token in the query string. Uvicorn writes the path of every request and
upgrade, query string included, to its log. Without this filter anyone who can
read the logs can act as the user until the token expires.
"""

from __future__ import annotations

import logging
import re

# Uvicorn logs HTTP requests on the first and WebSocket upgrades on the second.
_SERVER_LOGGERS = ("uvicorn.access", "uvicorn.error")

_TOKEN_PARAMETER = re.compile(r"""([?&]token=)[^&\s"']+""")


def _redact(value: object) -> object:
    """Blank the value of a ``token`` query parameter in a string.

    Args:
        value (object): A log message or one of its arguments.

    Returns:
        object: The redacted string, or the value unchanged if it is not one.
    """
    if not isinstance(value, str):
        return value
    return _TOKEN_PARAMETER.sub(r"\1[redacted]", value)


class RedactTokenFilter(logging.Filter):
    """Redact tokens from the records of one logger, keeping every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record in place.

        The number and order of the arguments stay the same, because uvicorn's
        access log formatter unpacks them.

        Args:
            record (logging.LogRecord): The record about to be handled.

        Returns:
            bool: Always True.
        """
        record.msg = _redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact(arg) for arg in record.args)
        return True


_FILTER = RedactTokenFilter()


def redact_tokens_in_server_logs() -> None:
    """Add the redaction filter to uvicorn's loggers.

    Safe to call repeatedly: a logger holds the same filter only once.

    # #ASSUME: External Resources: the app is served by uvicorn. A proxy in front
    # keeps logs of its own, which this cannot reach.
    # #VERIFY: tests/integration/test_websocket_server_logs.py runs a real server;
    # any proxy that logs query strings needs the same treatment.
    """
    for name in _SERVER_LOGGERS:
        logging.getLogger(name).addFilter(_FILTER)
