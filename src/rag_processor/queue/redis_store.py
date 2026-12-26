"""Redis data store for batches and jobs.

Provides Redis-based storage for batch and job metadata.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import UUID, uuid4

import redis

from rag_processor.core.config import settings
from rag_processor.core.redis import get_redis_client
from rag_processor.models.batch import TERMINAL_BATCH_STATUSES, Batch, BatchStatus
from rag_processor.models.job import (
    TERMINAL_JOB_STATUSES,
    Job,
    JobAttempt,
    JobStatus,
    add_attempt,
)
from rag_processor.queue.client import parse_run_id, run_id
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Collection,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )

    # redis-py's hset() takes Mapping[FieldT, EncodableT], a Mapping keyed by
    # a Union type. Mapping's key parameter is invariant, so a plain
    # dict[str, str] is not directly assignable; cast() below tells the
    # checker the runtime-correct, upstream-defined type instead of
    # suppressing the check.
    from redis.client import Pipeline
    from redis.typing import EncodableT, FieldT

    from rag_processor.queue.client import HoldingKeys

UTC = timezone.utc  # noqa: UP017

_T = TypeVar("_T")

logger = get_logger(__name__)

# Redis key prefixes
BATCH_KEY_PREFIX = "batch:"
JOB_KEY_PREFIX = "job:"
BATCH_JOBS_KEY_PREFIX = "batch_jobs:"

# Sorted set of running job IDs, scored by the time (epoch seconds) after which
# the job can no longer be running. Lets the sweeper find jobs whose worker died.
ACTIVE_JOBS_KEY = "jobs:active"

# Sorted set of the runs (`client.run_id`) that were put on a queue and that no
# worker has claimed yet. The score is the time a run was first seen to be
# missing from the queue, or 0 while it has not been. Lets the sweeper find jobs
# that were lost before they started. It names runs, not jobs, so that a job
# queued by a release that does not keep this set is never judged by it.
WAITING_JOBS_KEY = "jobs:waiting"

# Sorted set of one user's batch IDs, scored by creation time.
USER_BATCHES_KEY_PREFIX = "user_batches:"

# How long recent runs took, for the time estimate (`queue/estimate.py`), newest
# first: for documents one list per pipeline, file type and size band; for
# recordings one per pipeline, file type and band of audio length. And one key per
# pipeline whose last run failed for a reason that was not the file's. None of
# this belongs to a batch; all of it expires by itself.
RUN_TIMES_KEY_PREFIX = "eta:runs:"
RECORDING_TIMES_KEY_PREFIX = "eta:audio:"
FAILING_KEY_PREFIX = "eta:failing:"
RUN_TIMES_KEPT = 20
RECORDING_TIMES_KEPT = 10
RUN_TIMES_MAX_AGE_SECONDS = 7 * 24 * 3600
# Files below this count as this large: their size hardly matters.
SIZE_FLOOR_BYTES = 100_000
# Recordings up to twice this long share a band, and the last band takes all that
# is longer than its start (over 8 hours, twice the limit as shipped).
LENGTH_BAND_SECONDS = 30
LENGTH_BANDS = 11
# Shorter recordings are noted as this long: entries keep three decimals.
_LEAST_AUDIO_SECONDS = 0.001

# Set of file folders whose work was seen finished. It never expires: it is what
# allows a folder to be deleted once its records are gone.
FINISHED_FOLDERS_KEY = "files:finished"

# Most records that are read in one round trip by a scan of all of them.
SCAN_CHUNK_SIZE = 500

# Recounts a batch inside Redis, so that nothing can change between reading the
# jobs and storing the counts, and writes to the batch cannot make a recount start
# over. These are the only rules for a batch's status.
#
# KEYS: the batch, its job list, anything else kept about it, then one key per
# job (see `_batch_keys`). ARGV: number of job keys, retention in seconds (empty
# to keep for good), time of the recount.
# Returns nil if there is no such batch, "changed" if the job list is not the
# size the caller saw, and else: status, previous status, completed, failed, total.
_RECOUNT_SCRIPT = """
local batch = redis.call('HMGET', KEYS[1], 'status', 'total_files')
if not batch[1] then return false end
local jobs = tonumber(ARGV[1])
if redis.call('SCARD', KEYS[2]) ~= jobs then return 'changed' end

local known, completed, failed, processing, warned = 0, 0, 0, 0, 0
for i = #KEYS - jobs + 1, #KEYS do
    local job = redis.call('HMGET', KEYS[i], 'status', 'warnings')
    if job[1] then
        known = known + 1
        if job[1] == 'completed' then completed = completed + 1
        elseif job[1] == 'failed' then failed = failed + 1
        elseif job[1] == 'processing' then processing = processing + 1
        end
    end
    if job[2] and job[2] ~= '' then warned = warned + 1 end
end
-- A file whose record is gone did not come through. Counted as failed, so the
-- batch cannot read "completed" without it.
local total = math.max(tonumber(batch[2]) or 0, known)
failed = failed + total - known

local status = 'queued'
if total > 0 and completed + failed == total then
    if failed == 0 then status = 'completed'
    elseif completed == 0 then status = 'failed'
    else status = 'partial'
    end
elseif processing > 0 or completed > 0 or failed > 0 then
    status = 'processing'
end

-- The first write, and the only one that Redis can refuse (out of memory): a
-- script that fails is not rolled back, so nothing may come before it.
redis.call('HSET', KEYS[1], 'status', status, 'completed_files', completed,
    'failed_files', failed, 'warning_files', warned, 'updated_at', ARGV[3])
if ARGV[2] ~= '' then
    for _, key in ipairs(KEYS) do redis.call('EXPIRE', key, ARGV[2]) end
end
return {status, batch[1], completed, failed, total}
"""


# Drops a job's deadline unless the job has moved on to a later run. A script,
# because Redis out of memory refuses a transaction, but still runs a ZREM.
#
# KEYS: the job, the deadlines. ARGV: job ID, the run that stopped.
# One command for any number of hashes. A pipeline with an HMGET for each costs
# the gateway several times more to send and to parse, on every status request
# of an unfinished batch, for every job that waits.
_HASH_FIELDS_SCRIPT = """
local rows = {}
for i, key in ipairs(KEYS) do
    rows[i] = redis.call('HMGET', key, unpack(ARGV))
end
return rows
"""

_CLEAR_DEADLINE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    local run = redis.call('HGET', KEYS[1], 'trace_id')
    -- Jobs written before runs had a trace ID used their own
    if not run or run == '' then run = ARGV[1] end
    if run ~= ARGV[2] then return 0 end
end
return redis.call('ZREM', KEYS[2], ARGV[1])
"""


def batch_events_key(batch_id: UUID | str) -> str:
    """Build the key of a batch's replayable event history.

    Args:
        batch_id (UUID | str): Batch identifier.

    Returns:
        str: Redis list key (written by `websocket.events.publish_event`).
    """
    return f"{BATCH_KEY_PREFIX}{batch_id}:event_history"


def batch_sequence_key(batch_id: UUID | str) -> str:
    """Build the key of the counter that numbers a batch's events.

    Args:
        batch_id (UUID | str): Batch identifier.

    Returns:
        str: Redis string key (written by `websocket.events.publish_event`).
    """
    return f"{BATCH_KEY_PREFIX}{batch_id}:event_sequence"


@dataclass(frozen=True)
class WaitingRun:
    """What Redis knows at one moment about a run that should be waiting.

    Attributes:
        status (str | None): Stored status of the job, or None if it is gone.
        missing_since (float): When the run was first seen to be missing from the
            queue, or 0.
        held (bool): Whether the queue has the run: waiting, running, scheduled
            or deferred.
    """

    status: str | None
    missing_since: float
    held: bool


def size_band(size_bytes: int) -> int:
    """Name the range of file sizes that run times are kept for together.

    Each band is twice as wide as the one before. Keeping them apart means that
    many small files do not push out what is known about large ones.

    Args:
        size_bytes (int): Size of the file.

    Returns:
        int: 0 up to twice `SIZE_FLOOR_BYTES`, one more for each doubling.
    """
    size = max(size_bytes, SIZE_FLOOR_BYTES)
    return (size // SIZE_FLOOR_BYTES).bit_length() - 1


def length_band(audio_seconds: float) -> int:
    """Name the range of audio lengths that run times are kept for together.

    As `size_band`, for recordings: many short ones do not push out what is known
    about long ones, which tells the fixed part of a run from the part that grows
    with its length.

    Args:
        audio_seconds (float): Length of the recording.

    Returns:
        int: From 0 for under a minute up to `LENGTH_BANDS - 1`.
    """
    length = int(max(audio_seconds, LENGTH_BAND_SECONDS))
    return min((length // LENGTH_BAND_SECONDS).bit_length(), LENGTH_BANDS) - 1


def _strings(reply: object) -> list[str]:
    """Type a reply that is a list of strings; the client decodes responses.

    Args:
        reply (object): The list, as Redis returned it.

    Returns:
        list[str]: The same list.
    """
    return cast("list[str]", reply)


def _entries(reply: object) -> list[list[str]]:
    """Split the entries of a list of run times into their fields.

    Args:
        reply (object): The list, as Redis returned it.

    Returns:
        list[list[str]]: Seconds, size or length, and time of each entry.
    """
    return [entry.split(":") for entry in _strings(reply)]


@dataclass(frozen=True)
class RunTime:
    """How long one successful run took.

    Attributes:
        seconds (float): From the start of the pipeline to the stored result.
        size_bytes (int): Size of the file.
        finished_at (float): Epoch seconds, by the clock of the Redis server.
    """

    seconds: float
    size_bytes: int
    finished_at: float


@dataclass(frozen=True)
class RecordingRun:
    """How long one successful transcription took.

    Attributes:
        seconds (float): From the start of the pipeline to the stored result.
        audio_seconds (float): Length of the recording.
        finished_at (float): Epoch seconds, by the clock of the Redis server.
    """

    seconds: float
    audio_seconds: float
    finished_at: float


@dataclass(frozen=True)
class RunHistory:
    """Recent run times, as far as they were asked for.

    Attributes:
        by_size (dict[tuple[str, str, int], list[RunTime]]): By pipeline, MIME
            type and size band.
        by_length (dict[tuple[str, str], list[RecordingRun]]): By pipeline and
            MIME type, the runs of recordings of every length.
        failing (set[str]): Pipelines whose last run failed for a reason that was
            not the file's.
    """

    by_size: dict[tuple[str, str, int], list[RunTime]]
    by_length: dict[tuple[str, str], list[RecordingRun]]
    failing: set[str]


@dataclass(frozen=True)
class QueueSnapshot:
    """What the queues, the running jobs and the worker registry held at a moment.

    Attributes:
        now (float): Time of the Redis server, in epoch seconds.
        workers (list[str]): Keys of the registered workers.
        taking (dict[str, list[str]]): By queue, entries a worker is taking.
        waiting (dict[str, list[str]]): By queue, its first entries, in order.
        deadlines (dict[str, float]): By job ID, when a running job must be done.
    """

    now: float
    workers: list[str]
    taking: dict[str, list[str]]
    waiting: dict[str, list[str]]
    deadlines: dict[str, float]


@dataclass(frozen=True)
class RecordedFolders:
    """File folders that the live batch and job records refer to.

    Attributes:
        referenced (frozenset[str]): Every folder a record refers to.
        finished (frozenset[str]): Those whose work has ended.
        unfinished (frozenset[str]): Those with work still waiting or running.
    """

    referenced: frozenset[str]
    finished: frozenset[str]
    unfinished: frozenset[str]


class _FolderTally:
    """Adds up what batch and job records say about their folders."""

    def __init__(self) -> None:
        self._finished: set[str] = set()
        self._unfinished: set[str] = set()
        self._referenced: set[str] = set()
        self._file_counts: dict[str, int] = {}  # Of batches that say they are done
        # By ID: a scan may list the same record twice
        self._ended_jobs: defaultdict[str, set[str]] = defaultdict(set)

    def add_batch(self, batch_id: str, status: str | None, total: str | None) -> None:
        """Take one batch record into account.

        Args:
            batch_id (str): Batch identifier, and name of its upload folder.
            status (str | None): Stored batch status.
            total (str | None): Stored number of files.
        """
        self._referenced.add(batch_id)
        if status in TERMINAL_BATCH_STATUSES:
            self._file_counts[batch_id] = int(total or 0)
        else:
            self._unfinished.add(batch_id)

    def add_job(
        self,
        job_id: str,
        status: str | None,
        batch_id: str | None,
        trace_id: str | None,
        result_path: str | None,
    ) -> None:
        """Take one job record into account.

        Args:
            job_id (str): Job identifier.
            status (str | None): Stored job status.
            batch_id (str | None): Batch of the job.
            trace_id (str | None): Identifier of its run, which names the results.
            result_path (str | None): Folder that holds the results.
        """
        results = {trace_id or job_id}
        if result_path:
            results.add(result_path.split("/", 1)[0])
        uploads = {batch_id} if batch_id else set[str]()
        self._referenced |= results | uploads
        if status in TERMINAL_JOB_STATUSES:
            self._finished |= results
            if batch_id:
                self._ended_jobs[batch_id].add(job_id)
        else:
            self._unfinished |= results | uploads

    def result(self) -> RecordedFolders:
        """Draw the conclusion, after every record has been added.

        Returns:
            RecordedFolders: Which folders are referred to, and in what state.
        """
        # #CRITICAL: Data integrity: a finished mark lets the uploads be deleted.
        # #VERIFY: give it only when no job of the batch is unaccounted for.
        complete = {
            batch_id
            for batch_id, total in self._file_counts.items()
            if total and len(self._ended_jobs.get(batch_id, ())) >= total
        }
        return RecordedFolders(
            referenced=frozenset(self._referenced),
            finished=frozenset((self._finished | complete) - self._unfinished),
            unfinished=frozenset(self._unfinished),
        )


@dataclass(frozen=True)
class BatchProgress:
    """Outcome of recounting a batch.

    Attributes:
        status (BatchStatus): Status after the recount.
        previous_status (BatchStatus): Status before the recount.
        completed (int): Completed jobs.
        failed (int): Failed jobs.
        total (int): Jobs in the batch.
    """

    status: BatchStatus
    previous_status: BatchStatus
    completed: int
    failed: int
    total: int

    @property
    def just_finished(self) -> bool:
        """Whether this recount is the one that finished the batch.

        Returns:
            bool: True for exactly one caller per time the batch finishes.
        """
        return (
            self.status in TERMINAL_BATCH_STATUSES
            and self.previous_status not in TERMINAL_BATCH_STATUSES
        )


def _hget_optional(client: Any, key: str, field: str) -> str | None:
    """Read one hash field that may be missing.

    Args:
        client (Any): Redis client, or a pipeline that is watching the key.
        key (str): Hash to read.
        field (str): Field name.

    Returns:
        str | None: The value, or None if the hash or field does not exist.
    """
    return cast("str | None", client.hget(key, field))


def _may_update(
    current: str | None,
    run: str,
    expected_status: Collection[JobStatus] | None,
    expected_trace_id: UUID | None,
) -> bool:
    """Say whether a job is still as a status write expects it.

    Args:
        current (str | None): The stored status, or None if the job is gone.
        run (str): The trace ID of the job's current run.
        expected_status (Collection[JobStatus] | None): States it may be in, or
            None for any.
        expected_trace_id (UUID | None): The run it must still be at, or None
            for any.

    Returns:
        bool: True if the write may go ahead.
    """
    if current is None:
        return False
    if expected_status is not None and JobStatus(current) not in expected_status:
        return False
    return expected_trace_id is None or run == str(expected_trace_id)


class RedisStore:
    """Redis-based storage for batches and jobs.

    Stores batch and job metadata in Redis hashes for fast lookup.

    Args:
        redis_client (redis.Redis | None): Optional Redis client. If not provided,
            creates one from settings.

    Example:
        store = RedisStore()
        store.save_batch(batch)
        loaded = store.get_batch(batch.batch_id)
    """

    def __init__(self, redis_client: redis.Redis | None = None) -> None:
        if redis_client is not None:
            self._redis = redis_client
        else:
            # Decoded (str) client from the shared pool; see core/redis.py.
            self._redis = get_redis_client(decode_responses=True)

    def _batch_keys(
        self, batch_id: UUID | str, job_ids: Iterable[str], email: str | None
    ) -> list[str]:
        """Name everything that is kept about a batch, the job records last.

        Args:
            batch_id (UUID | str): Batch identifier.
            job_ids (Iterable[str]): IDs of all of its jobs.
            email (str | None): Uploader, in whose list the batch is.

        Returns:
            list[str]: Redis keys.
        """
        keys = [
            f"{BATCH_KEY_PREFIX}{batch_id}",
            f"{BATCH_JOBS_KEY_PREFIX}{batch_id}",
            batch_events_key(batch_id),
            # The counter must live as long as the batch: it must not start over.
            batch_sequence_key(batch_id),
        ]
        if email:
            keys.append(f"{USER_BATCHES_KEY_PREFIX}{email}")
        keys.extend(f"{JOB_KEY_PREFIX}{job_id}" for job_id in job_ids)
        return keys

    def _queue_expiry(self, pipe: Pipeline, keys: list[str]) -> None:
        """Add the (re)start of the retention period to a transaction.

        In one transaction, so that all of the keys get the same expiry time.

        Args:
            pipe (Pipeline): Redis pipeline that is collecting a transaction.
            keys (list[str]): Redis keys to expire.
        """
        ttl = settings.job_retention_seconds
        if ttl is None:
            return
        for key in keys:
            pipe.expire(key, ttl)

    def _expire_batch(self, batch_id: UUID | str) -> None:
        """(Re)start the retention period of everything kept about a batch.

        # #CRITICAL: Data integrity: records that expire one by one leave a batch
        # that lists fewer files than it counts, with results nobody can download.
        # #VERIFY: every write to a batch or job record ends here, or renews the
        # same keys (`_batch_keys`) in its own transaction or script, never one
        # record with an expiry of its own. See test_batch_expiry.py.

        Args:
            batch_id (UUID | str): Batch identifier.
        """
        if settings.job_retention_seconds is None:
            return
        job_ids = self._members(f"{BATCH_JOBS_KEY_PREFIX}{batch_id}")
        batch_key = f"{BATCH_KEY_PREFIX}{batch_id}"
        email = _hget_optional(self._redis, batch_key, "created_by_email")
        pipe = self._redis.pipeline()
        self._queue_expiry(pipe, self._batch_keys(batch_id, job_ids, email))
        pipe.execute()

    def _check_records(self, batches: list[Batch]) -> list[Batch]:
        """Stop a batch from reading "completed" while records of its files are gone.

        The stored status is from the last recount, and records can go after it:
        ones written before they expired together, or evicted by Redis.

        Args:
            batches (list[Batch]): Batches as stored. Changed in place.

        Returns:
            list[Batch]: The same batches.
        """
        completed = [b for b in batches if b.status is BatchStatus.COMPLETED]
        pipe = self._redis.pipeline(transaction=False)
        for batch in completed:
            pipe.smembers(f"{BATCH_JOBS_KEY_PREFIX}{batch.batch_id}")
        job_ids = cast("list[set[str]]", pipe.execute())
        for ids in job_ids:
            if ids:
                pipe.exists(*(f"{JOB_KEY_PREFIX}{job_id}" for job_id in ids))
        found = iter(cast("list[int]", pipe.execute()))
        for batch, ids in zip(completed, job_ids, strict=True):
            present = next(found) if ids else 0
            if present < batch.total_files:
                batch.status = BatchStatus.PARTIAL if present else BatchStatus.FAILED
                batch.completed_files = present
                batch.failed_files = batch.total_files - present
        return batches

    def _members(self, key: str) -> set[str]:
        """Read a set of strings.

        Args:
            key (str): Redis set key.

        Returns:
            set[str]: Its members, empty if there is no such set.
        """
        return cast("set[str]", self._redis.smembers(key))

    def _transact(self, func: Callable[[Any], _T], *keys: str) -> _T:
        """Run a read-then-write that is retried if a watched key changes.

        Args:
            func (Callable[[Any], _T]): Reads with the pipeline it is given, calls
                `multi()`, queues its writes, and returns the result.
            *keys (str): Keys to watch from the start.

        Returns:
            _T: Whatever `func` returned on the attempt that was committed.
        """
        # redis-py types the callback as returning None, although it supports
        # returning a value through `value_from_callable`.
        return cast(
            "_T",
            self._redis.transaction(
                cast("Callable[[Any], None]", func), *keys, value_from_callable=True
            ),
        )

    def save_batch(self, batch: Batch) -> None:
        """Save a batch to Redis.

        Args:
            batch (Batch): Batch to save.
        """
        key = f"{BATCH_KEY_PREFIX}{batch.batch_id}"
        self._redis.hset(
            key, mapping=cast("Mapping[FieldT, EncodableT]", batch.to_redis_dict())
        )
        if batch.created_by_email:
            index = f"{USER_BATCHES_KEY_PREFIX}{batch.created_by_email}"
            self._redis.zadd(index, {str(batch.batch_id): batch.created_at.timestamp()})
        self._expire_batch(batch.batch_id)
        logger.debug("Batch saved to Redis", batch_id=str(batch.batch_id))

    def create_batch(
        self,
        batch: Batch,
        jobs: Sequence[Job],
        enqueue: Callable[[Pipeline], None] | None = None,
    ) -> None:
        """Save a new batch and all of its jobs in one transaction.

        No reader sees only part of it, and all of it gets one expiry time. Saving
        the jobs one at a time would renew the expiry of all earlier ones each
        time, which grows with the square of the number of files.

        Args:
            batch (Batch): A batch that is not stored yet.
            jobs (Sequence[Job]): Its jobs.
            enqueue (Callable[[Pipeline], None] | None): Adds the queue entries of
                all the jobs to the transaction it is given.
        """
        job_ids = [str(job.job_id) for job in jobs]
        pipe = self._redis.pipeline()
        # Said explicitly, or RQ, adding to this transaction, tries to start it.
        pipe.multi()
        pipe.hset(
            f"{BATCH_KEY_PREFIX}{batch.batch_id}",
            mapping=cast("Mapping[FieldT, EncodableT]", batch.to_redis_dict()),
        )
        if batch.created_by_email:
            index = f"{USER_BATCHES_KEY_PREFIX}{batch.created_by_email}"
            pipe.zadd(index, {str(batch.batch_id): batch.created_at.timestamp()})
        for job in jobs:
            pipe.hset(
                f"{JOB_KEY_PREFIX}{job.job_id}",
                mapping=cast("Mapping[FieldT, EncodableT]", job.to_redis_dict()),
            )
        if job_ids:
            pipe.sadd(f"{BATCH_JOBS_KEY_PREFIX}{batch.batch_id}", *job_ids)
        self._queue_expiry(
            pipe, self._batch_keys(batch.batch_id, job_ids, batch.created_by_email)
        )
        # #CRITICAL: Data integrity: saved first and queued afterwards, a process
        # that dies in between leaves jobs that read "queued" for good.
        # #VERIFY: one transaction for both. See test_unstarted_jobs.py.
        if enqueue is not None:
            if jobs:
                runs = [run_id(job.job_id, job.trace_id) for job in jobs]
                pipe.zadd(WAITING_JOBS_KEY, dict.fromkeys(runs, 0))
            enqueue(pipe)
        pipe.execute()
        logger.debug(
            "Batch and jobs saved to Redis",
            batch_id=str(batch.batch_id),
            jobs=len(job_ids),
        )

    def get_batch(self, batch_id: UUID | str) -> Batch | None:
        """Load a batch from Redis.

        Args:
            batch_id (UUID | str): Batch identifier.

        Returns:
            Batch | None: Batch if found, None otherwise.
        """
        key = f"{BATCH_KEY_PREFIX}{batch_id}"
        data = cast("dict[str, str]", self._redis.hgetall(key))

        if not data:
            return None

        try:
            batch = Batch.from_redis_dict(data)
        except (KeyError, ValueError):
            logger.warning("Ignoring unreadable batch record", batch_id=str(batch_id))
            return None
        return self._check_records([batch])[0]

    def update_batch_status(
        self,
        batch_id: UUID | str,
        *,
        completed_files: int | None = None,
        failed_files: int | None = None,
        status: str | None = None,
    ) -> None:
        """Update batch status fields.

        Args:
            batch_id (UUID | str): Batch identifier.
            completed_files (int | None): Number of completed files.
            failed_files (int | None): Number of failed files.
            status (str | None): New status value.
        """
        key = f"{BATCH_KEY_PREFIX}{batch_id}"
        updates: dict[str, str] = {}

        if completed_files is not None:
            updates["completed_files"] = str(completed_files)
        if failed_files is not None:
            updates["failed_files"] = str(failed_files)
        if status is not None:
            updates["status"] = status

        if updates:
            updates["updated_at"] = datetime.now(tz=UTC).isoformat()
            self._redis.hset(key, mapping=cast("Mapping[FieldT, EncodableT]", updates))
            self._expire_batch(batch_id)
            logger.debug(
                "Batch status updated", batch_id=str(batch_id), updates=updates
            )

    def refresh_batch_progress(self, batch_id: UUID | str) -> BatchProgress | None:
        """Recount a batch's jobs and store the result atomically.

        Args:
            batch_id (UUID | str): Batch identifier.

        Returns:
            BatchProgress | None: The new counts and status, or None if the batch
                no longer exists.
        """
        # #CRITICAL: Concurrency: two workers can finish jobs of one batch at the
        # same moment. A plain read-then-write lets the slower one overwrite the
        # final status with a stale "processing", and nothing would correct it.
        # #VERIFY: one script reads the jobs and writes the counts, and every job
        # status change is followed by a recount, so the last one has seen them
        # all. See TestBatchProgressRace.
        batch_key = f"{BATCH_KEY_PREFIX}{batch_id}"
        jobs_key = f"{BATCH_JOBS_KEY_PREFIX}{batch_id}"

        while True:
            # A script is given the keys it may touch, so ask for them first. Jobs
            # are never taken off the list one by one, so the script can tell by
            # its size that it is still the same list, and else asks to be given
            # the new one.
            pipe = self._redis.pipeline(transaction=False)
            pipe.smembers(jobs_key)
            pipe.hget(batch_key, "created_by_email")
            job_ids, email = cast("tuple[set[str], str | None]", pipe.execute())
            keys = self._batch_keys(batch_id, job_ids, email)
            reply = cast(
                "tuple[str, str, int, int, int] | str | None",
                self._redis.eval(
                    _RECOUNT_SCRIPT,
                    len(keys),
                    *keys,
                    str(len(job_ids)),
                    str(settings.job_retention_seconds or ""),
                    datetime.now(tz=UTC).isoformat(),
                ),
            )
            if reply != "changed":
                break

        if reply is None:
            return None
        status, previous, completed, failed, total = cast(
            "tuple[str, str, int, int, int]", reply
        )
        return BatchProgress(
            status=BatchStatus(status),
            previous_status=BatchStatus(previous),
            completed=completed,
            failed=failed,
            total=total,
        )

    def save_job(self, job: Job) -> None:
        """Save a job to Redis.

        Args:
            job (Job): Job to save.
        """
        key = f"{JOB_KEY_PREFIX}{job.job_id}"
        self._redis.hset(
            key, mapping=cast("Mapping[FieldT, EncodableT]", job.to_redis_dict())
        )

        # Add to batch's job list
        batch_jobs_key = f"{BATCH_JOBS_KEY_PREFIX}{job.batch_id}"
        self._redis.sadd(batch_jobs_key, str(job.job_id))
        self._expire_batch(job.batch_id)

        logger.debug(
            "Job saved to Redis",
            job_id=str(job.job_id),
            batch_id=str(job.batch_id),
        )

    def get_job(self, job_id: UUID | str) -> Job | None:
        """Load a job from Redis.

        Args:
            job_id (UUID | str): Job identifier.

        Returns:
            Job | None: Job if found, None otherwise.
        """
        key = f"{JOB_KEY_PREFIX}{job_id}"
        data = cast("dict[str, str]", self._redis.hgetall(key))

        if not data:
            return None

        try:
            return Job.from_redis_dict(data)
        except (KeyError, ValueError):
            logger.warning("Ignoring unreadable job record", job_id=str(job_id))
            return None

    def update_job_status(
        self,
        job_id: UUID | str,
        *,
        status: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        result_path: str | None = None,
        warnings: str | None = None,
        retry_count: int | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        expected_status: Collection[JobStatus] | None = None,
        expected_trace_id: UUID | None = None,
    ) -> bool:
        """Update job status fields.

        Never creates a job: updating one that was deleted or has expired is a
        no-op, so a late worker cannot leave behind a partial record.

        Args:
            job_id (UUID | str): Job identifier.
            status (str | None): New status value.
            error_code (str | None): Machine-readable failure reason.
            error_message (str | None): Error message if failed.
            result_path (str | None): Folder that holds the results.
            warnings (str | None): What the result is missing, as written by
                `dump_warnings`.
            retry_count (int | None): Updated retry count.
            started_at (str | None): Processing start time (ISO format).
            completed_at (str | None): Processing completion time (ISO format).
            expected_status (Collection[JobStatus] | None): Only update if the job
                is currently in one of these states.
            expected_trace_id (UUID | None): Only update if the job is still at
                this run, so that a late word about an earlier one changes nothing.

        Returns:
            bool: True if the job was updated.
        """
        key = f"{JOB_KEY_PREFIX}{job_id}"
        fields = {
            "status": status,
            "error_code": error_code,
            "error_message": error_message,
            "result_path": result_path,
            "warnings": warnings,
            "retry_count": retry_count,
            "started_at": started_at,
            "completed_at": completed_at,
        }
        updates = {name: str(v) for name, v in fields.items() if v is not None}
        if not updates:
            return False
        updates["updated_at"] = datetime.now(tz=UTC).isoformat()
        # Names this write, so that it can be recognised if its reply is lost.
        write_id = uuid4().hex
        updates["write_id"] = write_id

        def _compare_and_set(pipe: Any) -> bool:
            current, trace_id, last_write = cast(
                "list[str | None]",
                pipe.hmget(key, ["status", "trace_id", "write_id"]),
            )
            # #CRITICAL: External Resources: a connection lost after Redis ran the
            # transaction looks like a concurrent change, so this runs again. To
            # refuse its own write would leave a claimed job that nobody runs, or
            # delete the results of a job that reads "completed".
            # #VERIFY: a write that is already there counts as made. See
            # test_store_faults.py.
            if last_write == write_id:
                pipe.multi()
                return True
            # Jobs written before runs had a trace ID used their own
            allowed = _may_update(
                current, trace_id or str(job_id), expected_status, expected_trace_id
            )
            pipe.multi()
            if allowed:
                pipe.hset(key, mapping=updates)
                if status == JobStatus.PROCESSING.value:
                    pipe.zrem(WAITING_JOBS_KEY, run_id(job_id, trace_id or job_id))
            return allowed

        updated = self._transact(_compare_and_set, key)
        if updated:
            self._expire_batch_of(key)
            logger.debug("Job status updated", job_id=str(job_id), updates=updates)
        return updated

    def _expire_batch_of(self, job_key: str) -> None:
        """(Re)start the retention period of the batch a job belongs to.

        Args:
            job_key (str): Redis key of the job.
        """
        batch_id = _hget_optional(self._redis, job_key, "batch_id")
        if batch_id:
            self._expire_batch(batch_id)

    def mark_active(self, job_id: UUID | str, deadline: float) -> None:
        """Record that a job is running and must be done by a deadline.

        Args:
            job_id (UUID | str): Job identifier.
            deadline (float): Epoch seconds, by `server_time`, after which the job
                cannot still run.
        """
        self._redis.zadd(ACTIVE_JOBS_KEY, {str(job_id): deadline})

    def clear_active(
        self, job_id: UUID | str, trace_id: UUID | str | None = None
    ) -> None:
        """Forget that a job is running.

        Args:
            job_id (UUID | str): Job identifier.
            trace_id (UUID | str | None): The run that stopped. The deadline of a
                later run is left alone. None to forget it whatever the run.
        """
        if trace_id is None:
            self._redis.zrem(ACTIVE_JOBS_KEY, str(job_id))
            return
        self._redis.eval(
            _CLEAR_DEADLINE_SCRIPT,
            2,
            f"{JOB_KEY_PREFIX}{job_id}",
            ACTIVE_JOBS_KEY,
            str(job_id),
            str(trace_id),
        )

    def server_time(self) -> float:
        """Read the clock of the Redis server.

        # #CRITICAL: Timing Dependencies: a deadline is written by one machine and
        # judged on another. With their own clocks, a gateway that is ahead fails
        # jobs that are running.
        # #VERIFY: every time that one process stores and another compares comes
        # from here.

        Returns:
            float: Epoch seconds.
        """
        seconds, microseconds = cast("tuple[int, int]", self._redis.time())
        return seconds + microseconds / 1_000_000

    def is_overdue(self, job_id: UUID | str, now: float) -> bool:
        """Tell whether a job is still past its deadline.

        Args:
            job_id (UUID | str): Job identifier.
            now (float): Time to compare with, from `server_time`.

        Returns:
            bool: False also if the job has no deadline any more.
        """
        deadline = cast(
            "float | None", self._redis.zscore(ACTIVE_JOBS_KEY, str(job_id))
        )
        return deadline is not None and deadline <= now

    def get_overdue_jobs(self, now: float) -> list[str]:
        """List jobs that should have finished by now but never reported back.

        Args:
            now (float): Current time, from `server_time`.

        Returns:
            list[str]: Job IDs, most overdue first.
        """
        return cast(
            "list[str]", self._redis.zrangebyscore(ACTIVE_JOBS_KEY, "-inf", now)
        )

    def get_waiting_runs(self) -> dict[str, float]:
        """List the runs that are waiting for a worker to claim them.

        Returns:
            dict[str, float]: By run, when it was first seen to be missing from
                the queue, or 0.
        """
        return dict(
            cast(
                "list[tuple[str, float]]",
                self._redis.zrange(WAITING_JOBS_KEY, 0, -1, withscores=True),
            )
        )

    def get_queue_entries(self, keys: HoldingKeys) -> list[str]:
        """List everything that the queues hold.

        Not a snapshot: an entry that moves during the call can be missed, so this
        only tells which runs need a closer look (`inspect_waiting_run`).

        Args:
            keys (HoldingKeys): Where the queues keep their jobs.

        Returns:
            list[str]: RQ job IDs, each possibly followed by `:<execution ID>`.
        """
        pipe = self._redis.pipeline(transaction=False)
        for key in keys.lists:
            pipe.lrange(key, 0, -1)
        for key in keys.sorted_sets:
            pipe.zrange(key, 0, -1)
        return [
            entry for held in cast("list[list[str]]", pipe.execute()) for entry in held
        ]

    def inspect_waiting_run(self, run: str, keys: HoldingKeys) -> WaitingRun:
        """Read a run's record and its place in the queues at one moment.

        # #CRITICAL: Concurrency: a job moves between these keys all the time, and
        # reading them one by one could miss it in all of them.
        # #VERIFY: one transaction, so nothing moves while it reads.

        Args:
            run (str): The run, as named by `client.run_id`.
            keys (HoldingKeys): Where the queues keep their jobs.

        Returns:
            WaitingRun: The state.
        """
        pipe = self._redis.pipeline()
        pipe.hget(f"{JOB_KEY_PREFIX}{parse_run_id(run)[0]}", "status")
        pipe.zscore(WAITING_JOBS_KEY, run)
        for key in keys.lists:
            pipe.lpos(key, run)
        for key in keys.sorted_sets:
            pipe.zrange(key, 0, -1)
        status, since, *places = cast("list[Any]", pipe.execute())
        positions = places[: len(keys.lists)]
        members = places[len(keys.lists) :]
        return WaitingRun(
            status=status,
            missing_since=float(since or 0),
            held=any(position is not None for position in positions)
            or any(
                member.split(":", 1)[0] == run for held in members for member in held
            ),
        )

    def set_missing_since(self, run: str, since: float) -> None:
        """Note when a waiting run was first seen to be missing from the queue.

        Args:
            run (str): The run.
            since (float): Epoch seconds, or 0 if it is not missing.
        """
        self._redis.zadd(WAITING_JOBS_KEY, {run: since}, xx=True)

    def forget_waiting(self, run: str) -> None:
        """Stop looking after a run that is not waiting any more.

        A run never waits again once it has stopped: a retry is a new one.

        Args:
            run (str): The run.
        """
        self._redis.zrem(WAITING_JOBS_KEY, run)

    def get_batch_jobs(self, batch_id: UUID | str) -> list[Job]:
        """Get all jobs for a batch.

        Args:
            batch_id (UUID | str): Batch identifier.

        Returns:
            list[Job]: Jobs in the batch, in upload order.
        """
        batch_jobs_key = f"{BATCH_JOBS_KEY_PREFIX}{batch_id}"
        job_ids = self._members(batch_jobs_key)

        pipe = self._redis.pipeline(transaction=False)
        for job_id in job_ids:
            pipe.hgetall(f"{JOB_KEY_PREFIX}{job_id}")
        records = cast("list[dict[str, str]]", pipe.execute())
        jobs = [Job.from_redis_dict(record) for record in records if record]

        # The IDs come from a Redis set, which has no order. Sort so a client
        # that polls does not see rows jump around.
        return sorted(jobs, key=lambda job: (job.created_at, str(job.job_id)))

    def recorded_folders(self) -> RecordedFolders:
        """Collect the file folders that batch and job records refer to.

        A batch names the folder of its uploads. A job names that folder too, and
        the folders of its results. The uploads count as finished only when a
        finished record is seen for every file: a single record can be gone (evicted,
        or written before a batch's records expired together), so the jobs that are
        left can look done while another one still waits.

        Returns:
            RecordedFolders: Which folders are referred to, and in what state.
        """
        tally = _FolderTally()
        fields = ["status", "total_files"]
        for batch_id, values in self._scan_records(BATCH_KEY_PREFIX, fields):
            tally.add_batch(batch_id, *values)
        fields = ["status", "batch_id", "trace_id", "result_path"]
        for job_id, values in self._scan_records(JOB_KEY_PREFIX, fields):
            tally.add_job(job_id, *values)
        return tally.result()

    def _scan_records(
        self, prefix: str, fields: list[str]
    ) -> Iterator[tuple[str, list[str | None]]]:
        """Read some fields of every batch or job record.

        Args:
            prefix (str): Key prefix of the record type.
            fields (list[str]): Hash fields to read.

        Yields:
            tuple[str, list[str | None]]: Record ID and the values of `fields`.
        """
        listed = self._redis.scan_iter(match=f"{prefix}*", count=SCAN_CHUNK_SIZE)
        # A record's own key has one colon; keys that hang off it have more.
        keys = (str(key) for key in listed if str(key).count(":") == 1)
        while chunk := list(islice(keys, SCAN_CHUNK_SIZE)):
            pipe = self._redis.pipeline(transaction=False)
            for key in chunk:
                pipe.hmget(key, fields)
            rows = cast("list[list[str | None]]", pipe.execute())
            for key, values in zip(chunk, rows, strict=True):
                # Expired since it was listed: it says nothing about its folders
                if any(values):
                    yield key.removeprefix(prefix), values

    def mark_folders(self, folders: RecordedFolders) -> None:
        """Remember which folders are finished, and forget those that are not.

        Args:
            folders (RecordedFolders): What the records currently say.
        """
        if folders.finished:
            self._redis.sadd(FINISHED_FOLDERS_KEY, *folders.finished)
        # A retry sets finished work running again
        if folders.unfinished:
            self._redis.srem(FINISHED_FOLDERS_KEY, *folders.unfinished)

    def finished_folders(self) -> set[str]:
        """List the folders that were seen finished.

        Returns:
            set[str]: Folder names.
        """
        return self._members(FINISHED_FOLDERS_KEY)

    def forget_folders(self, *names: str) -> None:
        """Drop folders that no longer exist from the finished ones.

        Args:
            *names (str): Folder names.
        """
        if names:
            self._redis.srem(FINISHED_FOLDERS_KEY, *names)

    def prune_batch_lists(self) -> int:
        """Remove expired batches from every user's list of batches.

        A list lives as long as its user uploads, so without this it keeps the
        entries of expired batches until the user looks at it.

        Returns:
            int: Number of entries removed.
        """
        removed = 0
        for index in self._redis.scan_iter(match=f"{USER_BATCHES_KEY_PREFIX}*"):
            batch_ids = _strings(self._redis.zrevrange(index, 0, -1))
            pipe = self._redis.pipeline(transaction=False)
            for batch_id in batch_ids:
                pipe.exists(f"{BATCH_KEY_PREFIX}{batch_id}")
            # A batch is written before it is listed, so a missing one is gone
            gone = [
                batch_id
                for batch_id, found in zip(batch_ids, pipe.execute(), strict=True)
                if not found
            ]
            if gone:
                self._redis.zrem(index, *gone)
                removed += len(gone)
        return removed

    def record_run_time(
        self, pipeline: str, mime_type: str, size_bytes: int, seconds: float
    ) -> None:
        """Remember how long the successful run of a document took.

        Args:
            pipeline (str): Pipeline that ran.
            mime_type (str): MIME type of the file.
            size_bytes (int): Size of the file.
            seconds (float): How long the run took.
        """
        key = f"{RUN_TIMES_KEY_PREFIX}{pipeline}:{mime_type}:{size_band(size_bytes)}"
        entry = f"{seconds:.3f}:{size_bytes}:{self.server_time():.0f}"
        self._record_success(pipeline, key, entry, RUN_TIMES_KEPT)

    def record_recording_time(
        self,
        pipeline: str,
        mime_type: str,
        audio_seconds: float | None,
        seconds: float,
    ) -> None:
        """Remember how long the successful run of a recording took.

        Args:
            pipeline (str): Pipeline that ran.
            mime_type (str): MIME type of the file.
            audio_seconds (float | None): Length of the recording. None if it is
                not known: the run then says nothing about speed, only that the
                service works.
            seconds (float): How long the run took.
        """
        key = entry = None
        if audio_seconds is not None:
            # #CRITICAL: Data Integrity: the estimate divides by this length and
            # takes its logarithm; a WAV of one sample would be noted as 0.000.
            # #VERIFY: never below _LEAST_AUDIO_SECONDS; tests/unit/test_estimate.py.
            audio_seconds = max(audio_seconds, _LEAST_AUDIO_SECONDS)
            band = length_band(audio_seconds)
            key = f"{RECORDING_TIMES_KEY_PREFIX}{pipeline}:{mime_type}:{band}"
            entry = f"{seconds:.3f}:{audio_seconds:.3f}:{self.server_time():.0f}"
        self._record_success(pipeline, key, entry, RECORDING_TIMES_KEPT)

    def _record_success(
        self, pipeline: str, key: str | None, entry: str | None, keep: int
    ) -> None:
        """Note that a pipeline works, and how long the run took if that is kept.

        Args:
            pipeline (str): Pipeline that ran.
            key (str | None): List to add to, if the run is kept.
            entry (str | None): What to add.
            keep (int): Most entries the list holds.
        """
        pipe = self._redis.pipeline(transaction=False)
        if key is not None and entry is not None:
            pipe.lpush(key, entry)
            pipe.ltrim(key, 0, keep - 1)
            pipe.expire(key, RUN_TIMES_MAX_AGE_SECONDS)
        pipe.delete(f"{FAILING_KEY_PREFIX}{pipeline}")
        pipe.execute()

    def record_pipeline_failure(self, pipeline: str) -> None:
        """Remember that a pipeline's last run failed, but not because of its file.

        No time is estimated for the pipeline until a run succeeds again.

        Args:
            pipeline (str): Pipeline that failed.
        """
        self._redis.set(
            f"{FAILING_KEY_PREFIX}{pipeline}", "1", ex=RUN_TIMES_MAX_AGE_SECONDS
        )

    def get_run_times(
        self,
        kinds: Sequence[tuple[str, str, int]],
        recordings: Sequence[tuple[str, str]] = (),
    ) -> RunHistory:
        """Read recent run times, in one round trip.

        Args:
            kinds (Sequence[tuple[str, str, int]]): Pipeline, MIME type and size
                band of each list of documents to read.
            recordings (Sequence[tuple[str, str]]): Pipeline and MIME type of the
                recordings to read, of every length.

        Returns:
            RunHistory: The runs, and the pipelines whose last run failed.
        """
        pipelines = sorted({kind[0] for kind in (*kinds, *recordings)})
        pipe = self._redis.pipeline(transaction=False)
        for pipeline, mime_type, band in kinds:
            key = f"{RUN_TIMES_KEY_PREFIX}{pipeline}:{mime_type}:{band}"
            pipe.lrange(key, 0, RUN_TIMES_KEPT - 1)
        for pipeline, mime_type in recordings:
            for band in range(LENGTH_BANDS):
                key = f"{RECORDING_TIMES_KEY_PREFIX}{pipeline}:{mime_type}:{band}"
                pipe.lrange(key, 0, RECORDING_TIMES_KEPT - 1)
        for pipeline in pipelines:
            pipe.exists(f"{FAILING_KEY_PREFIX}{pipeline}")
        replies = iter(cast("list[object]", pipe.execute()))
        by_size: dict[tuple[str, str, int], list[RunTime]] = {}
        for kind in kinds:
            by_size[kind] = [
                RunTime(float(seconds), int(size), float(finished))
                for seconds, size, finished in _entries(next(replies))
            ]
        by_length: dict[tuple[str, str], list[RecordingRun]] = {}
        for recording in recordings:
            by_length[recording] = [
                RecordingRun(float(seconds), float(length), float(finished))
                for _ in range(LENGTH_BANDS)
                for seconds, length, finished in _entries(next(replies))
            ]
        failing = {pipeline for pipeline in pipelines if next(replies)}
        return RunHistory(by_size, by_length, failing)

    def get_queue_snapshot(
        self,
        queue_lists: Mapping[str, tuple[str, str]],
        workers_key: str,
        limit: int,
    ) -> QueueSnapshot:
        """Read the head of every queue and what is running, in one round trip.

        # #EDGE: External Resources: a queue can hold any number of jobs. Only
        # its first `limit` are read, so the cost does not grow with a backlog.
        # #VERIFY: see test_store_cost.py.

        Args:
            queue_lists (Mapping[str, tuple[str, str]]): By queue name, the list
                of jobs being taken and the queue itself
                (`QueueClient.queue_lists`).
            workers_key (str): RQ's set of worker keys.
            limit (int): Most entries to read from a list, and most running jobs.

        Returns:
            QueueSnapshot: The state.
        """
        names = list(queue_lists)
        pipe = self._redis.pipeline(transaction=False)
        pipe.time()
        pipe.smembers(workers_key)
        pipe.zrange(ACTIVE_JOBS_KEY, 0, limit - 1, withscores=True)
        for name in names:
            taking, waiting = queue_lists[name]
            pipe.lrange(taking, 0, limit - 1)
            pipe.lrange(waiting, 0, limit - 1)
        now, workers, deadlines, *lists = cast("list[Any]", pipe.execute())
        seconds, microseconds = cast("tuple[int, int]", now)
        return QueueSnapshot(
            now=seconds + microseconds / 1_000_000,
            workers=sorted(cast("set[str]", workers)),
            taking=dict(zip(names, lists[0::2], strict=True)),
            waiting=dict(zip(names, lists[1::2], strict=True)),
            deadlines=dict(cast("list[tuple[str, float]]", deadlines)),
        )

    def get_hash_fields(
        self, keys: Sequence[str], fields: Sequence[str]
    ) -> list[list[str | None]]:
        """Read the same fields of several hashes, in one round trip.

        Args:
            keys (Sequence[str]): Hashes to read.
            fields (Sequence[str]): Field names.

        Returns:
            list[list[str | None]]: For each key, the values of `fields`, None
                where there is none.
        """
        if not keys:
            return []
        return cast(
            "list[list[str | None]]",
            self._redis.eval(_HASH_FIELDS_SCRIPT, len(keys), *keys, *fields),
        )

    def get_batches_by_email(self, email: str) -> list[Batch]:
        """List the batches that were uploaded under an email address.

        Entries whose batch has expired are removed from the index on the way.
        The caller still has to check ownership.

        Args:
            email (str): Uploader's email address.

        Returns:
            list[Batch]: Batches, newest first.
        """
        index = f"{USER_BATCHES_KEY_PREFIX}{email}"
        batch_ids = _strings(self._redis.zrevrange(index, 0, -1))
        if not batch_ids:
            return []

        pipe = self._redis.pipeline(transaction=False)
        for batch_id in batch_ids:
            pipe.hgetall(f"{BATCH_KEY_PREFIX}{batch_id}")
        rows = cast("list[dict[str, str]]", pipe.execute())

        batches: list[Batch] = []
        expired: list[str] = []
        for batch_id, row in zip(batch_ids, rows, strict=True):
            if not row:
                expired.append(batch_id)
                continue
            try:
                batches.append(Batch.from_redis_dict(row))
            except (KeyError, ValueError):
                logger.warning("Ignoring unreadable batch record", batch_id=batch_id)
        if expired:
            self._redis.zrem(index, *expired)
        return self._check_records(batches)

    def requeue_failed_job(
        self,
        job_id: UUID | str,
        trace_id: UUID,
        enqueue: Callable[[Pipeline], None] | None = None,
    ) -> bool:
        """Reset a failed job so that it can be run again.

        The failed run is kept in the job's history.

        Args:
            job_id (UUID | str): Job identifier.
            trace_id (UUID): Identifier for the new run.
            enqueue (Callable[[Pipeline], None] | None): Adds the queue entry of
                the new run to the transaction it is given.

        Returns:
            bool: True if this call reset the job, False if it is not failed or
                no longer exists.
        """
        key = f"{JOB_KEY_PREFIX}{job_id}"

        def _reset(pipe: Any) -> bool:
            # The trace ID is new with this call, so a job that has it was reset by
            # it: only the reply was lost (see `update_job_status`).
            if pipe.hget(key, "trace_id") == str(trace_id):
                pipe.multi()
                return True
            if pipe.hget(key, "status") != JobStatus.FAILED.value:
                pipe.multi()
                return False
            retries = int(pipe.hget(key, "retry_count") or 0)
            batch_id = _hget_optional(pipe, key, "batch_id")
            previous = JobAttempt.model_validate(
                {
                    "attempt": retries + 1,
                    # Jobs written before runs had a trace ID used their own
                    "trace_id": _hget_optional(pipe, key, "trace_id") or str(job_id),
                    **{
                        name: _hget_optional(pipe, key, name) or None
                        for name in (
                            "error_code",
                            "error_message",
                            "started_at",
                            "completed_at",
                        )
                    },
                }
            )
            attempts = add_attempt(_hget_optional(pipe, key, "attempts"), previous)
            pipe.multi()
            # The uploads are needed again. Not left to the next cleanup run,
            # which may come only after the records have expired.
            if batch_id:
                pipe.srem(FINISHED_FOLDERS_KEY, batch_id)
            pipe.hset(
                key,
                mapping={
                    "status": JobStatus.QUEUED.value,
                    "trace_id": str(trace_id),
                    "retry_count": str(retries + 1),
                    "attempts": attempts,
                    "error_code": "",
                    "error_message": "",
                    "result_path": "",
                    "warnings": "",
                    "started_at": "",
                    "completed_at": "",
                    "updated_at": datetime.now(tz=UTC).isoformat(),
                },
            )
            # A deadline left by the failed run must not end the new one.
            pipe.zrem(ACTIVE_JOBS_KEY, str(job_id))
            # In this transaction, so that a job cannot read "queued" without
            # being on a queue (see `create_batch`).
            if enqueue is not None:
                pipe.zadd(WAITING_JOBS_KEY, {run_id(job_id, trace_id): 0})
                enqueue(pipe)
            return True

        # #CRITICAL: Concurrency: two retry requests can arrive together.
        # #VERIFY: WATCH the job, so only one of them sees it as failed.
        reset = self._transact(_reset, key)
        if reset:
            self._expire_batch_of(key)
        return reset

    def delete_batch(self, batch_id: UUID | str) -> None:
        """Delete a batch and its jobs from Redis.

        Args:
            batch_id (UUID | str): Batch identifier.
        """
        batch_jobs_key = f"{BATCH_JOBS_KEY_PREFIX}{batch_id}"
        batch_key = f"{BATCH_KEY_PREFIX}{batch_id}"
        job_ids = self._members(batch_jobs_key)
        email = _hget_optional(self._redis, batch_key, "created_by_email")

        # #CRITICAL: External Resources: a failed upload is rolled back with this,
        # also when Redis is out of memory. It then still deletes, but refuses
        # every command of a transaction.
        # #VERIFY: no MULTI here. One DEL takes all the records at once, so no
        # reader sees a batch that is half deleted. See test_store_cost.py.
        pipe = self._redis.pipeline(transaction=False)
        for job_id in job_ids:
            pipe.hget(f"{JOB_KEY_PREFIX}{job_id}", "trace_id")
        traces = cast("list[str | None]", pipe.execute())
        runs = [
            run_id(job_id, trace_id or job_id)
            for job_id, trace_id in zip(job_ids, traces, strict=True)
        ]

        pipe = self._redis.pipeline(transaction=False)
        # Without an email, which would name the user's whole list of batches
        pipe.delete(*self._batch_keys(batch_id, job_ids, None))
        if job_ids:
            pipe.zrem(ACTIVE_JOBS_KEY, *job_ids)
            pipe.zrem(WAITING_JOBS_KEY, *runs)
        if email:
            pipe.zrem(f"{USER_BATCHES_KEY_PREFIX}{email}", str(batch_id))
        pipe.execute()

        logger.info("Batch deleted", batch_id=str(batch_id), jobs_deleted=len(job_ids))

    def ping(self) -> bool:
        """Check Redis connection.

        Returns:
            bool: True if Redis is reachable.
        """
        try:
            return cast("bool", self._redis.ping())
        except redis.ConnectionError:
            return False


# Global store instance
_redis_store: RedisStore | None = None


def get_redis_store() -> RedisStore:
    """Get the global Redis store instance.

    Returns:
        RedisStore: RedisStore singleton.
    """
    global _redis_store  # noqa: PLW0603 - Singleton pattern
    if _redis_store is None:
        _redis_store = RedisStore()
    return _redis_store
