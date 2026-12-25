"""Error reporting: off without a DSN, and no secrets in what it sends."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import fakeredis
import pytest
import sentry_sdk
from fastapi import HTTPException
from fastapi.testclient import TestClient
from rq import Queue, SimpleWorker
from sentry_sdk.transport import Transport

from rag_processor.core.config import settings
from rag_processor.core.sentry import (
    _log_summary,
    _redact_text,
    drop_server_breadcrumbs,
    init_sentry,
    redacting,
)
from rag_processor.main import create_app
from rag_processor.middleware import correlation
from rag_processor.models.batch import Batch
from rag_processor.models.job import Job
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue import roster, worker
from rag_processor.queue.redis_store import RedisStore
from rag_processor.utils.logging import get_logger, setup_logging

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sentry_sdk.envelope import Envelope

DSN = "http://public@127.0.0.1:9/1"


# The result folder of a job.
_RESULTS = "/data/results/6f1d3c1a-1111-4222-8333-944445555666"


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

    def test_log_lines_keep_the_event_and_the_ids_only(
        self, transport: CapturingTransport
    ) -> None:
        assert init_sentry() is True
        log = logging.getLogger("rag_processor.tests.fields")
        log.warning("2026 [info] File uploaded job_id=ab-1 filename=Jane Doe.pdf")
        log.warning(
            json.dumps(
                {"event": "Batch created", "batch_id": "b-2", "user_email": "j@d.eu"}
            )
        )
        log.error("2026 [error] It failed error_code=timeout user_email=j@d.eu")
        sentry_sdk.flush()

        (event,) = transport.sent
        assert event["logentry"] == {
            "message": "2026 [error] It failed error_code=timeout"
        }
        crumbs = [crumb["message"] for crumb in event["breadcrumbs"]["values"]]
        assert "2026 [info] File uploaded job_id=ab-1" in crumbs
        assert "Batch created batch_id=b-2" in crumbs
        sent = json.dumps(transport.sent)
        assert "Jane" not in sent
        assert "j@d.eu" not in sent

    def test_a_lost_worker_is_one_report_that_names_its_queues(
        self, monkeypatch: pytest.MonkeyPatch, transport: CapturingTransport
    ) -> None:
        assert init_sentry("api") is True
        text = fakeredis.FakeRedis(decode_responses=True)
        text.zadd(roster.ROSTER_KEY, {"high,default,low@4f1c2a9b:1": 0})
        monkeypatch.setattr(roster, "get_redis_client", lambda **_: text)
        times = iter([0.0, 1000.0])
        report = roster.LostWorkerReporter(clock=lambda: next(times))

        report()
        report()
        sentry_sdk.flush()

        (event,) = transport.sent
        message = event["logentry"]["message"]
        assert "A worker stopped and did not come back" in message
        assert message.endswith("queues=high,default,low")

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("no such user jane.doe+x@example.co.uk", "no such user [email]"),
            ("owner is dev@localhost", "owner is [email]"),
            ("cannot read Jane Doe review.pdf", "[withheld: it named a file]"),
            ("cannot read '/data/uploads/x/Jane.PDF'", "[withheld: it named a file]"),
            # A file this service named after its job identifies nobody.
            (
                "cannot open /data/uploads/6f1d3c1a-1111-4222-8333-944445555666.pdf",
                "cannot open /data/uploads/6f1d3c1a-1111-4222-8333-944445555666.pdf",
            ),
            ("version 1.2 of module a.b is old", "version 1.2 of module a.b is old"),
            # Browsers and users put brackets and commas right before the
            # extension, and every type the service knows counts.
            ("cannot read Jane Doe review (1).pdf", "[withheld: it named a file]"),
            ("cannot read Jane Doe [final].docx", "[withheld: it named a file]"),
            ("cannot read Jane Doe's CV'.pdf", "[withheld: it named a file]"),
            ("cannot read Jane Doe,.png", "[withheld: it named a file]"),
            ("cannot read Jane Doe.json", "[withheld: it named a file]"),
            ("cannot read Jane Doe.html", "[withheld: it named a file]"),
            ("cannot read Jane Doe.markdown", "[withheld: it named a file]"),
            # A user's file may have the name of a result file.
            ("cannot read result.json", "[withheld: it named a file]"),
            ("no such user o'brien@example.com", "no such user [email]"),
            ("GET /users/jane%40example.com/x", "GET /users/[email]/x"),
            (
                f"disk full: {_RESULTS}/result.json",
                f"disk full: {_RESULTS}/result.json",
            ),
            (
                f"disk full: {_RESULTS}/transcript.txt",
                f"disk full: {_RESULTS}/transcript.txt",
            ),
            ("GET http://app/openapi.json", "GET http://app/openapi.json"),
        ],
    )
    def test_exception_texts_are_redacted(
        self, transport: CapturingTransport, message: str, expected: str
    ) -> None:
        assert init_sentry() is True
        try:
            raise ValueError(message)
        except ValueError as exc:
            sentry_sdk.capture_exception(exc)
        sentry_sdk.flush()

        (event,) = transport.sent
        assert event["exception"]["values"][0]["value"] == expected

    @pytest.mark.parametrize(
        "text",
        ["a." * 10_000, "a" * 20_000, "@" + "a" * 20_000, "x" + " " * 60_000],
        ids=["dots", "letters", "after an at sign", "spaces"],
    )
    def test_redaction_does_not_slow_down_on_long_texts(self, text: str) -> None:
        """A caller controls the URL, and reports are made on the event loop."""
        started = time.perf_counter()

        _redact_text(text)
        _log_summary(text)

        assert time.perf_counter() - started < 2

    def test_a_failure_logged_and_raised_again_is_reported_once(
        self, monkeypatch: pytest.MonkeyPatch, transport: CapturingTransport
    ) -> None:
        """As for an upload that cannot be queued: two log lines and a 503."""
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        setup_logging(level="INFO", json_logs=False, include_timestamp=True)
        assert init_sentry() is True
        app = create_app()
        log = get_logger("rag_processor.tests.chain")

        def enqueue() -> None:
            try:
                msg = "queue gone"
                raise ConnectionError(msg)
            except ConnectionError:
                log.exception("Failed to enqueue batch; rolling back")
                raise

        @app.get("/logged-twice")
        async def logged_twice() -> None:
            try:
                enqueue()
            except ConnectionError as exc:
                log.exception("Failed to persist/enqueue batch")
                raise HTTPException(503) from exc

        response = TestClient(app).get("/logged-twice")
        sentry_sdk.flush()

        assert response.status_code == 503
        (error,) = _errors(transport)
        assert error["exception"]["values"][-1]["type"] == "ConnectionError"
        assert "rolling back" in error["logentry"]["message"]

    def test_a_refusal_whose_cause_nothing_logged_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, transport: CapturingTransport
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        assert init_sentry() is True
        app = create_app()

        @app.get("/unlogged")
        async def unlogged() -> None:
            try:
                msg = "queue gone"
                raise ConnectionError(msg)
            except ConnectionError as exc:
                raise HTTPException(503) from exc

        TestClient(app).get("/unlogged")
        sentry_sdk.flush()

        (error,) = _errors(transport)
        assert error["exception"]["values"][-1]["type"] == "HTTPException"

    def test_registered_values_are_masked(self, transport: CapturingTransport) -> None:
        assert init_sentry() is True
        with redacting("meeting notes", "meeting notes.v2", None, "ab"):
            try:
                msg = "bad header in meeting notes.v2 of meeting notes, table ab"
                raise ValueError(msg)
            except ValueError as exc:
                sentry_sdk.capture_exception(exc)
        sentry_sdk.flush()

        (event,) = transport.sent
        assert event["exception"]["values"][0]["value"] == (
            "bad header in [redacted] of [redacted], table ab"
        )

    def test_server_log_lines_are_not_kept_as_breadcrumbs(self) -> None:
        """Uvicorn logs the path of a WebSocket upgrade with the token in it."""
        access = {"category": "uvicorn.access", "message": "GET /ws?token=x"}
        assert drop_server_breadcrumbs(access, {}) is None
        other = {"category": "rag_processor.main", "message": "hello"}
        assert drop_server_breadcrumbs(other, {}) is other


# The name has spaces and the address no dot, as for the local bypass user.
FILE_NAME = "Jane Doe salary review.pdf"
EMAIL = "jane.doe@localhost"


class _InProcessWorker(SimpleWorker, worker.PipelineWorker):
    """The worker without a child process, so the test sees what it sends."""


def _errors(transport: CapturingTransport) -> list[dict[str, Any]]:
    return [
        event
        for event in transport.sent
        if event.get("type") != "transaction"
        # The app warns at startup that auth is off, as it is in this test.
        and event.get("logger") != "rag_processor.auth.cloudflare"
    ]


def _no_personal_data(transport: CapturingTransport) -> None:
    sent = json.dumps(transport.sent)
    for value in ("Jane", "salary", "jane.doe"):
        assert value not in sent


@pytest.mark.unit
class TestPlantedErrors:
    """One report for one failure, without the uploader's data."""

    @pytest.fixture(autouse=True)
    def logs(self) -> None:
        """Log as the running services do."""
        setup_logging(level="INFO", json_logs=False, include_timestamp=True)

    def test_in_the_api(
        self, monkeypatch: pytest.MonkeyPatch, transport: CapturingTransport
    ) -> None:
        monkeypatch.setattr(settings, "cloudflare_enabled", False)
        app = create_app()

        @app.get("/planted")
        async def planted() -> None:
            # A warning, so that it is recorded whatever level pytest set.
            get_logger("rag_processor.api.ingest").warning(
                "File uploaded", filename=FILE_NAME, user_email=EMAIL
            )
            msg = f"planted: {FILE_NAME} of {EMAIL}"
            raise RuntimeError(msg)

        response = TestClient(app, raise_server_exceptions=False).get("/planted")
        sentry_sdk.flush()

        assert response.status_code == 500
        (error,) = _errors(transport)
        assert error["exception"]["values"][-1]["type"] == "RuntimeError"
        assert any(
            "File uploaded" in crumb.get("message", "")
            for crumb in error["breadcrumbs"]["values"]
        )
        _no_personal_data(transport)

    @pytest.mark.parametrize("where", ["in the pipeline", "before the job is claimed"])
    def test_in_the_worker(
        self,
        monkeypatch: pytest.MonkeyPatch,
        transport: CapturingTransport,
        tmp_path: Path,
        where: str,
    ) -> None:
        connection = fakeredis.FakeRedis()
        store = RedisStore(redis_client=fakeredis.FakeRedis(decode_responses=True))
        batch = Batch(created_by_email=EMAIL, total_files=1)
        job = Job(
            batch_id=batch.batch_id,
            filename=FILE_NAME,
            file_path=str(tmp_path / "upload.pdf"),
            file_type="application/pdf",
            file_size_bytes=10,
        )
        store.save_batch(batch)
        store.save_job(job)

        def fail(*_args: object) -> None:
            # No extension, so only the values registered for the job catch it.
            msg = f"planted: cannot parse {FILE_NAME[:-4]} from {EMAIL}"
            raise ValueError(msg)

        monkeypatch.setattr(jobs_module, "get_redis_store", lambda: store)
        monkeypatch.setattr(worker, "get_redis_store", lambda: store)
        if where == "in the pipeline":
            monkeypatch.setattr(jobs_module, "run_pipeline", fail)
        else:
            monkeypatch.setattr(store, "mark_active", fail)

        assert init_sentry("worker") is True
        monkeypatch.setattr(worker.PipelineWorker, "reports_errors", True)
        queue = Queue("default", connection=connection)
        queue.enqueue(jobs_module.process_job_task, str(job.job_id))
        _InProcessWorker(
            [queue],
            connection=connection,
            exception_handlers=[worker.on_job_failure],
        ).work(burst=True)
        sentry_sdk.flush()

        (error,) = _errors(transport)
        assert error["tags"]["component"] == "worker"
        raised = error["exception"]["values"][-1]
        assert raised["value"] == "planted: cannot parse [redacted] from [redacted]"
        # With its traceback, and without local variables.
        frames = raised["stacktrace"]["frames"]
        assert any(frame["function"] == "fail" for frame in frames)
        assert not any("vars" in frame for frame in frames)
        _no_personal_data(transport)
        finished = store.get_job(job.job_id)
        assert finished is not None
        assert finished.status.value == "failed"
