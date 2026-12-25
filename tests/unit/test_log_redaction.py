"""Tokens are removed from the web server's log records.

What a real server writes is checked in
tests/integration/test_websocket_server_logs.py.
"""

from __future__ import annotations

import logging

import pytest

from rag_processor.main import create_app


@pytest.mark.unit
class TestServerLogRedaction:
    def test_the_application_redacts_both_server_loggers(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        create_app()
        with caplog.at_level(logging.INFO):
            logging.getLogger("uvicorn.access").info(
                '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/x?token=a", "1.1", 200
            )
            logging.getLogger("uvicorn.error").info("GET /ws?a=1&token=b.c HTTP/1.1")

        access, upgrade = caplog.records
        assert access.getMessage() == (
            '1.2.3.4:5 - "GET /x?token=[redacted] HTTP/1.1" 200'
        )
        # Uvicorn's access formatter unpacks exactly these five.
        assert isinstance(access.args, tuple)
        assert len(access.args) == 5
        assert upgrade.getMessage() == "GET /ws?a=1&token=[redacted] HTTP/1.1"

    def test_other_parameters_and_arguments_are_left_alone(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        create_app()
        with caplog.at_level(logging.INFO):
            logger = logging.getLogger("uvicorn.error")
            logger.info("%s took %d ms", "/x?last_event_id=7&mytoken=1", 12)
            logger.info("%(path)s", {"path": "/y"})

        assert [record.getMessage() for record in caplog.records] == [
            "/x?last_event_id=7&mytoken=1 took 12 ms",
            "/y",
        ]
