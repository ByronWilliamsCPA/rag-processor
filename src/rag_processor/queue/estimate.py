"""Estimates how long an unfinished batch still needs.

What the estimate is based on:

* **How long recent runs took.** Each worker notes the duration of every
  successful run. A document is compared only with runs of the same pipeline and
  file type whose files were between half and twice its size.
* **For a recording, how long it lasts, never its size.** Its length is read from
  its headers at upload. Recent runs of its file type give the fixed part of a
  run and the time per second of audio (a line fitted through them). Where their
  lengths differ too little to tell the two apart, it is compared with runs of
  recordings half to twice as long, allowing for either. Beyond the lengths that
  recent runs show, the time may grow in proportion or not at all.
* **What is ahead.** The entries of the queues, and the job each worker is on.
* **Who does the work.** The workers that are alive, and the queues each takes
  from. An idle one that leaves jobs waiting and has gone silent is not counted.

The queues are then played forward: whoever is free next takes the first job of
its first queue that has one, until every file of the batch is done. This is done
once with the short end of each job's likely duration and once with the long end,
so the result is a range. It assumes that nothing further is uploaded.

No estimate is given, rather than a doubtful one, when any job that stands
between the batch and its end has no duration to go by. (A worker that takes from
no queue with files of the batch is not waited for, whatever it does.)

* fewer than `MIN_RUNS` recent runs of its pipeline and file type (for a
  document, of files of its size), or runs that differ too much to say;
* a recording whose length is not known, or one far longer or shorter than those
  that ran recently;
* the pipeline's last run failed for a reason other than the file;
* a running job has taken longer than such a job does;
* a file of the batch is in no queue and on no live worker (a lost or stalled
  worker), or more than `QUEUE_LOOKAHEAD` jobs may be ahead of it.

# #EDGE: Data integrity: size is all that is known about a document's content.
# One that takes far longer than others of its size is under-estimated until it
# has run past the usual time.
# #VERIFY: the estimate is then withdrawn (`OVERRUN_GRACE_SECONDS`);
# tests/unit/test_estimate.py.

# #ASSUME: External Resources: a transcription takes a fixed time plus time in
# proportion to the length of the audio, neither negative. What grows with the
# size of the file, such as sending it or taking the sound out of a video, is not
# seen; each file type has a history of its own.
# #VERIFY: tests/e2e/test_estimate.py, with a stand-in that takes time by the
# length of the audio. Not measured against the real Prepare-Audio.

# #ASSUME: Data integrity: about the queues only this is assumed. Each is first
# in, first out; a worker takes one job at a time, from the first of its queues
# that has one (the order in its registration); and `QueueClient.queue_lists`
# names every queue. Which pipeline or priority goes to which queue, and how many
# workers take from it, is read from Redis, so moving recordings and documents to
# queues of their own needs no change here.
# #VERIFY: tests/unit/test_estimate.py, and tests/e2e/test_estimate.py with RQ's
# own workers. Not true of RQ's round-robin or random workers.
"""

from __future__ import annotations

import bisect
import heapq
import itertools
import math
import statistics
import time
from dataclasses import dataclass
from functools import cached_property, lru_cache
from typing import TYPE_CHECKING

from redis.exceptions import RedisError
from rq.utils import utcparse
from rq.worker_registration import REDIS_WORKER_KEYS

from rag_processor.core.exceptions import ConfigurationError
from rag_processor.models.batch import TERMINAL_BATCH_STATUSES
from rag_processor.models.job import JobStatus, Pipeline
from rag_processor.queue.client import parse_run_id, run_id
from rag_processor.queue.jobs import seconds_running
from rag_processor.queue.redis_store import (
    JOB_KEY_PREFIX,
    RUN_TIMES_MAX_AGE_SECONDS,
    SIZE_FLOOR_BYTES,
    size_band,
)
from rag_processor.queue.roster import WORKER_ALIVE_SECONDS
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from rag_processor.models.batch import Batch
    from rag_processor.models.job import Job
    from rag_processor.queue.redis_store import (
        QueueSnapshot,
        RecordingRun,
        RedisStore,
        RunTime,
    )

logger = get_logger(__name__)

# Comparable recent runs needed before a duration is predicted.
MIN_RUNS = 5

# A run is comparable if its file is at most this many times larger or smaller.
SIZE_FACTOR = 2.0

# Comparable runs are too different to say anything if the long ones take more
# than this many times as long as the short ones, and more than the slack longer.
SPREAD_FACTOR = 2.0
SPREAD_SLACK_SECONDS = 2.0

# Two runs must be of recordings this many times longer than two others, and
# longer by this much, before the fixed part of a run is told from the time per
# second of audio. Closer lengths leave that to noise.
APART_FACTOR = 2.0
APART_SECONDS = 60.0

# Where it cannot be told, a run is comparable if its recording is at most this
# many times longer or shorter.
LENGTH_FACTOR = 2.0

# What a fitted line says is never taken to be less than this.
_LEAST_SECONDS = 0.001

# A running job this much past the long end of its range is not on course.
OVERRUN_GRACE_SECONDS = 5.0

# An idle worker takes a waiting job at once, and says it is there as it does.
# One that has done neither for this long is gone or stuck.
IDLE_GRACE_SECONDS = 5.0

# Most entries read from each queue, and most workers looked at, so that a
# status request costs the same however long the queues are.
QUEUE_LOOKAHEAD = 200
MAX_WORKERS = 100

_WORKER_FIELDS = (
    "state",
    "last_heartbeat",
    "queues",
    "current_job",
    "shutdown_requested_date",
)
_JOB_FIELDS = (
    "status",
    "trace_id",
    "routed_to",
    "file_type",
    "file_size_bytes",
    "duration_seconds",
)
_UNFINISHED = frozenset({JobStatus.QUEUED, JobStatus.PROCESSING})


@dataclass(frozen=True)
class TimeRange:
    """A stretch of time that is not known exactly.

    Attributes:
        low (float): Seconds if things go quickly.
        high (float): Seconds if they go slowly.
    """

    low: float
    high: float


_NOW = TimeRange(0.0, 0.0)


@dataclass(frozen=True)
class Slot:
    """A worker, as far as the estimate is concerned.

    Attributes:
        queues (tuple[str, ...]): Queues it takes from, the first one first.
        free_in (TimeRange): Until it can take its next job.
        takes_more (bool): False once it has been told to stop.
    """

    queues: tuple[str, ...]
    free_in: TimeRange
    takes_more: bool = True


@dataclass(frozen=True)
class Entry:
    """One job waiting in a queue.

    Attributes:
        duration (TimeRange | None): How long it will run, or None if unknown.
        wanted (bool): Whether it belongs to the batch being estimated.
    """

    duration: TimeRange | None
    wanted: bool = False


# Stands for the jobs of a queue beyond those read: any number, of unknown length
_UNREAD = Entry(None)


@dataclass(frozen=True)
class _Record:
    """What the estimate needs to know about a job."""

    status: str
    trace_id: str
    pipeline: str
    file_type: str
    size_bytes: int
    # Of a recording; None for other files and where it is not known.
    audio_seconds: float | None = None

    @property
    def is_recording(self) -> bool:
        """Whether its time goes by the length of its audio."""
        return self.pipeline == Pipeline.TRANSCRIPTION

    @property
    def run_lists(self) -> list[tuple[str, str, int]]:
        """Pipeline, type and size band of the lists that may hold runs like it."""
        size = max(self.size_bytes, SIZE_FLOOR_BYTES)
        first = size_band(int(size / SIZE_FACTOR))
        last = size_band(int(size * SIZE_FACTOR))
        return [
            (self.pipeline, self.file_type, band) for band in range(first, last + 1)
        ]


@dataclass(frozen=True)
class _Worker:
    """A live worker as registered with RQ."""

    queues: tuple[str, ...]
    # The run it is on, or None if it is idle.
    run: str | None
    takes_more: bool
    # Seconds since its last heartbeat.
    silent: float


def _deciles(values: Sequence[float]) -> tuple[float, float]:
    """Return the 10th and 90th percentile.

    Args:
        values (Sequence[float]): At least two values.

    Returns:
        tuple[float, float]: The two.
    """
    deciles = statistics.quantiles(values, n=10, method="inclusive")
    return deciles[0], deciles[-1]


def _if_telling(low: float, high: float) -> TimeRange | None:
    """Return a range, unless it is too wide to say anything.

    Args:
        low (float): Seconds if things go quickly.
        high (float): Seconds if they go slowly.

    Returns:
        TimeRange | None: The range, or None.
    """
    if high > SPREAD_FACTOR * low and high - low > SPREAD_SLACK_SECONDS:
        return None
    return TimeRange(low, high)


def predict(runs: Sequence[RunTime], size_bytes: int, now: float) -> TimeRange | None:
    """Say how long a document is likely to take, from runs of files like it.

    Args:
        runs (Sequence[RunTime]): Recent runs of the file's pipeline and type.
        size_bytes (int): Size of the file.
        now (float): Current time, by the clock of the Redis server.

    Returns:
        TimeRange | None: From the 10th to the 90th percentile of the comparable
            runs, or None if there are too few or they differ too much.
    """
    return _from_comparable(_comparable(runs, now), size_bytes)


def _comparable(runs: Sequence[RunTime], now: float) -> list[tuple[float, int]]:
    """Ready runs to be compared with files, once however many files there are.

    Args:
        runs (Sequence[RunTime]): Recent runs of one pipeline and file type.
        now (float): Current time, by the clock of the Redis server.

    Returns:
        list[tuple[float, int]]: Seconds, and size no less than the floor, of
            the runs that are not too old.
    """
    return [
        (run.seconds, max(run.size_bytes, SIZE_FLOOR_BYTES))
        for run in runs
        if now - run.finished_at <= RUN_TIMES_MAX_AGE_SECONDS
    ]


def _from_comparable(
    comparable: Sequence[tuple[float, int]], size_bytes: int
) -> TimeRange | None:
    """Say how long a document is likely to take, from runs readied for it.

    Args:
        comparable (Sequence[tuple[float, int]]): What `_comparable` returned.
        size_bytes (int): Size of the file.

    Returns:
        TimeRange | None: As `predict`.
    """
    size = max(size_bytes, SIZE_FLOOR_BYTES)
    least, most = size / SIZE_FACTOR, size * SIZE_FACTOR
    seconds = [took for took, of_size in comparable if least <= of_size <= most]
    if len(seconds) < MIN_RUNS:
        return None
    return _if_telling(*_deciles(seconds))


@dataclass(frozen=True)
class _Line:
    """A fixed part plus a time per second of audio."""

    fixed: float
    per_second: float

    def at(self, audio_seconds: float) -> float:
        """Return what the line says for a recording.

        Args:
            audio_seconds (float): Its length.

        Returns:
            float: Seconds of processing, more than none.
        """
        return max(self.fixed + self.per_second * audio_seconds, _LEAST_SECONDS)


def _apart(shorter: float, longer: float) -> bool:
    """Tell whether two lengths differ enough to say how time grows with length.

    Args:
        shorter (float): Seconds of audio.
        longer (float): Seconds of audio.

    Returns:
        bool: True if they do.
    """
    return longer >= APART_FACTOR * shorter and longer - shorter >= APART_SECONDS


@lru_cache(maxsize=32)
def _fit(runs: tuple[RecordingRun, ...]) -> _Line | None:
    """Fit a line to the times of recordings, if their lengths allow it.

    The slope is the median over pairs of runs of clearly different length (a
    Theil-Sen fit), so that a single odd run does not turn it. The pairs grow
    with the square of the runs, and the runs change only when one finishes, so
    the last few answers are kept.

    Args:
        runs (tuple[RecordingRun, ...]): At least four, shortest recording first.

    Returns:
        _Line | None: Neither part negative, or None unless two runs are of
            recordings clearly longer than two others.
    """
    if not _apart(runs[1].audio_seconds, runs[-2].audio_seconds):
        return None
    slopes = [
        (long.seconds - short.seconds) / (long.audio_seconds - short.audio_seconds)
        for short, long in itertools.combinations(runs, 2)
        if _apart(short.audio_seconds, long.audio_seconds)
    ]
    per_second = max(0.0, statistics.median(slopes))
    fixed = statistics.median(
        run.seconds - per_second * run.audio_seconds for run in runs
    )
    if fixed >= 0:
        return _Line(fixed, per_second)
    per_second = statistics.median(run.seconds / run.audio_seconds for run in runs)
    return _Line(0.0, per_second)


@dataclass(frozen=True)
class TranscriptionSpeed:
    """What recent runs say about how long recordings of one file type take.

    Attributes:
        runs (tuple[RecordingRun, ...]): The runs, shortest recording first.
        line (_Line | None): Fixed part and time per second of audio, or None if
            the runs cannot tell the two apart.
    """

    runs: tuple[RecordingRun, ...]
    line: _Line | None

    @classmethod
    def of(cls, runs: Sequence[RecordingRun], now: float) -> TranscriptionSpeed | None:
        """Learn from recent runs.

        Args:
            runs (Sequence[RecordingRun]): Runs of one pipeline and file type.
            now (float): Current time, by the clock of the Redis server.

        Returns:
            TranscriptionSpeed | None: None if there are too few.
        """
        recent = sorted(
            (run for run in runs if now - run.finished_at <= RUN_TIMES_MAX_AGE_SECONDS),
            key=lambda run: run.audio_seconds,
        )
        if len(recent) < MIN_RUNS:
            return None
        return cls(tuple(recent), _fit(tuple(recent)))

    @cached_property
    def _lengths(self) -> list[float]:
        """Length of the recording of each run, in their order."""
        return [run.audio_seconds for run in self.runs]

    def _near(self, audio_seconds: float) -> tuple[RecordingRun, ...]:
        """Return the runs of recordings half to twice as long as one.

        Found by their place, as the runs are in order of length and there may
        be many recordings to predict.

        Args:
            audio_seconds (float): Length of the recording.

        Returns:
            tuple[RecordingRun, ...]: Those runs, shortest recording first.
        """
        first = bisect.bisect_left(self._lengths, audio_seconds / LENGTH_FACTOR)
        past = bisect.bisect_right(self._lengths, audio_seconds * LENGTH_FACTOR)
        return self.runs[first:past]

    def _strays(self, line: _Line, audio_seconds: float) -> tuple[float, float]:
        """Say how far recent runs of recordings like this one lie off the line.

        # #ASSUME: Data Integrity: what short runs stray by, mostly the moment
        # at which the worker asks, says little about long ones, and the reverse.
        # #VERIFY: tests/unit/test_estimate.py.

        Args:
            line (_Line): The fitted line.
            audio_seconds (float): Length of the recording.

        Returns:
            tuple[float, float]: Factors below and above (10th and 90th
                percentile) of the runs half to twice as long, or of the
                `MIN_RUNS` nearest in length if those are too few.
        """
        near: Sequence[RecordingRun] = self._near(audio_seconds)
        if len(near) < MIN_RUNS:
            near = sorted(
                self.runs,
                key=lambda run: abs(math.log(run.audio_seconds / audio_seconds)),
            )[:MIN_RUNS]
        return _deciles([run.seconds / line.at(run.audio_seconds) for run in near])

    def predict(self, audio_seconds: float) -> TimeRange | None:
        """Say how long the transcription of a recording is likely to take.

        With a line, it is trusted only between the second shortest and second
        longest recording that ran, so that two runs back it at either end.
        Beyond them, and between comparable runs without a line, the time may
        grow in proportion to the length or not at all.

        Args:
            audio_seconds (float): Length of the recording.

        Returns:
            TimeRange | None: The range, or None if it would not tell anything or
                too little is known about recordings of this length.
        """
        if self.line is None:
            near = self._near(audio_seconds)
            if len(near) < MIN_RUNS:
                return None
            scales = [audio_seconds / run.audio_seconds for run in near]
            pairs = list(zip(near, scales, strict=True))
            low = _deciles([run.seconds * min(1.0, by) for run, by in pairs])[0]
            high = _deciles([run.seconds * max(1.0, by) for run, by in pairs])[1]
            return _if_telling(low, high)
        shortest, longest = self.runs[1].audio_seconds, self.runs[-2].audio_seconds
        backed = min(max(audio_seconds, shortest), longest)
        stretch = audio_seconds / backed
        typical = self.line.at(backed)
        below, above = self._strays(self.line, backed)
        return _if_telling(
            typical * min(1.0, stretch) * below, typical * max(1.0, stretch) * above
        )


def _next_queue(
    names: Sequence[str],
    queues: Mapping[str, Sequence[Entry]],
    taken: Mapping[str, int],
) -> str | None:
    """Name the queue a worker takes from next.

    Args:
        names (Sequence[str]): The worker's queues, in the order it looks.
        queues (Mapping[str, Sequence[Entry]]): Entries of each queue, in order.
        taken (Mapping[str, int]): How many entries of each queue are gone.

    Returns:
        str | None: The first with an entry left, or None.
    """
    for name in names:
        if name in taken and taken[name] < len(queues[name]):
            return name
    return None


def _finish(
    slots: Sequence[Slot],
    queues: Mapping[str, Sequence[Entry]],
    wanted: int,
    pick: Callable[[TimeRange], float],
) -> float | None:
    """Play the queues forward until the wanted entries are done.

    Args:
        slots (Sequence[Slot]): The workers.
        queues (Mapping[str, Sequence[Entry]]): Entries of each queue, in order.
        wanted (int): Number of wanted entries in the queues.
        pick (Callable[[TimeRange], float]): Which end of each range to use.

    Returns:
        float | None: Seconds until the last wanted entry is done, 0 if there are
            none, or None if work of unknown length or no worker is in the way.
    """
    # Queues with wanted entries: only their workers have to come free again
    needed = {name for name, held in queues.items() if any(e.wanted for e in held)}
    # By the time each is free; of two free at once, the one with fewer queues
    free = [
        (pick(slot.free_in), len(slot.queues), number)
        for number, slot in enumerate(slots)
        if slot.takes_more
    ]
    heapq.heapify(free)
    taken = dict.fromkeys(queues, 0)
    last = 0.0
    while wanted:
        if not free:
            return None
        at, breadth, number = heapq.heappop(free)
        name = _next_queue(slots[number].queues, queues, taken)
        # A worker whose queues are empty stays out: nothing else is coming
        if name is None:
            continue
        entry = queues[name][taken[name]]
        if entry.duration is None:
            if needed.intersection(slots[number].queues):
                return None
            # Busy for who knows how long, with work that is not in the way
            if entry is not _UNREAD:
                taken[name] += 1
            continue
        taken[name] += 1
        done = at + pick(entry.duration)
        if entry.wanted:
            wanted -= 1
            last = max(last, done)
        heapq.heappush(free, (done, breadth, number))
    return last


def finish_range(
    slots: Sequence[Slot],
    queues: Mapping[str, Sequence[Entry]],
    running: Sequence[TimeRange] = (),
) -> TimeRange | None:
    """Say when the wanted work is done.

    Args:
        slots (Sequence[Slot]): The workers.
        queues (Mapping[str, Sequence[Entry]]): Entries of each queue, in order.
        running (Sequence[TimeRange]): What is left of the wanted jobs that are
            running.

    Returns:
        TimeRange | None: Seconds from now, or None if it cannot be said.
    """
    wanted = sum(entry.wanted for entries in queues.values() for entry in entries)
    low = _finish(slots, queues, wanted, lambda span: span.low)
    high = _finish(slots, queues, wanted, lambda span: span.high)
    if low is None or high is None:
        return None
    low = max([low, *(left.low for left in running)])
    high = max([high, *(left.high for left in running)])
    # A quicker job can change who takes what, and so come out later
    return TimeRange(min(low, high), max(low, high))


def estimate_time_remaining(
    batch: Batch,
    jobs: Sequence[Job],
    store: RedisStore,
    queue_lists: Mapping[str, tuple[str, str]],
) -> TimeRange | None:
    """Estimate how long a batch still needs, if that can be said honestly.

    Takes four round trips to Redis at most, whatever the size of the batch or
    the length of the queues. A Redis or configuration error gives no estimate
    instead of failing the status request.

    Args:
        batch (Batch): The batch.
        jobs (Sequence[Job]): Its jobs, as just read.
        store (RedisStore): Redis store.
        queue_lists (Mapping[str, tuple[str, str]]): By queue name, the list of
            jobs being taken and the queue itself (`QueueClient.queue_lists`).

    Returns:
        TimeRange | None: Seconds from now until the last file is done, or None
            if nothing is left to do or no estimate can be given.
    """
    if batch.status in TERMINAL_BATCH_STATUSES:
        return None
    mine = {
        run_id(job.job_id, job.trace_id): job
        for job in jobs
        if job.status in _UNFINISHED
    }
    if not mine or len(mine) > QUEUE_LOOKAHEAD:
        return None
    try:
        return _estimate(mine, jobs, store, queue_lists)
    except (
        RedisError,
        ConfigurationError,
        ArithmeticError,
        ValueError,
        KeyError,
    ) as exc:
        logger.warning(
            "Could not estimate the time a batch needs",
            batch_id=str(batch.batch_id),
            error=str(exc),
        )
        return None


def _live_workers(rows: Sequence[Sequence[str | None]]) -> list[_Worker]:
    """Read the workers that are there to take jobs.

    Args:
        rows (Sequence[Sequence[str | None]]): `_WORKER_FIELDS` of each worker.

    Returns:
        list[_Worker]: Those heard from lately and not suspended.
    """
    # #ASSUME: Timing: RQ stamps heartbeats with the worker's own clock.
    # #VERIFY: the operations guide requires NTP. A worker far behind reads as
    # gone, which gives no estimate rather than a wrong one.
    now = time.time()
    workers: list[_Worker] = []
    for state, heartbeat, queues, current, stopping in rows:
        if not heartbeat or not queues or state == "suspended":
            continue
        silent = now - utcparse(heartbeat).timestamp()
        if silent > WORKER_ALIVE_SECONDS:
            continue
        workers.append(
            _Worker(
                tuple(queues.split(",")),
                # RQ keeps the name of the last job while the worker is idle
                current if state == "busy" else None,
                not stopping,
                silent,
            )
        )
    return workers


def _records(
    job_ids: Sequence[str], store: RedisStore, jobs: Sequence[Job]
) -> dict[str, _Record]:
    """Read what is needed about the jobs, the batch's own without asking again.

    Args:
        job_ids (Sequence[str]): Jobs in the queues and on the workers.
        store (RedisStore): Redis store.
        jobs (Sequence[Job]): The batch's jobs.

    Returns:
        dict[str, _Record]: By job ID, without those that have no record.
    """
    records = {
        str(job.job_id): _Record(
            job.status.value,
            str(job.trace_id),
            job.routed_to.value,
            job.file_type,
            job.file_size_bytes,
            job.duration_seconds,
        )
        for job in jobs
    }
    others = sorted(set(job_ids) - records.keys())
    rows = store.get_hash_fields(
        [f"{JOB_KEY_PREFIX}{job_id}" for job_id in others], _JOB_FIELDS
    )
    for job_id, (status, trace_id, pipeline, file_type, size, length) in zip(
        others, rows, strict=True
    ):
        if status and pipeline and file_type and size:
            records[job_id] = _Record(
                status,
                trace_id or job_id,
                pipeline,
                file_type,
                int(size),
                # Absent on jobs written before this field existed.
                float(length) if length else None,
            )
    return records


def _left_to_run(
    run: str,
    records: Mapping[str, _Record],
    durations: Mapping[str, TimeRange],
    snapshot: QueueSnapshot,
) -> TimeRange | None:
    """Say how much longer a worker is busy with a run.

    Args:
        run (str): The run the worker is on.
        records (Mapping[str, _Record]): Job records by ID.
        durations (Mapping[str, TimeRange]): Predicted duration by job ID.
        snapshot (QueueSnapshot): For the deadlines and the time.

    Returns:
        TimeRange | None: Seconds left, or None if it cannot be said.
    """
    job_id, trace_id = parse_run_id(run)
    record = records.get(job_id)
    if record is None:
        return None
    if record.status not in _UNFINISHED or trace_id not in (None, record.trace_id):
        return _NOW  # Done, and the worker about to say so
    duration = durations.get(job_id)
    # A queued one was taken off its queue and is about to be claimed
    if duration is None or record.status == JobStatus.QUEUED:
        return duration
    deadline = snapshot.deadlines.get(job_id)
    if deadline is None:
        return None
    elapsed = seconds_running(Pipeline(record.pipeline), deadline, snapshot.now)
    # #EDGE: Timing: a job that is late gives no clue when it will end, and often
    # means that the service is stuck or retrying. #VERIFY: say nothing.
    if elapsed > duration.high + OVERRUN_GRACE_SECONDS:
        return None
    return TimeRange(
        max(0.0, duration.low - elapsed), max(0.0, duration.high - elapsed)
    )


def _queue_entry(
    run: str,
    records: Mapping[str, _Record],
    durations: Mapping[str, TimeRange],
    mine: Mapping[str, Job],
) -> Entry:
    """Describe one queued run.

    Args:
        run (str): The run.
        records (Mapping[str, _Record]): Job records by ID.
        durations (Mapping[str, TimeRange]): Predicted duration by job ID.
        mine (Mapping[str, Job]): The batch's unfinished jobs, by run.

    Returns:
        Entry: Its likely duration, and whether it belongs to the batch.
    """
    job_id, trace_id = parse_run_id(run)
    record = records.get(job_id)
    if record is None:
        return Entry(None, run in mine)
    # A worker drops an earlier run, or one that was given up, at once
    if record.status != JobStatus.QUEUED or trace_id not in (None, record.trace_id):
        return Entry(_NOW, run in mine)
    return Entry(durations.get(job_id), run in mine)


def _durations(
    records: Mapping[str, _Record], store: RedisStore, now: float
) -> dict[str, TimeRange]:
    """Predict how long each unfinished job runs, where that can be said.

    Args:
        records (Mapping[str, _Record]): Job records by ID.
        store (RedisStore): Redis store.
        now (float): Current time, from the Redis server.

    Returns:
        dict[str, TimeRange]: By job ID. A job that is missing has no duration
            to go by.
    """
    documents: dict[str, _Record] = {}
    recordings: dict[str, tuple[tuple[str, str], float]] = {}
    for job_id, record in records.items():
        if record.status not in _UNFINISHED:
            continue
        if not record.is_recording:
            documents[job_id] = record
        # A recording of unknown length is left out: no time is known for it
        elif record.audio_seconds is not None:
            kind = (record.pipeline, record.file_type)
            recordings[job_id] = kind, record.audio_seconds
    lists = {job_id: tuple(record.run_lists) for job_id, record in documents.items()}
    history = store.get_run_times(
        sorted({key for keys in lists.values() for key in keys}),
        sorted({kind for kind, _ in recordings.values()}),
    )
    # #ASSUME: Timing: every status request of an unfinished batch does this for
    # every job that waits, in a thread that competes with uploads for the CPU.
    # #VERIFY: what does not depend on the file is done once for each kind.
    comparable = {
        keys: _comparable([run for key in keys for run in history.by_size[key]], now)
        for keys in set(lists.values())
    }
    predicted = {
        job_id: _from_comparable(comparable[keys], documents[job_id].size_bytes)
        for job_id, keys in lists.items()
    }
    # Learnt once for each kind, however many recordings wait
    speeds = {
        kind: TranscriptionSpeed.of(runs, now)
        for kind, runs in history.by_length.items()
    }
    for job_id, (kind, audio_seconds) in recordings.items():
        speed = speeds[kind]
        predicted[job_id] = speed.predict(audio_seconds) if speed else None
    return {
        job_id: span
        for job_id, span in predicted.items()
        if span is not None and records[job_id].pipeline not in history.failing
    }


def _queues(
    snapshot: QueueSnapshot,
    records: Mapping[str, _Record],
    durations: Mapping[str, TimeRange],
    mine: Mapping[str, Job],
) -> dict[str, list[Entry]]:
    """Describe the queues, in the order their jobs will be taken.

    Args:
        snapshot (QueueSnapshot): What the queues held.
        records (Mapping[str, _Record]): Job records by ID.
        durations (Mapping[str, TimeRange]): Predicted duration by job ID.
        mine (Mapping[str, Job]): The batch's unfinished jobs, by run.

    Returns:
        dict[str, list[Entry]]: By queue name.
    """
    queues: dict[str, list[Entry]] = {}
    for name, waiting in snapshot.waiting.items():
        queues[name] = [
            _queue_entry(run, records, durations, mine)
            for run in (*snapshot.taking[name], *waiting)
        ]
        # There may be more than was read: unknown work, to whoever gets there
        if len(waiting) >= QUEUE_LOOKAHEAD:
            queues[name].append(_UNREAD)
    return queues


def _presumed_gone(worker: _Worker, snapshot: QueueSnapshot) -> bool:
    """Say whether a worker is silent and idle beside work it should have taken.

    Args:
        worker (_Worker): The worker.
        snapshot (QueueSnapshot): For the queues.

    Returns:
        bool: True if it is not to be counted on.
    """
    # #ASSUME: Timing: an idle RQ worker blocks on its queues (BLPOP, or
    # BLMOVE for a single one), so no job stays waiting beside a working one.
    # A killed idle worker would else count for WORKER_ALIVE_SECONDS.
    # #VERIFY: tests/unit/test_estimate.py.
    return (
        worker.run is None
        and worker.silent > IDLE_GRACE_SECONDS
        and any(snapshot.waiting.get(name) for name in worker.queues)
    )


def _free_in(
    worker: _Worker,
    records: Mapping[str, _Record],
    durations: Mapping[str, TimeRange],
    snapshot: QueueSnapshot,
) -> TimeRange | None:
    """Say how long until a worker is free.

    Args:
        worker (_Worker): The worker.
        records (Mapping[str, _Record]): Job records by ID.
        durations (Mapping[str, TimeRange]): Predicted duration by job ID.
        snapshot (QueueSnapshot): For the deadlines and the time.

    Returns:
        TimeRange | None: Seconds, or None if it cannot be said.
    """
    if worker.run is None:
        return _NOW
    return _left_to_run(worker.run, records, durations, snapshot)


def _slots(
    workers: Sequence[_Worker],
    records: Mapping[str, _Record],
    durations: Mapping[str, TimeRange],
    snapshot: QueueSnapshot,
    mine: Mapping[str, Job],
) -> tuple[list[Slot], list[TimeRange]] | None:
    """Say when each worker is free, and what is left of the batch's running jobs.

    Args:
        workers (Sequence[_Worker]): The live workers.
        records (Mapping[str, _Record]): Job records by ID.
        durations (Mapping[str, TimeRange]): Predicted duration by job ID.
        snapshot (QueueSnapshot): For the queues, deadlines and time.
        mine (Mapping[str, Job]): The batch's unfinished jobs, by run.

    Returns:
        tuple[list[Slot], list[TimeRange]] | None: The workers and the batch's
            running jobs, or None if work of unknown length is in the way.
    """
    # Queues that hold files of the batch: whoever serves them matters
    holding = {
        name for name, waiting in snapshot.waiting.items() if mine.keys() & set(waiting)
    }
    slots: list[Slot] = []
    running: list[TimeRange] = []
    for worker in workers:
        if _presumed_gone(worker, snapshot):
            continue
        serves_batch = bool(holding.intersection(worker.queues))
        left = _free_in(worker, records, durations, snapshot)
        if worker.run in mine:
            if left is None:
                return None
            running.append(left)
        # Work of unknown length, or queues we were not told about, ahead of ours
        unknown = left is None or set(worker.queues) - snapshot.waiting.keys()
        if serves_batch and unknown:
            return None
        if left is not None:
            slots.append(Slot(worker.queues, left, worker.takes_more))
    return slots, running


def _estimate(
    mine: Mapping[str, Job],
    jobs: Sequence[Job],
    store: RedisStore,
    queue_lists: Mapping[str, tuple[str, str]],
) -> TimeRange | None:
    """Gather the state of the queues and workers, and play it forward.

    Args:
        mine (Mapping[str, Job]): The batch's unfinished jobs, by run.
        jobs (Sequence[Job]): All of its jobs.
        store (RedisStore): Redis store.
        queue_lists (Mapping[str, tuple[str, str]]): See
            `estimate_time_remaining`.

    Returns:
        TimeRange | None: Seconds left, or None.
    """
    snapshot = store.get_queue_snapshot(queue_lists, REDIS_WORKER_KEYS, QUEUE_LOOKAHEAD)
    # #EDGE: Concurrency: one of ours that is being taken is on a worker within
    # milliseconds, or was lost with it. #VERIFY: no estimate for that moment.
    taking = {run for runs in snapshot.taking.values() for run in runs}
    if len(snapshot.workers) > MAX_WORKERS or mine.keys() & taking:
        return None
    workers = _live_workers(store.get_hash_fields(snapshot.workers, _WORKER_FIELDS))
    on_worker = {worker.run for worker in workers if worker.run}
    queued = {run for runs in snapshot.waiting.values() for run in runs}
    # #CRITICAL: Data integrity: a file of the batch that no live worker is on and
    # no queue holds will not finish by itself (lost worker, or beyond what was
    # read). Leaving it out would estimate the others only and read as the batch.
    # #VERIFY: every unfinished file must be found, or there is no estimate.
    if any(
        run not in on_worker
        and (job.status is JobStatus.PROCESSING or run not in queued)
        for run, job in mine.items()
    ):
        return None

    listed = queued | taking | on_worker
    records = _records([parse_run_id(run)[0] for run in listed], store, jobs)
    durations = _durations(records, store, snapshot.now)
    slots = _slots(workers, records, durations, snapshot, mine)
    if slots is None:
        return None
    return finish_range(slots[0], _queues(snapshot, records, durations, mine), slots[1])


def rounded(estimate: TimeRange) -> tuple[int, int]:
    """Widen a range to whole seconds.

    Args:
        estimate (TimeRange): The range.

    Returns:
        tuple[int, int]: Low end rounded down, high end rounded up.
    """
    return math.floor(estimate.low), math.ceil(estimate.high)
