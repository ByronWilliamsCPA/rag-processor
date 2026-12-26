"""Prometheus metrics: `GET /metrics` on the gateway.

Three kinds of figures:

* HTTP requests, counted in this process. With several gateway replicas, scrape
  each one and add them up.
* Queues, jobs and workers, read from Redis at each scrape, because workers run
  every job in a process of its own. Every replica reports the same values, so
  combine them with `max`, not `sum`.
* Size and free space of the disks that hold uploads and results, read at each
  scrape. Replicas that share a disk report the same values.

Labels hold route templates and fixed words only: no IDs, file names or e-mail
addresses, and a fixed number of values.

The endpoint needs no sign-in. The frontend's nginx does not forward it, and a
request that came through a proxy or a tunnel is refused.
"""

from __future__ import annotations

import shutil
import time
from typing import TYPE_CHECKING, cast

import redis
from fastapi import APIRouter, HTTPException, Request, Response, status
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Histogram,
    ProcessCollector,
    disable_created_metrics,
    generate_latest,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError
from redis.retry import Retry
from rq import Queue
from rq.job import Job as RQJob
from rq.utils import utcparse
from rq.worker_registration import REDIS_WORKER_KEYS, WORKERS_BY_QUEUE_KEY

from rag_processor import __version__
from rag_processor.core.config import settings
from rag_processor.job_outcomes import JOB_OUTCOMES_KEY, outcome_counts
from rag_processor.queue.client import ALL_QUEUES
from rag_processor.queue.redis_store import ACTIVE_JOBS_KEY
from rag_processor.queue.roster import ROSTER_KEY, WORKER_ALIVE_SECONDS, count_lost
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator

    from prometheus_client.core import Metric
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = get_logger(__name__)

METRICS_PATH = "/metrics"

_WORKER_STATES = ("busy", "idle", "other")

# A scrape must not hang while Redis does.
_REDIS_TIMEOUT_SECONDS = 2.0

# Headers that a proxy or the Cloudflare tunnel adds. A scraper on the internal
# network sends none of them.
_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-real-ip",
    "forwarded",
    "cf-connecting-ip",
    "cf-ray",
)

_HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"},
)

# Seconds. Uploads of large recordings take minutes.
_BUCKETS = (0.005, 0.025, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 120.0, 600.0)

disable_created_metrics()

REGISTRY = CollectorRegistry()

# Its _count series is the number of requests.
HTTP_DURATION = Histogram(
    "rag_processor_http_request_duration_seconds",
    "Time to answer HTTP requests, by route template and status.",
    ["method", "route", "status"],
    buckets=_BUCKETS,
    registry=REGISTRY,
)

# Memory, CPU and open files of this process.
ProcessCollector(registry=REGISTRY)


def _route_template(scope: Scope) -> str:
    """Name the route a request matched, without the values in its path.

    Args:
        scope (Scope): The request's ASGI scope, after routing.

    Returns:
        str: The route's path template, such as `/api/v1/batch/{batch_id}`, or
        `unmatched`.
    """
    # FastAPI keeps the template with the prefix of the router it came from here;
    # the matched route itself only knows its own part.
    context = scope.get("fastapi", {}).get("effective_route_context")
    path = getattr(context, "path", None) or getattr(scope.get("route"), "path", None)
    return str(path) if path else "unmatched"


class HttpMetricsMiddleware:
    """Time every HTTP request and count it by route template and status.

    Args:
        app (ASGIApp): The application to wrap.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one connection.

        Args:
            scope (Scope): ASGI scope.
            receive (Receive): ASGI receive channel.
            send (Send): ASGI send channel.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        answered: list[int] = []

        async def watch(message: Message) -> None:
            if message["type"] == "http.response.start":
                answered.append(int(message["status"]))
            await send(message)

        started = time.perf_counter()
        try:
            await self.app(scope, receive, watch)
        finally:
            route = _route_template(scope)
            if route != METRICS_PATH:
                method = str(scope["method"])
                HTTP_DURATION.labels(
                    method if method in _HTTP_METHODS else "OTHER",
                    route,
                    # No response was started: the request failed with an error.
                    str(answered[0] if answered else 500),
                ).observe(time.perf_counter() - started)


def _redis_client() -> redis.Redis:
    """Build a client that gives up quickly.

    Returns:
        redis.Redis: A client of its own, so that a scrape never waits behind, or
        changes the settings of, the connections the application uses.
    """
    return redis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password or None,
        db=settings.redis_db,
        decode_responses=True,
        socket_timeout=_REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
        # A client that builds its own pool retries ten times unless told not to.
        retry=Retry(NoBackoff(), 0),
    )


def _disk_families() -> Iterator[Metric]:
    """Measure the disks that hold the uploads and the results.

    A directory that cannot be read is left out, and the other figures are
    still served.

    Yields:
        Metric: Size by directory, then free space by directory.
    """
    size = GaugeMetricFamily(
        "rag_processor_disk_size_bytes",
        "Used plus writable space on the disk of a data directory.",
        labels=["directory"],
    )
    free = GaugeMetricFamily(
        "rag_processor_disk_free_bytes",
        "Space the service can still write on the disk of a data directory.",
        labels=["directory"],
    )
    for name, path in (
        ("uploads", settings.upload_dir),
        ("results", settings.result_dir),
    ):
        try:
            usage = shutil.disk_usage(path)
        except OSError as exc:
            logger.warning(
                "Metrics could not measure a disk",
                directory=name,
                error=type(exc).__name__,
            )
            continue
        # As df counts it, without the blocks reserved for the system. Against
        # the whole disk, a large reservation makes a nearly empty one look full.
        size.add_metric([name], usage.used + usage.free)
        free.add_metric([name], usage.free)
    yield size
    yield free


class QueueCollector(Collector):
    """Queue, job and worker figures, read from Redis at each scrape.

    The cost is a fixed number of commands plus a few per worker: nothing scans
    the keys.
    """

    def __init__(self) -> None:
        self._client: redis.Redis | None = None

    def describe(self) -> list[Metric]:
        """Keep registration from reading Redis.

        Returns:
            list[Metric]: Nothing.
        """
        return []

    def collect(self) -> Iterator[Metric]:
        """Read the figures for one scrape.

        Yields:
            Metric: One metric family.
        """
        info = GaugeMetricFamily(
            "rag_processor_build_info", "The running release.", labels=["version"]
        )
        info.add_metric([__version__], 1)
        yield info
        # Before anything that needs Redis: a full disk can stop Redis.
        yield from _disk_families()
        if not settings.enqueue_enabled:
            return
        up = GaugeMetricFamily(
            "rag_processor_redis_up", "1 if the gateway could read Redis, else 0."
        )
        try:
            if self._client is None:
                self._client = _redis_client()
            families = list(_read_redis(self._client))
        except RedisError as exc:
            logger.warning("Metrics could not read Redis", error=type(exc).__name__)
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        yield from families


def _read_redis(client: redis.Redis) -> Iterator[Metric]:
    """Turn what Redis holds into metric families.

    A `RedisError` from the client is left to the caller.

    Args:
        client (redis.Redis): Client that decodes responses.

    Yields:
        Metric: One metric family.
    """
    queue_keys = [f"{Queue.redis_queue_namespace_prefix}{name}" for name in ALL_QUEUES]
    with client.pipeline(transaction=False) as pipe:
        for key in queue_keys:
            pipe.llen(key)
            # Jobs are added at the end, so the first one has waited longest.
            pipe.lindex(key, 0)
        pipe.zcard(ACTIVE_JOBS_KEY)
        pipe.hgetall(JOB_OUTCOMES_KEY)
        pipe.smembers(REDIS_WORKER_KEYS)
        for name in ALL_QUEUES:
            pipe.smembers(WORKERS_BY_QUEUE_KEY % name)
        pipe.zrange(ROSTER_KEY, 0, -1, withscores=True)
        results = pipe.execute()
    roll = cast("list[tuple[str, float]]", results.pop())

    queues = len(ALL_QUEUES)
    depths = cast("list[int]", results[0 : 2 * queues : 2])
    heads = cast("list[str | None]", results[1 : 2 * queues : 2])
    processing = cast("int", results[2 * queues])
    outcomes = cast("dict[str, str]", results[2 * queues + 1])
    workers = sorted(cast("set[str]", results[2 * queues + 2]))
    by_queue = cast("list[set[str]]", results[2 * queues + 3 :])

    with client.pipeline(transaction=False) as pipe:
        for job_id in heads:
            pipe.hget(f"{RQJob.redis_job_namespace_prefix}{job_id}", "enqueued_at")
        for key in workers:
            pipe.hmget(key, ["state", "last_heartbeat"])
        details = pipe.execute()

    now = time.time()
    depth = GaugeMetricFamily(
        "rag_processor_queue_depth", "Jobs waiting in a queue.", labels=["queue"]
    )
    age = GaugeMetricFamily(
        "rag_processor_queue_oldest_job_age_seconds",
        "How long the job at the front of a queue has waited; 0 for an empty one.",
        labels=["queue"],
    )
    for name, waiting, enqueued in zip(ALL_QUEUES, depths, details, strict=False):
        depth.add_metric([name], waiting)
        since = now - utcparse(str(enqueued)).timestamp() if enqueued else 0.0
        age.add_metric([name], max(0.0, since))
    yield depth
    yield age

    running = GaugeMetricFamily(
        "rag_processor_jobs_processing",
        "Jobs a worker has started and not yet reported on.",
    )
    running.add_metric([], processing)
    yield running

    finished = CounterMetricFamily(
        "rag_processor_jobs_finished",
        "Finished jobs by outcome. A job that is retried is counted each time.",
        labels=["outcome", "error_code"],
    )
    for (outcome, code), count in outcome_counts(outcomes).items():
        finished.add_metric([outcome, code], count)
    yield finished

    yield from _memory_families(client)

    yield from _worker_families(
        workers, cast("list[list[str | None]]", details[queues:]), by_queue
    )

    lost = GaugeMetricFamily(
        "rag_processor_workers_lost",
        "Workers that stopped without being told to, by the queues they served.",
        labels=["queues"],
    )
    for served, count in sorted(count_lost(roll, now).items()):
        lost.add_metric([served], count)
    yield lost


def _memory_families(client: redis.Redis) -> Iterator[Metric]:
    """Say how full Redis is, if the server tells.

    A full Redis refuses writes while every read still works, so nothing else
    here would show it.

    Args:
        client (redis.Redis): Client that decodes responses.

    Yields:
        Metric: Memory in use, then the limit if there is one.
    """
    try:
        memory = cast("dict[str, int]", client.info("memory"))
    except ResponseError:  # A server that does not allow INFO
        return
    used = GaugeMetricFamily(
        "rag_processor_redis_memory_used_bytes", "Memory Redis has in use."
    )
    used.add_metric([], memory["used_memory"])
    yield used
    if memory.get("maxmemory"):  # 0 means no limit
        limit = GaugeMetricFamily(
            "rag_processor_redis_memory_limit_bytes",
            "Memory Redis may use before it refuses writes.",
        )
        limit.add_metric([], memory["maxmemory"])
        yield limit


def _worker_families(
    workers: list[str],
    details: list[list[str | None]],
    by_queue: list[set[str]],
) -> Iterator[Metric]:
    """Describe the workers that are alive.

    Args:
        workers (list[str]): Keys of the registered workers.
        details (list[list[str | None]]): State and last heartbeat of each.
        by_queue (list[set[str]]): Keys of the workers of each queue.

    Yields:
        Metric: Workers by state, then workers by queue.
    """
    now = time.time()
    alive: dict[str, str] = {}
    for key, (state, seen) in zip(workers, details, strict=True):
        # A worker that was killed stays registered for a while.
        if seen and now - utcparse(seen).timestamp() <= WORKER_ALIVE_SECONDS:
            alive[key] = state if state in _WORKER_STATES else "other"

    states = GaugeMetricFamily(
        "rag_processor_workers", "Workers that are alive, by state.", labels=["state"]
    )
    for state in _WORKER_STATES:
        states.add_metric([state], list(alive.values()).count(state))
    yield states

    serving = GaugeMetricFamily(
        "rag_processor_queue_workers",
        "Workers that are alive and take jobs from a queue.",
        labels=["queue"],
    )
    for name, members in zip(ALL_QUEUES, by_queue, strict=True):
        serving.add_metric([name], len(members & alive.keys()))
    yield serving


REGISTRY.register(QueueCollector())

router = APIRouter()


@router.get(METRICS_PATH, include_in_schema=False)
def metrics(request: Request) -> Response:
    """Report the metrics in the Prometheus text format.

    A plain function, so that reading Redis does not block the event loop.

    Args:
        request (Request): The scrape.

    Returns:
        Response: The metrics.

    Raises:
        HTTPException: 404 if metrics are off, or the request came through a
            proxy or a tunnel.
    """
    # #CRITICAL: Security: this endpoint takes no sign-in and must not be public.
    # #VERIFY: the frontend's nginx does not forward it (tests/unit/
    # test_metrics.py reads nginx.conf), and requests that carry a proxy's or the
    # tunnel's headers are refused here.
    if not settings.metrics_enabled or any(
        header in request.headers for header in _PROXY_HEADERS
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
