"""Tests for the hand-off to Prepare-Doc and Prepare-Audio.

The responses follow what the two services really return, read from their code.
Their written contracts describe a different, unbuilt API.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from rq.timeouts import JobTimeoutException

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import (
    PipelineConfig,
    PipelineConfiguration,
    RetryConfig,
)
from rag_processor.models.job import Job, Pipeline
from rag_processor.models.job_errors import JobErrorCode, describe_job_error
from rag_processor.pipelines import PipelineError, run_pipeline
from rag_processor.pipelines.client import ServiceClient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    Handler = Callable[[httpx.Request], httpx.Response]

DOC_RESULT = {"document_id": "d-1", "num_pages": 2, "note": "café"}
DOC_OK = httpx.Response(200, json={"status": "completed", "result": DOC_RESULT})


class Clock:
    """Time that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> Iterator[Clock]:
    """Replace real waiting in the client."""
    fake = Clock()
    with patch("rag_processor.pipelines.client.time", fake):
        yield fake


@pytest.fixture(autouse=True)
def _services(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Configure both services and a result directory."""
    monkeypatch.setattr(settings, "result_dir", str(tmp_path / "results"))
    monkeypatch.setenv("DOC_KEY", "secret-doc")
    retries = RetryConfig(max_attempts=3, initial_delay=1, max_delay=30)
    doc = PipelineConfig(
        name="Prepare-Doc",
        url="http://doc/base",
        api_key_env="DOC_KEY",
        timeout=100,
        retries=retries,
    )
    audio = PipelineConfig(
        name="Prepare-Audio",
        url="http://audio",
        timeout=100,
        retries=retries,
        options={"language": "es"},
    )
    config = PipelineConfiguration(
        pipelines={
            Pipeline.OCR: doc,
            Pipeline.DOC_PROCESSING: doc,
            Pipeline.TRANSCRIPTION: audio,
        }
    )
    with patch(
        "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
    ):
        yield


def _job(tmp_path: Path, **overrides: Any) -> Job:
    source = tmp_path / "stored-upload"
    source.write_bytes(b"file content")
    fields: dict[str, Any] = {
        "batch_id": uuid4(),
        "filename": "Scan",
        "file_path": str(source),
        "file_type": "application/pdf",
        "file_size_bytes": 12,
        "routed_to": Pipeline.OCR,
    }
    return Job(**(fields | overrides))


def _audio_job(tmp_path: Path) -> Job:
    return _job(
        tmp_path,
        filename="call.mp3",
        file_type="audio/mpeg",
        routed_to=Pipeline.TRANSCRIPTION,
    )


def _run(job: Job, handler: Handler) -> str:
    return run_pipeline(job, transport=httpx.MockTransport(handler)).result_path


def _failure(job: Job, handler: Handler) -> PipelineError:
    with pytest.raises(PipelineError) as caught:
        _run(job, handler)
    return caught.value


class TestPrepareDoc:
    """PDFs and images: one request, answered when the work is done."""

    def test_sends_the_file_and_stores_the_result(self, tmp_path: Path) -> None:
        job = _job(tmp_path)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            request.read()
            requests.append(request)
            return DOC_OK

        path = _run(job, handler)

        (request,) = requests
        assert request.method == "POST"
        assert str(request.url) == "http://doc/base/process"
        assert request.headers["X-API-Key"] == "secret-doc"
        assert request.headers["X-Correlation-ID"] == str(job.trace_id)
        # The service needs an extension, which this upload did not have.
        assert b'name="file"; filename="Scan.pdf"' in request.content
        assert b"file content" in request.content

        assert path == f"{job.trace_id}/01-preprocessed"
        folder = tmp_path / "results" / path
        assert [f.name for f in folder.iterdir()] == ["result.json"]
        assert json.loads((folder / "result.json").read_bytes()) == DOC_RESULT
        assert [f.name for f in folder.parent.iterdir()] == ["01-preprocessed"]

    @pytest.mark.parametrize(
        "mime_type",
        [
            "image/gif",
            "text/plain",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ],
    )
    def test_types_no_service_accepts(self, tmp_path: Path, mime_type: str) -> None:
        job = _job(tmp_path, file_type=mime_type)

        error = _failure(job, lambda _: pytest.fail("must not be sent"))

        assert error.code is JobErrorCode.UNSUPPORTED_FILE_TYPE

    @pytest.mark.parametrize(
        ("response", "code"),
        [
            (httpx.Response(400, json={}), JobErrorCode.FILE_REJECTED),
            (httpx.Response(413), JobErrorCode.FILE_TOO_LARGE),
            (httpx.Response(422, json={}), JobErrorCode.PROCESSING_FAILED),
            (
                httpx.Response(200, json={"status": "failed", "error": "x"}),
                JobErrorCode.PROCESSING_FAILED,
            ),
            (httpx.Response(401), JobErrorCode.PIPELINE_NOT_CONFIGURED),
            (httpx.Response(403), JobErrorCode.PIPELINE_NOT_CONFIGURED),
            (httpx.Response(404), JobErrorCode.PIPELINE_NOT_CONFIGURED),
            (
                httpx.Response(302, headers={"Location": "http://evil/"}),
                JobErrorCode.PIPELINE_NOT_CONFIGURED,
            ),
            (httpx.Response(200, text="<html>"), JobErrorCode.PIPELINE_NOT_CONFIGURED),
            (httpx.Response(200, json=[]), JobErrorCode.PIPELINE_NOT_CONFIGURED),
        ],
    )
    def test_final_errors_are_not_retried(
        self, tmp_path: Path, response: httpx.Response, code: JobErrorCode
    ) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.host)
            return response

        error = _failure(_job(tmp_path), handler)

        assert error.code is code
        assert calls == ["doc"]
        assert not (tmp_path / "results").exists()


class TestRetries:
    """Temporary failures are retried within the job's time limit."""

    @pytest.mark.parametrize(
        "problem",
        [
            httpx.Response(503),
            httpx.Response(429),
            httpx.Response(500),
            httpx.Response(529),
            httpx.ConnectError("refused"),
            httpx.RemoteProtocolError("disconnected"),
        ],
    )
    def test_recovers(
        self, tmp_path: Path, clock: Clock, problem: httpx.Response | Exception
    ) -> None:
        answers = iter([problem, problem, DOC_OK])
        bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        _run(_job(tmp_path), handler)

        assert clock.sleeps == [1, 2]
        assert all(b"file content" in body for body in bodies), "file is sent again"

    def test_gives_up(self, tmp_path: Path, clock: Clock) -> None:
        error = _failure(_job(tmp_path), lambda _: httpx.Response(503, text="busy"))

        assert error.code is JobErrorCode.SERVICE_UNAVAILABLE
        assert "HTTP 503: busy" in error.detail
        assert clock.sleeps == [1, 2]

    # "45" is above max_delay (30): the service's wish is not cut short.
    @pytest.mark.parametrize(
        ("header", "expected"), [("7", 7), ("45", 45), ("Fri, 25 Dec 2026", 1)]
    )
    def test_honours_retry_after(
        self, tmp_path: Path, clock: Clock, header: str, expected: float
    ) -> None:
        busy = httpx.Response(429, headers={"Retry-After": header})
        answers = iter([busy, DOC_OK])

        _run(_job(tmp_path), lambda _: next(answers))

        assert clock.sleeps == [expected]

    def test_does_not_retry_sooner_than_asked(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        busy = httpx.Response(429, headers={"Retry-After": "999"})

        error = _failure(_job(tmp_path), lambda _: busy)

        assert error.code is JobErrorCode.SERVICE_UNAVAILABLE
        assert clock.sleeps == []

    def test_nothing_is_sent_once_time_is_up(self, clock: Clock) -> None:
        transport = httpx.MockTransport(lambda _: pytest.fail("sent"))
        config = PipelineConfig(name="x", url="http://doc", timeout=1)

        with ServiceClient(config, "t", transport=transport) as client:
            clock.now += 2
            with pytest.raises(PipelineError) as caught:
                client.get("/status")

        assert caught.value.code is JobErrorCode.TIMEOUT

    def test_time_limit_covers_all_attempts(self, tmp_path: Path, clock: Clock) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            clock.now += request.extensions["timeout"]["read"]
            raise httpx.ReadTimeout("slow")

        error = _failure(_job(tmp_path), handler)

        assert error.code is JobErrorCode.TIMEOUT
        assert clock.now == 1100


class TestPrepareAudio:
    """Audio and video: submit, poll, fetch the results."""

    remote_id = str(uuid4())

    def _service(self, *statuses: dict[str, Any]) -> tuple[Handler, list[str]]:
        """Fake service that reports the given statuses in turn."""
        answers = iter(statuses)
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            calls.append(f"{request.method} {path}")
            if path == "/api/v1/process":
                assert b'name="language"\r\n\r\nes' in request.read()
                assert b'filename="call.mp3"' in request.content
                return httpx.Response(
                    202,
                    json={"job_id": self.remote_id, "status_url": "http://evil/x"},
                )
            if path == f"/api/v1/status/{self.remote_id}":
                return httpx.Response(200, json=next(answers))
            if path == f"/api/v1/results/{self.remote_id}":
                transcription = {"transcript": "hola"}
                return httpx.Response(
                    200, json={"result": {"transcription": transcription}}
                )
            if path.endswith("/transcript.txt"):
                return httpx.Response(200, text="hola")
            return httpx.Response(404)

        return handler, calls

    def test_waits_and_stores_what_is_available(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        job = _audio_job(tmp_path)
        handler, calls = self._service(
            {"status": "queued"}, {"status": "transcribing"}, {"status": "completed"}
        )

        path = _run(job, handler)

        assert path == f"{job.trace_id}/02-transcribed"
        folder = tmp_path / "results" / path
        # What was left out is reported, see test_incomplete_results.py.
        assert {f.name for f in folder.iterdir()} == {"result.json", "transcript.txt"}
        assert (folder / "transcript.txt").read_text() == "hola"
        assert calls.count(f"GET /api/v1/status/{self.remote_id}") == 3
        assert clock.sleeps == [2, 3, 4.5]

    @pytest.mark.parametrize(
        "body",
        [{}, {"result": {}}, {"result": {"transcription": None, "warning": "w"}}],
    )
    def test_completed_without_a_transcript_is_not_success(
        self, tmp_path: Path, body: dict[str, Any]
    ) -> None:
        handler, _ = self._service({"status": "completed"})

        def without_transcript(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/api/v1/results/"):
                return httpx.Response(200, json=body)
            return handler(request)

        error = _failure(_audio_job(tmp_path), without_transcript)

        assert error.code is JobErrorCode.PIPELINE_NOT_CONFIGURED
        assert not (tmp_path / "results").exists()

    def test_artifact_outage_is_not_success(self, tmp_path: Path) -> None:
        handler, _ = self._service({"status": "completed"})

        def artifacts_down(request: httpx.Request) -> httpx.Response:
            if "/artifacts/" in request.url.path:
                return httpx.Response(503)
            return handler(request)

        error = _failure(_audio_job(tmp_path), artifacts_down)

        assert error.code is JobErrorCode.SERVICE_UNAVAILABLE
        assert not (tmp_path / "results").exists()

    @pytest.mark.parametrize(
        "problem",
        [
            httpx.Response(500),
            httpx.Response(502),
            httpx.ReadTimeout("slow"),
            httpx.RemoteProtocolError("disconnected"),
        ],
    )
    def test_is_not_submitted_twice_after_an_unclear_failure(
        self, tmp_path: Path, problem: httpx.Response | Exception
    ) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if isinstance(problem, Exception):
                raise problem
            return problem

        error = _failure(_audio_job(tmp_path), handler)

        # Only a 500 can mean that the recording is the problem.
        assert error.code is (
            JobErrorCode.SERVICE_ERROR
            if isinstance(problem, httpx.Response) and problem.status_code == 500
            else JobErrorCode.SERVICE_UNAVAILABLE
        )
        assert calls == ["/api/v1/process"]

    @pytest.mark.parametrize(
        ("answers", "code"),
        [
            ([500], JobErrorCode.SERVICE_ERROR),
            # Not taken twice, then an internal error: the last answer counts.
            ([503, 429, 500], JobErrorCode.SERVICE_ERROR),
            ([502], JobErrorCode.SERVICE_UNAVAILABLE),
            ([503, 503, 503], JobErrorCode.SERVICE_UNAVAILABLE),
            ([504], JobErrorCode.SERVICE_UNAVAILABLE),
            ([httpx.ConnectError("refused")] * 3, JobErrorCode.SERVICE_UNAVAILABLE),
            ([httpx.ConnectTimeout("slow")] * 3, JobErrorCode.SERVICE_UNAVAILABLE),
            ([httpx.ReadTimeout("slow")], JobErrorCode.SERVICE_UNAVAILABLE),
        ],
        ids=[
            "500",
            "busy-then-500",
            "502",
            "503",
            "504",
            "refused",
            "connect-timeout",
            "read-timeout",
        ],
    )
    def test_only_an_internal_error_blames_the_file(
        self,
        tmp_path: Path,
        answers: list[int | httpx.TransportError],
        code: JobErrorCode,
    ) -> None:
        remaining = list(answers)

        def handler(request: httpx.Request) -> httpx.Response:
            answer = remaining.pop(0)
            if isinstance(answer, int):
                return httpx.Response(answer)
            raise answer

        error = _failure(_audio_job(tmp_path), handler)

        assert error.code is code
        assert remaining == []
        described = describe_job_error(code)
        assert ("damaged" in described.message) is (code is JobErrorCode.SERVICE_ERROR)
        assert described.retryable

    @pytest.mark.parametrize("step", ["status", "results", "artifacts"])
    def test_an_internal_error_after_acceptance_is_not_blamed_on_the_file(
        self, tmp_path: Path, step: str
    ) -> None:
        # The service has read the recording by then.
        handler, _ = self._service({"status": "completed"})

        def broken(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith(f"/api/v1/{step}/"):
                return httpx.Response(500)
            return handler(request)

        error = _failure(_audio_job(tmp_path), broken)

        assert error.code is JobErrorCode.SERVICE_UNAVAILABLE

    def test_an_internal_error_from_prepare_doc_is_unchanged(
        self, tmp_path: Path
    ) -> None:
        error = _failure(_job(tmp_path), lambda _: httpx.Response(500))

        assert error.code is JobErrorCode.SERVICE_UNAVAILABLE

    @pytest.mark.parametrize(
        "problem",
        [httpx.Response(503), httpx.Response(429), httpx.ConnectError("refused")],
    )
    def test_is_submitted_again_if_it_was_not_taken(
        self, tmp_path: Path, problem: httpx.Response | Exception
    ) -> None:
        handler, calls = self._service({"status": "completed"})
        problems = [problem]

        def flaky(request: httpx.Request) -> httpx.Response:
            if problems:
                first = problems.pop()
                if isinstance(first, Exception):
                    raise first
                return first
            return handler(request)

        _run(_audio_job(tmp_path), flaky)

        assert calls[0] == "POST /api/v1/process"

    def test_failed_transcription(self, tmp_path: Path) -> None:
        handler, _ = self._service({"status": "failed", "error": "no speech"})

        error = _failure(_audio_job(tmp_path), handler)

        assert error.code is JobErrorCode.PROCESSING_FAILED
        assert error.detail == "no speech"

    @pytest.mark.parametrize("step", ["status", "results"])
    def test_job_the_service_has_lost(self, tmp_path: Path, step: str) -> None:
        # The submit just worked, so the service is set up: a 404 for the job it
        # accepted means that the job is gone (expired, or lost in a restart).
        handler, _ = self._service({"status": "completed"})

        def forgotten(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith(f"/api/v1/{step}/"):
                return httpx.Response(404, json={"detail": "Job not found: x"})
            return handler(request)

        error = _failure(_audio_job(tmp_path), forgotten)

        assert error.code is JobErrorCode.SERVICE_UNAVAILABLE
        assert "Job not found" in error.detail
        assert not (tmp_path / "results").exists()

    def test_never_finishing_transcription(self, tmp_path: Path, clock: Clock) -> None:
        handler, _ = self._service(*[{"status": "queued"}] * 100)

        error = _failure(_audio_job(tmp_path), handler)

        assert error.code is JobErrorCode.TIMEOUT
        assert clock.now <= 1100

    @pytest.mark.parametrize("job_id", [None, "../../admin", "1"])
    def test_job_id_must_be_a_uuid(self, tmp_path: Path, job_id: str | None) -> None:
        error = _failure(
            _audio_job(tmp_path), lambda _: httpx.Response(202, json={"job_id": job_id})
        )

        assert error.code is JobErrorCode.PIPELINE_NOT_CONFIGURED


class TestRunPipeline:
    """Problems that are found before anything is sent."""

    @pytest.mark.parametrize(
        ("overrides", "code"),
        [
            ({"routed_to": Pipeline.NONE}, JobErrorCode.UNSUPPORTED_FILE_TYPE),
            ({"routed_to": Pipeline.FUSION}, JobErrorCode.UNSUPPORTED_FILE_TYPE),
            ({"file_path": "/nonexistent/x.pdf"}, JobErrorCode.FILE_MISSING),
        ],
    )
    def test_nothing_to_send(
        self, tmp_path: Path, overrides: dict[str, Any], code: JobErrorCode
    ) -> None:
        error = _failure(_job(tmp_path, **overrides), lambda _: pytest.fail("sent"))

        assert error.code is code

    def test_unsupported_type_is_reported_even_without_a_service(
        self, tmp_path: Path
    ) -> None:
        config = PipelineConfiguration.model_validate({"pipelines": {}})
        job = _job(tmp_path, file_type="image/gif")
        with patch(
            "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
        ):
            error = _failure(job, lambda _: pytest.fail("sent"))

        assert error.code is JobErrorCode.UNSUPPORTED_FILE_TYPE

    def test_job_timeout_while_storing_leaves_nothing_behind(
        self, tmp_path: Path
    ) -> None:
        job = _job(tmp_path)

        with (
            patch("pathlib.Path.rename", side_effect=JobTimeoutException("late")),
            pytest.raises(JobTimeoutException),
        ):
            _run(job, lambda _: DOC_OK)

        assert list((tmp_path / "results" / str(job.trace_id)).iterdir()) == []

    @pytest.mark.parametrize("pipelines", [{}, {"ocr": {"name": "Prepare-Doc"}}])
    def test_service_not_set_up(
        self, tmp_path: Path, pipelines: dict[str, Any]
    ) -> None:
        config = PipelineConfiguration.model_validate({"pipelines": pipelines})
        with patch(
            "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
        ):
            error = _failure(_job(tmp_path), lambda _: pytest.fail("sent"))

        assert error.code is JobErrorCode.PIPELINE_NOT_CONFIGURED

    def test_running_the_same_job_again_replaces_its_results(
        self, tmp_path: Path
    ) -> None:
        job = _job(tmp_path)
        _run(job, lambda _: DOC_OK)
        folder = tmp_path / "results" / str(job.trace_id) / "01-preprocessed"
        (folder / "stale.txt").write_text("old")

        _run(job, lambda _: DOC_OK)

        assert [f.name for f in folder.iterdir()] == ["result.json"]

    def test_failed_write_leaves_nothing_behind(self, tmp_path: Path) -> None:
        job = _job(tmp_path)

        with (
            patch("pathlib.Path.rename", side_effect=OSError("disk full")),
            pytest.raises(OSError, match="disk full"),
        ):
            _run(job, lambda _: DOC_OK)

        assert list((tmp_path / "results" / str(job.trace_id)).iterdir()) == []
