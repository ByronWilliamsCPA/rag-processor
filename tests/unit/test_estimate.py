"""The estimate of how long a batch still needs, and when none is given.

The queues and the worker registrations are written by RQ's own code on an
in-memory Redis, so the estimate reads what it would read in service.
"""

from __future__ import annotations

import random
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

import fakeredis
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Worker
from rq.utils import now, utcformat

from rag_processor.api import batch as batch_api
from rag_processor.core.config import settings
from rag_processor.core.exceptions import ConfigurationError
from rag_processor.main import app
from rag_processor.models.batch import Batch, BatchStatus
from rag_processor.models.job import Job, JobStatus, Pipeline, Priority
from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines import PipelineError
from rag_processor.pipelines.outcome import PipelineResult
from rag_processor.queue import estimate as estimate_module
from rag_processor.queue import jobs as jobs_module
from rag_processor.queue.client import QueueClient, run_id
from rag_processor.queue.estimate import (
    LENGTH_FACTOR,
    MIN_RUNS,
    Entry,
    Slot,
    TimeRange,
    TranscriptionSpeed,
    estimate_time_remaining,
    finish_range,
    predict,
    rounded,
)
from rag_processor.queue.redis_store import (
    RECORDING_TIMES_KEPT,
    RUN_TIMES_KEPT,
    RUN_TIMES_MAX_AGE_SECONDS,
    RecordingRun,
    RedisStore,
    RunTime,
    length_band,
    size_band,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

PDF = "application/pdf"
WAV = "audio/wav"
TIFF = "image/tiff"
MB = 1_000_000
ALL = ("high", "default", "low")
NOW = 1_000_000.0


def _runs(*seconds: float, size: int = MB, age: float = 0) -> list[RunTime]:
    return [RunTime(value, size, NOW - age) for value in seconds]


class TestPredict:
    def test_takes_the_range_of_recent_runs(self) -> None:
        found = predict(_runs(10, 11, 12, 13, 14), MB, NOW)

        assert found == TimeRange(pytest.approx(10.4), pytest.approx(13.6))

    def test_says_nothing_from_too_few_runs(self) -> None:
        assert predict(_runs(*[10] * (MIN_RUNS - 1)), MB, NOW) is None

    def test_ignores_runs_of_files_of_another_size(self) -> None:
        runs = [*_runs(*[10] * 4), *_runs(*[99] * 9, size=10 * MB)]

        assert predict(runs, MB, NOW) is None
        assert predict([*runs, *_runs(10, size=2 * MB)], MB, NOW) == TimeRange(10, 10)

    def test_treats_small_files_as_alike(self) -> None:
        assert predict(_runs(*[3] * 5, size=200), 90_000, NOW) == TimeRange(3, 3)

    def test_ignores_runs_that_are_too_old(self) -> None:
        old = _runs(*[10] * 9, age=RUN_TIMES_MAX_AGE_SECONDS + 1)

        assert predict(old, MB, NOW) is None

    def test_says_nothing_about_runs_that_differ_widely(self) -> None:
        """Recordings of very different length, for example."""
        assert predict(_runs(20, 25, 600, 3000, 4000), MB, NOW) is None

    def test_tolerates_differences_of_a_second_or_two(self) -> None:
        assert predict(_runs(0.2, 0.3, 0.5, 1.0, 1.5), MB, NOW) is not None


def _transcribed(*lengths: float, fixed: float = 5, per_second: float = 0.05) -> list:
    """Runs of recordings whose time is a fixed part plus one per second of audio."""
    return [
        RecordingRun(fixed + per_second * length, length, NOW) for length in lengths
    ]


def _said(runs: list[RecordingRun], audio_seconds: float) -> TimeRange | None:
    speed = TranscriptionSpeed.of(runs, NOW)
    return None if speed is None else speed.predict(audio_seconds)


def _about(low: float, high: float) -> TimeRange:
    return TimeRange(pytest.approx(low), pytest.approx(high))


class TestPredictRecording:
    """Lengths are of the audio; 5 s and 0.05 s per second of it unless said."""

    def test_goes_by_the_time_per_second_of_audio(self) -> None:
        runs = _transcribed(60, 120, 600, 1200, 1800)

        assert _said(runs, 900) == _about(50, 50)
        assert _said(runs, 300) == _about(20, 20)

    def test_does_not_scale_the_fixed_part_with_the_length(self) -> None:
        """A run of 10 s of audio takes 5.5 s: by rate alone, 1 h would be 33 min."""
        runs = _transcribed(10, 10, 10, 600, 600)

        assert _said(runs, 30) == _about(6.5, 6.5)
        assert _said(runs, 600) == _about(35, 35)

    def test_allows_for_either_beyond_what_recent_runs_show(self) -> None:
        runs = _transcribed(10, 10, 600, 600, 600)

        # Longer: no quicker than the longest, at most in proportion to the length
        assert _said(runs, 900) == _about(35, 52.5)
        # Shorter: no slower than the shortest, at least in proportion
        assert _said(runs, 5) == _about(2.75, 5.5)

    @pytest.mark.parametrize("length", [2, 14_400])
    def test_says_nothing_far_from_the_lengths_that_ran(self, length: float) -> None:
        runs = _transcribed(60, 60, 600, 600, 600)

        assert _said(runs, length) is None

    def test_a_length_that_one_run_backs_is_not_enough(self) -> None:
        """Else one slow or quick long recording would set the pace of all."""
        runs = [*_transcribed(*[60] * MIN_RUNS), RecordingRun(900, 3600, NOW)]

        assert _said(runs, 60) == _about(8, 8)
        assert _said(runs, 3600) is None

    def test_one_odd_run_does_not_turn_the_line(self) -> None:
        odd = RecordingRun(60, 60, NOW)
        runs = [*_transcribed(60, 60, 60, 1800, 1800, 1800, 1800), odd]

        speed = TranscriptionSpeed.of(runs, NOW)

        assert speed is not None
        assert speed.line is not None
        assert speed.line.fixed == pytest.approx(5)
        assert speed.line.per_second == pytest.approx(0.05)

    def test_recordings_of_one_length_say_little_of_others(self) -> None:
        runs = _transcribed(*[600] * MIN_RUNS)

        assert _said(runs, 600) == _about(35, 35)
        # The time may grow with the length or not at all
        assert _said(runs, 900) == _about(35, 52.5)
        assert _said(runs, 400) == _about(35 * 2 / 3, 35)
        assert _said(runs, 60) is None
        assert _said(runs, 3600) is None

    def test_without_a_line_only_recordings_of_about_its_length_count(self) -> None:
        runs = [*_transcribed(*[60] * MIN_RUNS), *_transcribed(3600)]

        assert _said(runs, 60) == _about(8, 8)
        assert _said(runs, 3600) is None

    def test_says_nothing_from_too_few_runs(self) -> None:
        assert _said(_transcribed(*[60] * (MIN_RUNS - 1)), 60) is None

    def test_ignores_runs_that_are_too_old(self) -> None:
        old = NOW - RUN_TIMES_MAX_AGE_SECONDS - 1
        runs = [RecordingRun(8, 60, old)] * MIN_RUNS

        assert _said(runs, 60) is None

    def test_says_nothing_about_runs_that_stray_far_from_any_line(self) -> None:
        runs = [
            RecordingRun(seconds, length, NOW)
            for seconds, length in ((3, 60), (40, 60), (20, 600), (300, 600), (9, 60))
        ]

        assert _said(runs, 60) is None
        assert _said(runs, 600) is None

    def test_the_jitter_of_short_runs_does_not_hide_long_ones(self) -> None:
        """A short run takes 2 s or 5 s, as the worker asks then: 2.5 times apart."""
        short = [RecordingRun(seconds, 30, NOW) for seconds in (2, 5, 2, 5, 2, 5)]
        runs = [*short, *_transcribed(*[1800] * MIN_RUNS)]

        found = _said(runs, 1800)

        assert found is not None
        assert (found.low, found.high) == pytest.approx((95, 95), abs=1)

    def test_a_line_is_never_below_nothing(self) -> None:
        """Times that grow faster than the length would give a negative fixed part."""
        runs = [
            RecordingRun(seconds, length, NOW)
            for seconds, length in ((1, 100), (1, 100), (90, 1000), (90, 1000), (1, 90))
        ]

        speed = TranscriptionSpeed.of(runs, NOW)

        assert speed is not None
        assert speed.line is not None
        assert speed.line.fixed >= 0
        assert speed.line.per_second >= 0


def test_lengths_are_banded_by_doubling() -> None:
    assert [length_band(n) for n in (0, 59.9, 60, 119, 120, 14_400, 1e6)] == [
        0,
        0,
        1,
        1,
        2,
        8,
        10,
    ]


@pytest.mark.parametrize("seed", range(5))
def test_the_neighbours_found_by_place_are_those_found_one_by_one(seed: int) -> None:
    rng = random.Random(seed)
    lengths = [rng.choice((15, 30, 60, 120)) * rng.choice((1, 3, 7)) for _ in range(40)]
    speed = TranscriptionSpeed.of(_transcribed(*lengths), NOW)
    assert speed is not None

    # Every length that ran, the edges of its neighbourhood, and what is beyond
    for length in {ran * by for ran in lengths for by in (0.4, 0.5, 1, 2, 2.1)}:
        assert speed._near(length) == tuple(
            run
            for run in speed.runs
            if length / LENGTH_FACTOR <= run.audio_seconds <= length * LENGTH_FACTOR
        )


def _slot(*queues: str, busy: float = 0, takes_more: bool = True) -> Slot:
    return Slot(queues or ALL, TimeRange(busy, busy), takes_more)


def _entry(seconds: float | None = 10, *, wanted: bool = True) -> Entry:
    return Entry(None if seconds is None else TimeRange(seconds, seconds), wanted)


def test_sizes_are_banded_by_doubling() -> None:
    assert [size_band(n) for n in (0, 199_999, 200_000, 399_999, 400_000)] == [
        0,
        0,
        1,
        1,
        2,
    ]


class TestPlayingTheQueuesForward:
    def test_one_worker_takes_the_jobs_in_turn(self) -> None:
        found = finish_range([_slot()], {"default": [_entry(), _entry()]})

        assert found == TimeRange(20, 20)

    def test_two_workers_share_them(self) -> None:
        found = finish_range([_slot(), _slot()], {"default": [_entry()] * 3})

        assert found == TimeRange(20, 20)

    def test_a_busy_worker_takes_its_next_job_later(self) -> None:
        found = finish_range([_slot(busy=7)], {"default": [_entry()]})

        assert found == TimeRange(17, 17)

    def test_work_queued_ahead_is_counted(self) -> None:
        queue = [_entry(30, wanted=False), _entry()]

        assert finish_range([_slot()], {"default": queue}) == TimeRange(40, 40)

    def test_higher_priority_work_goes_first(self) -> None:
        queues = {"high": [_entry(30, wanted=False)], "default": [_entry()]}

        assert finish_range([_slot()], queues) == TimeRange(40, 40)

    def test_a_worker_of_one_queue_takes_nothing_else(self) -> None:
        queues = {"high": [], "default": [_entry(), _entry()]}

        found = finish_range([_slot("high"), _slot()], queues)

        assert found == TimeRange(20, 20)

    def test_nothing_is_said_behind_work_of_unknown_length(self) -> None:
        queue = [_entry(None, wanted=False), _entry()]

        assert finish_range([_slot()], {"default": queue}) is None

    def test_unknown_work_further_back_does_not_matter(self) -> None:
        queue = [_entry(), _entry(None, wanted=False)]

        assert finish_range([_slot()], {"default": queue}) == TimeRange(10, 10)

    def test_unknown_work_on_a_worker_of_no_queue_of_the_batch_does_not_matter(
        self,
    ) -> None:
        queues = {"default": [_entry()], "low": [_entry(None, wanted=False)]}

        found = finish_range([_slot("low"), _slot("default")], queues)

        assert found == TimeRange(10, 10)

    def test_nothing_is_said_without_a_worker_for_the_queue(self) -> None:
        assert finish_range([_slot("high")], {"default": [_entry()]}) is None
        assert finish_range([], {"default": [_entry()]}) is None

    def test_a_worker_told_to_stop_takes_nothing_more(self) -> None:
        stopping = _slot(takes_more=False)

        assert finish_range([stopping], {"default": [_entry()]}) is None
        found = finish_range([stopping, _slot()], {"default": [_entry(), _entry()]})
        assert found == TimeRange(20, 20)

    def test_the_slow_and_the_quick_case_give_the_range(self) -> None:
        queue = [Entry(TimeRange(10, 15), wanted=True)] * 2

        assert finish_range([_slot()], {"default": queue}) == TimeRange(20, 30)

    def test_what_is_still_running_counts(self) -> None:
        found = finish_range([_slot()], {"default": []}, [TimeRange(3, 8)])

        assert found == TimeRange(3, 8)

    def test_rounding_widens_the_range(self) -> None:
        assert rounded(TimeRange(1.9, 2.1)) == (1, 3)


class System:
    """The records, RQ's queues and RQ's workers, on one in-memory Redis."""

    def __init__(self) -> None:
        server = fakeredis.FakeServer()
        self.redis = fakeredis.FakeRedis(server=server, decode_responses=True)
        self.raw = fakeredis.FakeRedis(server=server)  # RQ needs bytes
        self.store = RedisStore(redis_client=self.redis)
        self.client = QueueClient(redis_client=self.raw)
        self.jobs: dict[object, list[Job]] = {}

    def worker(self, *queues: str) -> Worker:
        # By default one that takes from every queue there is, whatever they are
        names = list(queues) or list(self.client.queue_lists())
        worker = Worker(names, connection=self.raw, name=uuid4().hex)
        worker.register_birth()
        return worker

    def upload(
        self,
        count: int = 1,
        *,
        pipeline: Pipeline = Pipeline.DOC_PROCESSING,
        mime: str = PDF,
        size: int = MB,
        priority: Priority = Priority.NORMAL,
        length: float | None = None,
    ) -> Batch:
        batch = Batch(created_by_email="dev@localhost", total_files=count)
        jobs = [
            Job(
                batch_id=batch.batch_id,
                filename=f"file-{number}",
                file_path="/data/uploads/file",
                file_type=mime,
                file_size_bytes=size,
                duration_seconds=length,
                routed_to=pipeline,
                priority=priority,
            )
            for number in range(count)
        ]
        jobs_module.enqueue_batch_jobs(batch, jobs)
        self.jobs[batch.batch_id] = jobs
        return batch

    def ran(
        self,
        seconds: float,
        *,
        pipeline: Pipeline = Pipeline.DOC_PROCESSING,
        mime: str = PDF,
        size: int = MB,
        times: int = MIN_RUNS,
    ) -> None:
        for _ in range(times):
            self.store.record_run_time(pipeline.value, mime, size, seconds)

    def recording(
        self,
        length: float | None,
        *,
        size: int = MB,
        priority: Priority = Priority.NORMAL,
    ) -> Batch:
        return self.upload(
            pipeline=Pipeline.TRANSCRIPTION,
            mime=WAV,
            size=size,
            length=length,
            priority=priority,
        )

    def transcribed(self, *lengths: float) -> None:
        """Note runs that took 5 s plus 0.05 s per second of audio."""
        for length in lengths:
            self.store.record_recording_time(
                Pipeline.TRANSCRIPTION.value, WAV, length, 5 + 0.05 * length
            )

    def start(self, worker: Worker, job: Job, *, elapsed: float = 0) -> None:
        """Have a worker take a job, as if it had done so some time ago."""
        run = run_id(job.job_id, job.trace_id)
        for queue in self.client.queue_lists().values():
            self.raw.lrem(queue[1], 1, run)
        worker.set_state("busy")
        worker.set_current_job_id(run)
        deadline = (
            self.store.server_time()
            - elapsed
            + jobs_module._job_timeout(job)
            + jobs_module.LOST_JOB_GRACE_SECONDS
        )
        self.store.mark_active(job.job_id, deadline)
        self.store.update_job_status(job.job_id, status=JobStatus.PROCESSING.value)
        self.store.refresh_batch_progress(job.batch_id)

    def estimate(self, batch: Batch) -> tuple[int, int] | None:
        stored = self.store.get_batch(batch.batch_id)
        assert stored is not None
        found = estimate_time_remaining(
            stored,
            self.store.get_batch_jobs(batch.batch_id),
            self.store,
            self.client.queue_lists(),
        )
        return None if found is None else rounded(found)


@pytest.fixture
def system() -> Iterator[System]:
    built = System()
    with (
        patch.object(jobs_module, "get_redis_store", return_value=built.store),
        patch.object(jobs_module, "get_queue_client", return_value=built.client),
    ):
        yield built


class TestFromRedis:
    def test_a_queued_batch(self, system: System) -> None:
        system.worker()
        system.ran(10)

        assert system.estimate(system.upload(3)) == (30, 30)

    def test_nothing_while_the_speed_is_unknown(self, system: System) -> None:
        system.worker()
        system.ran(10, times=MIN_RUNS - 1)

        assert system.estimate(system.upload()) is None

    def test_other_batches_ahead_are_counted(self, system: System) -> None:
        system.worker()
        system.ran(10)
        system.upload(2)

        assert system.estimate(system.upload()) == (30, 30)

    def test_nothing_behind_work_of_unknown_length(self, system: System) -> None:
        system.worker()
        system.ran(10)
        system.upload(mime=TIFF, pipeline=Pipeline.OCR)

        assert system.estimate(system.upload()) is None

    def test_unknown_work_behind_the_batch_does_not_matter(
        self, system: System
    ) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload()
        system.upload(mime=WAV, pipeline=Pipeline.TRANSCRIPTION)

        assert system.estimate(batch) == (10, 10)

    def test_later_uploads_of_high_priority_go_first(self, system: System) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload()
        system.upload(2, priority=Priority.HIGH)

        assert system.estimate(batch) == (30, 30)

    def test_a_mix_of_documents_and_recordings(self, system: System) -> None:
        """Each kind is predicted from its own runs, never from an average."""
        system.worker()
        system.worker()
        system.ran(2)
        for _ in range(MIN_RUNS):
            system.store.record_recording_time(
                Pipeline.TRANSCRIPTION.value, WAV, 3600, 600
            )
        # Of high priority, so that a worker takes it before the documents
        system.recording(3600, priority=Priority.HIGH)

        assert system.estimate(system.upload(5)) == (10, 10)

    def test_a_running_job_is_counted_from_when_it_started(
        self, system: System
    ) -> None:
        worker = system.worker()
        system.ran(60)
        batch = system.upload(2)
        system.start(worker, system.jobs[batch.batch_id][0], elapsed=20)

        low, high = system.estimate(batch) or (0, 0)

        assert 99 <= low <= high <= 101

    def test_nothing_once_a_running_job_is_late(self, system: System) -> None:
        worker = system.worker()
        system.ran(10)
        batch = system.upload()
        system.start(worker, system.jobs[batch.batch_id][0], elapsed=30)

        assert system.estimate(batch) is None

    def test_nothing_when_the_worker_of_a_job_has_gone_silent(
        self, system: System
    ) -> None:
        lost = system.worker()
        system.worker()
        system.ran(60)
        batch = system.upload(2)
        system.start(lost, system.jobs[batch.batch_id][0])
        system.raw.hset(
            lost.key, "last_heartbeat", utcformat(now() - timedelta(minutes=5))
        )

        assert system.estimate(batch) is None

    def test_an_idle_worker_that_leaves_jobs_waiting_is_not_counted(
        self, system: System
    ) -> None:
        """Killed or stuck: RQ's idle workers take a waiting job at once."""
        gone = system.worker()
        system.worker()
        system.ran(10)
        silent_since = utcformat(now() - timedelta(seconds=30))
        system.raw.hset(gone.key, "last_heartbeat", silent_since)

        assert system.estimate(system.upload(4)) == (40, 40)

    def test_nothing_when_the_only_idle_worker_leaves_jobs_waiting(
        self, system: System
    ) -> None:
        stuck = system.worker()
        system.ran(10)
        silent_since = utcformat(now() - timedelta(seconds=30))
        system.raw.hset(stuck.key, "last_heartbeat", silent_since)

        assert system.estimate(system.upload()) is None

    def test_a_busy_worker_is_counted_between_its_heartbeats(
        self, system: System
    ) -> None:
        worker = system.worker()
        system.ran(60)
        batch = system.upload(2)
        system.start(worker, system.jobs[batch.batch_id][0])
        silent_since = utcformat(now() - timedelta(seconds=40))
        system.raw.hset(worker.key, "last_heartbeat", silent_since)

        low, high = system.estimate(batch) or (0, 0)

        assert 119 <= low <= high <= 121

    def test_nothing_for_a_job_that_no_queue_holds(self, system: System) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload(2)
        system.raw.lpop("rq:queue:default")

        assert system.estimate(batch) is None

    def test_nothing_for_a_job_that_is_being_taken(self, system: System) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload()
        taking, waiting = system.client.queue_lists()["default"]
        system.raw.lmove(waiting, taking)

        assert system.estimate(batch) is None

    def test_nothing_without_a_worker(self, system: System) -> None:
        system.ran(10)
        batch = system.upload()

        assert system.estimate(batch) is None

        suspended = system.worker()
        suspended.set_state("suspended")
        assert system.estimate(batch) is None

    def test_a_worker_told_to_stop_takes_no_queued_job(self, system: System) -> None:
        stopping = system.worker()
        system.ran(60)
        batch = system.upload(2)
        system.start(stopping, system.jobs[batch.batch_id][0])
        system.raw.hset(stopping.key, "shutdown_requested_date", utcformat(now()))

        assert system.estimate(batch) is None

    def test_an_idle_worker_is_not_on_its_last_job(self, system: System) -> None:
        """RQ leaves the name of the finished job in the worker's record."""
        worker = system.worker()
        system.ran(10)
        worker.set_current_job_id("some-finished-run")
        worker.set_state("idle")

        assert system.estimate(system.upload()) == (10, 10)

    def test_unknown_work_on_a_worker_of_other_queues_does_not_matter(
        self, system: System
    ) -> None:
        """Recordings and documents on queues and workers of their own."""
        system.worker("default")
        recordings = system.worker("recordings-low")
        system.ran(10)
        other = system.upload(
            mime=WAV, pipeline=Pipeline.TRANSCRIPTION, priority=Priority.LOW
        )
        system.start(recordings, system.jobs[other.batch_id][0])

        assert system.estimate(system.upload()) == (10, 10)

    def test_unknown_work_on_a_worker_the_batch_needs_does(
        self, system: System
    ) -> None:
        busy = system.worker()
        system.worker()
        system.ran(10)
        other = system.upload(mime=WAV, pipeline=Pipeline.TRANSCRIPTION)
        system.start(busy, system.jobs[other.batch_id][0])

        assert system.estimate(system.upload()) is None

    def test_unknown_work_queued_for_a_worker_of_other_queues_does_not_matter(
        self, system: System
    ) -> None:
        """A recording that waits for a recordings worker."""
        documents = system.worker("default")
        system.worker("recordings-low")
        system.ran(10)
        batch = system.upload(2)
        # Busy, so that the other worker is the first to be free in the playing
        system.start(documents, system.jobs[batch.batch_id][0])
        system.upload(mime=WAV, pipeline=Pipeline.TRANSCRIPTION, priority=Priority.LOW)
        waiting = system.client.queue_lists()["recordings-low"][1]
        assert system.raw.llen(waiting) == 1

        low, high = system.estimate(batch) or (0, 0)

        assert 19 <= low <= high <= 21

    def test_nothing_when_a_worker_serves_a_queue_that_is_not_known(
        self, system: System
    ) -> None:
        system.worker("urgent", "default")
        system.ran(10)

        assert system.estimate(system.upload()) is None

    def test_nothing_while_the_service_fails(self, system: System) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload()
        system.store.record_pipeline_failure(Pipeline.DOC_PROCESSING.value)

        assert system.estimate(batch) is None

        system.ran(10, times=1)
        assert system.estimate(batch) == (10, 10)

    def test_nothing_when_more_is_ahead_than_is_read(
        self, system: System, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(estimate_module, "QUEUE_LOOKAHEAD", 3)
        system.worker()
        system.ran(10)
        batch = system.upload()
        system.upload(3, priority=Priority.HIGH)

        assert system.estimate(batch) is None

        assert system.estimate(system.upload(4)) is None

    def test_a_worker_of_other_queues_does_not_use_up_what_was_not_read(
        self, system: System, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(estimate_module, "QUEUE_LOOKAHEAD", 4)
        system.worker("high")
        system.worker()
        system.ran(10)
        system.upload(4, priority=Priority.HIGH)
        system.upload(4, priority=Priority.HIGH)

        assert system.estimate(system.upload()) is None

    def test_many_small_files_do_not_push_out_what_is_known_of_large_ones(
        self, system: System
    ) -> None:
        system.worker()
        system.ran(60, size=20 * MB)
        system.ran(1, size=MB // 2, times=RUN_TIMES_KEPT)

        assert system.estimate(system.upload(size=20 * MB)) == (60, 60)

    def test_runs_of_somewhat_smaller_and_larger_files_count_together(
        self, system: System
    ) -> None:
        system.worker()
        for size, times in ((MB * 6 // 10, 2), (MB, 1), (MB * 19 // 10, 2)):
            system.ran(10, size=size, times=times)

        assert system.estimate(system.upload(size=MB)) == (10, 10)

    def test_nothing_for_a_finished_batch(self, system: System) -> None:
        batch = system.upload()
        batch.status = BatchStatus.COMPLETED

        with patch.object(RedisStore, "get_queue_snapshot") as read:
            found = estimate_time_remaining(
                batch, system.jobs[batch.batch_id], system.store, {}
            )

        assert found is None
        read.assert_not_called()

    def test_a_redis_error_gives_no_estimate(self, system: System) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload()

        with patch.object(
            RedisStore, "get_queue_snapshot", side_effect=RedisConnectionError
        ):
            assert system.estimate(batch) is None

    def test_a_broken_pipeline_config_gives_no_estimate(self, system: System) -> None:
        worker = system.worker()
        system.ran(10)
        batch = system.upload()
        system.start(worker, system.jobs[batch.batch_id][0])

        with patch.object(
            jobs_module, "get_pipeline_config", side_effect=ConfigurationError("bad")
        ):
            assert system.estimate(batch) is None

    def test_only_the_latest_runs_are_kept(self, system: System) -> None:
        system.ran(10, times=RUN_TIMES_KEPT + 5)
        kind = (Pipeline.DOC_PROCESSING.value, PDF, size_band(MB))

        history = system.store.get_run_times([kind])

        assert len(history.by_size[kind]) == RUN_TIMES_KEPT
        assert not history.failing
        key = f"eta:runs:{kind[0]}:{kind[1]}:{kind[2]}"
        assert 0 < system.redis.ttl(key) <= RUN_TIMES_MAX_AGE_SECONDS


class TestWorkersRecordRunTimes:
    @pytest.fixture
    def job(
        self, system: System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Job:
        monkeypatch.setattr(settings, "result_dir", str(tmp_path))
        batch = system.upload()
        return system.jobs[batch.batch_id][0]

    def _run(self, job: Job, outcome: PipelineResult | Exception) -> str:
        with patch.object(jobs_module, "run_pipeline", side_effect=[outcome]):
            return jobs_module.process_job_task(str(job.job_id))["status"]

    def _noted(self, system: System) -> tuple[list[RunTime], set[str]]:
        kind = (Pipeline.DOC_PROCESSING.value, PDF, size_band(MB))
        history = system.store.get_run_times([kind])
        return history.by_size[kind], history.failing

    def test_a_successful_run_is_timed(self, system: System, job: Job) -> None:
        assert self._run(job, PipelineResult("t/results")) == "completed"

        runs, failing = self._noted(system)
        assert [run.size_bytes for run in runs] == [MB]
        assert 0 <= runs[0].seconds < 5
        assert not failing

    def test_a_service_failure_is_noted(self, system: System, job: Job) -> None:
        failure = PipelineError(JobErrorCode.SERVICE_UNAVAILABLE, "down")

        assert self._run(job, failure) == "failed"

        assert self._noted(system) == ([], {Pipeline.DOC_PROCESSING.value})

    def test_a_refused_file_says_nothing_about_the_service(
        self, system: System, job: Job
    ) -> None:
        failure = PipelineError(JobErrorCode.FILE_REJECTED, "damaged")

        assert self._run(job, failure) == "failed"

        assert self._noted(system) == ([], set())

    def test_a_recording_is_timed_by_its_length(
        self, system: System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "result_dir", str(tmp_path))
        (job,) = system.jobs[system.recording(90.5).batch_id]

        assert self._run(job, PipelineResult("t/results")) == "completed"

        kind = (Pipeline.TRANSCRIPTION.value, WAV)
        history = system.store.get_run_times([], [kind])
        assert [run.audio_seconds for run in history.by_length[kind]] == [90.5]
        # Nothing about recordings is kept by size
        assert system.redis.keys("eta:runs:*") == []

    def test_a_job_completes_even_if_its_time_cannot_be_recorded(
        self, system: System, job: Job
    ) -> None:
        with patch.object(
            RedisStore, "record_run_time", side_effect=RedisConnectionError
        ):
            assert self._run(job, PipelineResult("t/results")) == "completed"

        stored = system.store.get_job(job.job_id)
        assert stored is not None
        assert stored.status is JobStatus.COMPLETED


class TestRecordings:
    """Recordings go by the length of their audio, never by the size of the file."""

    HISTORY = (60, 60, 120, 600, 600)

    @pytest.mark.parametrize("size", [MB // 10, MB, 400 * MB])
    def test_the_size_of_the_file_does_not_matter(
        self, system: System, size: int
    ) -> None:
        system.worker()
        system.transcribed(*self.HISTORY)

        assert system.estimate(system.recording(600, size=size)) == (35, 35)

    def test_no_estimate_for_a_length_that_is_not_known(self, system: System) -> None:
        system.worker()
        system.transcribed(*self.HISTORY)

        assert system.estimate(system.recording(None)) is None

    def test_an_unknown_length_ahead_holds_up_the_estimate_of_a_document(
        self, system: System
    ) -> None:
        system.worker()
        system.ran(10)
        system.transcribed(*self.HISTORY)
        # Of high priority, so that it goes before the document
        system.recording(None, priority=Priority.HIGH)

        assert system.estimate(system.upload()) is None

    def test_a_recording_ahead_counts_by_its_length(self, system: System) -> None:
        """Read from its record, which belongs to another batch."""
        system.worker()
        system.ran(10)
        system.transcribed(*self.HISTORY)
        system.recording(600, priority=Priority.HIGH)

        assert system.estimate(system.upload()) == (45, 45)

    def test_records_without_a_length_are_unknown(self, system: System) -> None:
        """Written by a release that did not keep it."""
        system.worker()
        system.ran(10)
        system.transcribed(*self.HISTORY)
        old = system.recording(600, priority=Priority.HIGH)
        (job,) = system.jobs[old.batch_id]
        system.redis.hdel(f"job:{job.job_id}", "duration_seconds")

        assert system.estimate(old) is None
        assert system.estimate(system.upload()) is None

    def test_a_running_recording_is_counted_from_when_it_started(
        self, system: System
    ) -> None:
        worker = system.worker()
        system.transcribed(*self.HISTORY)
        batch = system.recording(600)
        system.start(worker, system.jobs[batch.batch_id][0], elapsed=10)

        assert system.estimate(batch) == (24, 25)

    def test_a_retry_keeps_the_length(self, system: System) -> None:
        system.worker()
        system.transcribed(*self.HISTORY)
        batch = system.recording(600)
        (job,) = system.jobs[batch.batch_id]
        system.store.update_job_status(job.job_id, status=JobStatus.FAILED.value)
        for _, key in system.client.queue_lists().values():
            system.raw.delete(key)

        retried = jobs_module.retry_failed_job(job.job_id)

        assert retried is not None
        assert retried.duration_seconds == 600
        assert system.estimate(batch) == (35, 35)

    def test_only_the_latest_runs_of_each_length_are_kept(self, system: System) -> None:
        """So that many short recordings do not push out what long ones told."""
        system.worker()
        system.transcribed(600, 600, *[10] * (3 * RECORDING_TIMES_KEPT))
        kind = (Pipeline.TRANSCRIPTION.value, WAV)

        runs = system.store.get_run_times([], [kind]).by_length[kind]

        assert [run.audio_seconds for run in runs] == [
            *[10] * RECORDING_TIMES_KEPT,
            600,
            600,
        ]
        assert system.estimate(system.recording(600)) == (35, 35)

    def test_a_recording_of_a_single_sample_does_not_break_the_estimate(
        self, system: System
    ) -> None:
        """Its length of 125 microseconds must not be noted as nothing."""
        system.worker()
        pipeline = Pipeline.TRANSCRIPTION.value
        system.store.record_recording_time(pipeline, WAV, 1 / 8000, 2)
        # As polling makes them: the line through these starts below nothing
        for length, seconds in [(60, 2), (600, 40)] * MIN_RUNS:
            system.store.record_recording_time(pipeline, WAV, length, seconds)

        history = system.store.get_run_times([], [(pipeline, WAV)])

        assert all(run.audio_seconds > 0 for run in history.by_length[pipeline, WAV])
        assert system.estimate(system.recording(600)) == (40, 40)

    def test_a_run_of_unknown_length_only_says_that_the_service_works(
        self, system: System
    ) -> None:
        pipeline = Pipeline.TRANSCRIPTION.value
        system.store.record_pipeline_failure(pipeline)

        system.store.record_recording_time(pipeline, WAV, None, 4)

        history = system.store.get_run_times([], [(pipeline, WAV)])
        assert history.by_length[pipeline, WAV] == []
        assert not history.failing


class TestBatchStatusResponse:
    @pytest.fixture
    def get(self, system: System, monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
        monkeypatch.setattr(settings, "enqueue_enabled", True)
        with (
            patch.object(batch_api, "get_redis_store", return_value=system.store),
            patch.object(batch_api, "get_queue_client", return_value=system.client),
        ):
            yield (
                lambda batch: (
                    TestClient(app).get(f"/api/v1/batch/{batch.batch_id}").json()
                )
            )

    def test_says_how_long_is_left(self, system: System, get: object) -> None:
        system.worker()
        system.ran(10)

        body = get(system.upload(2))

        assert body["time_remaining"] == {"low_seconds": 20, "high_seconds": 20}

    def test_is_null_when_that_cannot_be_said(
        self, system: System, get: object
    ) -> None:
        body = get(system.upload())

        assert body["time_remaining"] is None

    def test_is_null_without_background_processing(
        self, system: System, get: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        system.worker()
        system.ran(10)
        batch = system.upload()
        monkeypatch.setattr(settings, "enqueue_enabled", False)

        assert get(batch)["time_remaining"] is None

    def test_a_finished_batch_costs_no_estimate(
        self, system: System, get: object
    ) -> None:
        batch = system.upload()
        job = system.jobs[batch.batch_id][0]
        system.store.update_job_status(job.job_id, status=JobStatus.COMPLETED.value)
        system.store.refresh_batch_progress(batch.batch_id)

        with patch.object(batch_api, "estimate_time_remaining") as estimate:
            assert get(batch)["time_remaining"] is None

        estimate.assert_not_called()
