"""Error reporting: off without a DSN, and no secrets in what it sends."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
import sentry_sdk
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport

from rag_processor.core.config import settings
from rag_processor.core.sentry import drop_server_breadcrumbs, init_sentry
from rag_processor.main import create_app
from rag_processor.middleware import correlation
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sentry_sdk.envelope import Envelope

DSN = "http://public@127.0.0.1:9/1"


class CapturingTransport(Transport):
    """Keeps what the SDK would have sent."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            if item.headers.get("type") in {"event", "transaction"}:
                payload = item.payload.json
                assert payload is not None
                self.sent.append(payload)


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Iterator[CapturingTransport]:
    """The real SDK, configured by the environment, sending to a list."""
    capture = CapturingTransport()
    real_init = sentry_sdk.init

    def init(**options: Any) -> None:
        real_init(**options, transport=capture)

    monkeypatch.setattr(sentry_sdk, "init", init)
    monkeypatch.setenv("SENTRY_DSN", DSN)
    for name in ("ENVIRONMENT", "RELEASE", "TRACES_SAMPLE_RATE"):
        monkeypatch.delenv(f"SENTRY_{name}", raising=False)
    monkeypatch.delenv("SENTRY_PROFILES_SAMPLE_RATE", raising=False)
    yield capture
    sentry_sdk.get_global_scope().set_client(None)


@pytest.mark.unit
class TestWithoutDsn:
    def test_nothing_is_started(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SENTRY_DSN", raising=False)
        assert init_sentry() is False
        assert not sentry_sdk.get_client().is_active()

    def test_the_sdk_is_not_even_imported(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, rag_processor.main; sys.exit('sentry_sdk' in sys.modules)",
            ],
            env={"PATH": "/usr/bin"},
            # An empty folder: the settings also read .env from the working folder.
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    def test_a_dsn_without_the_sdk_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("SENTRY_DSN", DSN)
        monkeypatch.setitem(sys.modules, "sentry_sdk", None)
        assert init_sentry() is False
        assert "sentry-sdk is not installed" in caplog.text


@pytest.mark.unit
class TestConfiguration:
    def test_the_app_starts_reporting(self, transport: CapturingTransport) -> None:
        create_app()
        client = sentry_sdk.get_client()
        assert client.is_active()
        assert client.options["environment"] == settings.environment
        assert client.options["traces_sample_rate"] == 0.1
        assert client.options["profiles_sample_rate"] == 0.1
        assert client.options["max_request_body_size"] == "never"
        assert client.options["include_local_variables"] is False
        assert client.options["send_default_pii"] is False
        assert "sqlalchemy" not in client.integrations

    @pytest.mark.parametrize(
        "dsn", ["not-a-url", "https://<key>@<org>.ingest.sentry.io/<project-id>"]
    )
    def test_an_unreadable_dsn_does_not_stop_the_app(
        self, monkeypatch: pytest.MonkeyPatch, dsn: str
    ) -> None:
        # Without the capturing transport: the SDK reads the DSN to build its own.
        monkeypatch.setenv("SENTRY_DSN", dsn)

        assert init_sentry() is False

        assert TestClient(create_app()).get("/health/live").status_code == 200

    def test_documented_variables_are_read(
        self, monkeypatch: pytest.MonkeyPatch, transport: CapturingTransport
    ) -> None:
        monkeypatch.setenv("SENTRY_ENVIRONMENT", "staging-eu")
        monkeypatch.setenv("SENTRY_RELEASE", "gateway@9")
        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.25")
        monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", "0")
        assert init_sentry() is True
        options = sentry_sdk.get_client().options
        assert options["environment"] == "staging-eu"
        assert options["release"] == "gateway@9"
        assert options["traces_sample_rate"] == 0.25
        assert options["profiles_sample_rate"] == 0.0

    @pytest.mark.parametrize("value", ["often", "1.5", "-0.1", "nan"])
    def test_an_unusable_rate_falls_back_to_the_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        transport: CapturingTransport,
        value: str,
    ) -> None:
        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", value)
        assert init_sentry() is True
        assert sentry_sdk.get_client().options["traces_sample_rate"] == 0.1


@pytest.mark.unit
class TestWhatIsSent:
    def test_no_credentials_or_bodies(
        self, monkeypatch: pytest.MonkeyPatch, transport: CapturingTransport
    ) -> None:
        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "1.0")
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        app = create_app()

        @app.post("/boom")
        async def boom(body: dict[str, str]) -> None:
            document = body["text"]
            msg = f"broken after reading {len(document)} characters"
            raise RuntimeError(msg)

        # Built at run time: a literal would appear in the source context that
        # Sentry sends with each stack frame.
        names = ("query", "body", "bearer", "assertion", "email", "cookie")
        secrets = {name: f"{name}-{uuid4().hex}" for name in names}

        # An ID left over in this context must not be taken for the request's.
        leftover = correlation._correlation_id_ctx.set("left-over-from-elsewhere")
        try:
            response = TestClient(app, raise_server_exceptions=False).post(
                f"/boom?token={secrets['query']}",
                json={"text": secrets["body"]},
                headers={
                    "Authorization": f"Bearer {secrets['bearer']}",
                    "Cf-Access-Jwt-Assertion": secrets["assertion"],
                    "Cf-Access-Authenticated-User-Email": secrets["email"],
                    "Cookie": f"CF_Authorization={secrets['cookie']}",
                    "X-Forwarded-For": "203.0.113.77",
                    "X-Correlation-ID": "trace-me",
                },
            )
            sentry_sdk.flush()
        finally:
            correlation._correlation_id_ctx.reset(leftover)

        assert response.status_code == 500
        kinds = {event.get("type", "event") for event in transport.sent}
        assert kinds == {"event", "transaction"}
        errors = [event for event in transport.sent if "exception" in event]
        assert [error["tags"]["correlation_id"] for error in errors] == ["trace-me"]
        # The handler's log line would be a second issue for the same failure.
        assert not any(
            event.get("logger") == "rag_processor.middleware.security"
            for event in transport.sent
        )
        sent = json.dumps(transport.sent)
        assert "broken after reading" in sent
        for secret in secrets.values():
            assert secret not in sent
        assert '"x-forwarded-for"' not in sent.lower()

    def test_log_events_are_grouped_by_call_site(
        self, transport: CapturingTransport
    ) -> None:
        """The message holds a timestamp, so it cannot identify the issue."""
        assert init_sentry() is True
        log = get_logger("rag_processor.tests.sentry")
        for attempt in (1, 2):
            log.error("Could not do it", attempt=attempt)
        sentry_sdk.flush()

        first, second = (event["fingerprint"] for event in transport.sent)
        assert first == second
        assert first[0] == "rag_processor.tests.sentry"

    def test_color_codes_of_the_console_format_are_removed(
        self, transport: CapturingTransport
    ) -> None:
        """A message is an issue's title, so it has to be readable."""
        assert init_sentry() is True
        log = logging.getLogger("rag_processor.tests.colors")
        log.warning("\x1b[33mstep one\x1b[0m")
        log.error("\x1b[2m12:00\x1b[0m [\x1b[31m\x1b[1merror\x1b[0m] boom")
        sentry_sdk.flush()

        (event,) = transport.sent
        assert event["logentry"]["message"] == "12:00 [error] boom"
        crumbs = [crumb["message"] for crumb in event["breadcrumbs"]["values"]]
        assert "step one" in crumbs
        assert "\\u001b" not in json.dumps(event)

    def test_server_log_lines_are_not_kept_as_breadcrumbs(self) -> None:
        """Uvicorn logs the path of a WebSocket upgrade with the token in it."""
        access = {"category": "uvicorn.access", "message": "GET /ws?token=x"}
        assert drop_server_breadcrumbs(access, {}) is None
        other = {"category": "rag_processor.main", "message": "hello"}
        assert drop_server_breadcrumbs(other, {}) is other
