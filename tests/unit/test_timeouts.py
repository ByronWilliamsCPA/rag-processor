"""A request that times out is tried again where that is safe.

Each attempt used to get all the time the job had left, so a hung service was
asked once. These tests run the shipped settings against a clock that only the
client's waiting and the fake service move.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import load_pipeline_config
from rag_processor.models.job import Job, Pipeline
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import PipelineError, run_pipeline

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from rag_processor.core.pipeline_config import PipelineConfiguration

SHIPPED = Path(__file__).parents[2] / "config" / "pipelines.yaml"
DOC_OK = httpx.Response(200, json={"status": "completed", "result": {"num_pages": 1}})
REMOTE_ID = "7b3f0c1e-9a55-4c0e-8d55-2a6f1d7e0b11"


class Clock:
    """Time that only moves when the code under test waits."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Iterator[Clock]:
    """Replace real waiting in the client."""
    fake = Clock()
    with patch("rag_processor.pipelines.client.time", fake):
        yield fake


@pytest.fixture
def shipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PipelineConfiguration]:
    """Run against the shipped pipeline settings."""
    monkeypatch.setattr(settings, "result_dir", str(tmp_path / "results"))
    monkeypatch.setenv("PREPARE_DOC_URL", "http://doc")
    monkeypatch.setenv("PREPARE_AUDIO_URL", "http://audio")
    config = load_pipeline_config(SHIPPED)
    with patch(
        "rag_processor.pipelines.runner.get_pipeline_config", return_value=config
    ):
        yield config


def _job(tmp_path: Path, pipeline: Pipeline, mime_type: str) -> Job:
    source = tmp_path / "stored-upload"
    source.write_bytes(b"content")
    return Job(
        batch_id=uuid4(),
        filename="file",
        file_path=str(source),
        file_type=mime_type,
        file_size_bytes=7,
        routed_to=pipeline,
    )


def _run(job: Job, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    run_pipeline(job, transport=httpx.MockTransport(handler))


class TestPrepareDoc:
    """One request that answers when the document is done."""

    def test_a_hung_service_is_asked_three_times_within_the_deadline(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        waits: list[float] = []

        def hangs(request: httpx.Request) -> httpx.Response:
            waits.append(request.extensions["timeout"]["read"])
            clock.now += waits[-1]
            raise httpx.ReadTimeout("no answer")

        with pytest.raises(PipelineError) as caught:
            _run(_job(tmp_path, Pipeline.OCR, "image/png"), hangs)

        assert caught.value.code is JobErrorCode.TIMEOUT
        assert waits == [900, 900, 900]
        assert clock.now - 1000 <= shipped.pipelines[Pipeline.OCR].timeout

    def test_a_retry_after_a_timeout_can_succeed(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        answers = iter([None, DOC_OK])

        def handler(request: httpx.Request) -> httpx.Response:
            answer = next(answers)
            if answer is None:
                clock.now += request.extensions["timeout"]["read"]
                raise httpx.ReadTimeout("no answer")
            return answer

        _run(_job(tmp_path, Pipeline.OCR, "image/png"), handler)

    def test_a_slow_document_still_succeeds_the_first_time(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        requests: list[httpx.Request] = []

        def slow(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            # Just under what one attempt, and the whole job, was given before.
            assert request.extensions["timeout"]["read"] >= 899
            clock.now += 899
            return DOC_OK

        _run(_job(tmp_path, Pipeline.OCR, "image/png"), slow)

        assert len(requests) == 1


class TestPrepareAudio:
    """A submit, then status and result requests."""

    def test_a_submit_that_times_out_is_not_repeated(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        requests: list[httpx.Request] = []

        def hangs(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            clock.now += request.extensions["timeout"]["read"]
            raise httpx.ReadTimeout("no answer")

        with pytest.raises(PipelineError) as caught:
            _run(_job(tmp_path, Pipeline.TRANSCRIPTION, "audio/mpeg"), hangs)

        # The service may have taken it: a second copy would be billed again.
        assert len(requests) == 1
        assert caught.value.code is JobErrorCode.TIMEOUT

    def test_a_hung_status_request_is_repeated(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        polls: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/process":
                return httpx.Response(202, json={"job_id": REMOTE_ID})
            if path.startswith("/api/v1/status/"):
                polls.append(request.extensions["timeout"]["read"])
                if len(polls) < 3:
                    clock.now += polls[-1]
                    raise httpx.ReadTimeout("no answer")
                return httpx.Response(200, json={"status": "completed"})
            return httpx.Response(200, json={"result": {"transcription": {}}})

        _run(_job(tmp_path, Pipeline.TRANSCRIPTION, "audio/mpeg"), handler)

        assert polls == [60, 60, 60]

    def test_a_service_that_stops_answering_is_reported_as_unavailable(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/process":
                return httpx.Response(202, json={"job_id": REMOTE_ID})
            clock.now += request.extensions["timeout"]["read"]
            raise httpx.ReadTimeout("no answer")

        with pytest.raises(PipelineError) as caught:
            _run(_job(tmp_path, Pipeline.TRANSCRIPTION, "audio/mpeg"), handler)

        assert caught.value.code is JobErrorCode.SERVICE_UNAVAILABLE
        attempts = shipped.pipelines[Pipeline.TRANSCRIPTION].retries.max_attempts
        assert f"(attempt {attempts})" in caught.value.detail
        # Long before the two hours a recording is given.
        assert clock.now - 1000 < 600

    def test_no_request_is_given_longer_than_the_job_has(
        self, tmp_path: Path, clock: Clock, shipped: PipelineConfiguration
    ) -> None:
        total = shipped.pipelines[Pipeline.TRANSCRIPTION].timeout

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.extensions["timeout"]["read"] <= 1000 + total - clock.now
            if request.url.path == "/api/v1/process":
                clock.now += total - 10
                return httpx.Response(202, json={"job_id": REMOTE_ID})
            return httpx.Response(200, json={"status": "processing"})

        with pytest.raises(PipelineError) as caught:
            _run(_job(tmp_path, Pipeline.TRANSCRIPTION, "audio/mpeg"), handler)

        assert caught.value.code is JobErrorCode.TIMEOUT
