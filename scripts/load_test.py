#!/usr/bin/env python
"""Load test of the gateway, workers and Redis against the targets of the tech spec.

Starts a real Redis, the gateway, RQ workers and stand-ins for Prepare-Doc and
Prepare-Audio on this machine, on ports 18800 to 18899. Simulated users, each
with its own signed Cloudflare Access token and client address, upload files and
follow their batches the way the web UI does. Prints what was measured against
each row of docs/planning/tech-spec.md section 7.

Usage:
    uv run python scripts/load_test.py
    uv run python scripts/load_test.py --users 10 --files 40 --processing-seconds 0.5
    uv run python scripts/load_test.py --report load-test.md

Needs Linux, `redis-server` and the development dependencies (it reuses the
helpers in tests/e2e). How to read the result: docs/guides/load-testing.md.

Exit code 0: every file was processed and no request failed. 1: something did
not; see the errors in the report. A missed target alone does not change it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import enum
import io
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import redis

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024
PORT_RANGE = range(18800, 18900)

# docs/planning/tech-spec.md section 7
TARGET_UPLOAD_P95_SECONDS = 2.0
TARGET_DELAY_P95_SECONDS = 2.0
TARGET_USERS = 100
TARGET_FILES_PER_HOUR = 1000
TARGET_GATEWAY_CPU = 0.70
TARGET_GATEWAY_BYTES = 512 * MIB

# How the status page asks: frontend/src/hooks/useBatchStatus.ts, and the turns
# that all its panels share, frontend/src/lib/pacing.ts.
# #ASSUME: UI state: the simulated users are only as real as these values.
# #VERIFY: tests/unit/test_load_test.py compares them with the web page.
UI_POLL_SECONDS = 5.0
UI_LIVE_POLL_SECONDS = 30.0
UI_EVENT_DELAY_SECONDS = 0.3
UI_PACE_SECONDS = 1.5
UI_BURST = 4
UI_MAX_PER_MINUTE = 45
UI_MAX_PER_SECOND = 5
UI_KEPT_FOR_NEWS = 5
UI_KEPT_FOR_USERS = 2
UI_RETRY_AFTER_SECONDS = 60.0
UI_MAX_RETRY_AFTER_SECONDS = 300.0
UI_PING_SECONDS = 25.0
# axios in frontend/src/hooks/useUpload.ts and lib/batchApi.ts
UI_UPLOAD_TIMEOUT_SECONDS = 300.0
UI_REQUEST_TIMEOUT_SECONDS = 10.0
# The upload page's check of the service, frontend/src/components/ApiStatus.tsx
UI_HEALTH_POLL_SECONDS = 30.0
# Answers after which the status page stops asking, useBatchStatus.ts
FINAL_STATUSES = frozenset({401, 403, 404, 422})

# Above these the figures of a run are not to be relied on: the share of the
# machine in use before it, of all CPUs during it, and how late the load
# generator ran its own timers (95th percentile).
BUSY_BEFORE_LIMIT = 0.2
SATURATED_LIMIT = 0.85
LAG_LIMIT_SECONDS = 0.1
LAG_SAMPLE_SECONDS = 0.1
# A longer pause between readings of the processes can hide a whole peak.
SAMPLE_GAP_LIMIT_SECONDS = 5.0

# Gateway processor use is judged over the busiest stretch of this length, so that
# neither one spike nor a long quiet drain decides it.
BUSY_WINDOW_SECONDS = 10.0
SAMPLE_SECONDS = 0.2
# Signals that end a run, after which what it started is stopped.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
# How long a socket stays open after its batch finished, for events still on the way.
LAST_EVENT_SECONDS = 5.0
UPLOAD_ATTEMPTS = 3
TOKEN_SECONDS = 24 * 60 * 60

FINISHED_BATCH = frozenset({"completed", "partial", "failed"})
FINISHED_JOB = frozenset({"completed", "failed"})
STATUS_EVENTS = frozenset({"job_processing", "job_completed", "job_failed"})
QUEUE_KEYS = tuple(
    f"rq:queue:{name}"
    for name in (
        "high",
        "default",
        "low",
        "recordings-high",
        "recordings-default",
        "recordings-low",
    )
)
DOC_KEY = "load-doc-key"
AUDIO_KEY = "load-audio-key"
# Workers named this way are started to take no recordings.
DOCUMENT_WORKER_PREFIX = "worker-documents-"


# --- Files --------------------------------------------------------------------


@dataclass(frozen=True)
class Kind:
    """One sort of file the users upload.

    Attributes:
        name (str): Short name, used in file names.
        extension (str): File name ending.
        mime_type (str): Declared type.
        size (int): Size in bytes.
        share (float): Share of the files of its size group (large or not).
        large (bool): Whether it is one of the 10 MB files, which are uploaded
            one per request so that their latency can be measured.
    """

    name: str
    extension: str
    mime_type: str
    size: int
    share: float
    large: bool = False


# No office or text files: no service accepts them yet, so their jobs always fail.
SMALL_KINDS = (
    Kind("pdf-100k", ".pdf", "application/pdf", 100 * 1024, 0.45),
    Kind("pdf-1m", ".pdf", "application/pdf", MIB, 0.22),
    Kind("png-500k", ".png", "image/png", 500 * 1024, 0.17),
    Kind("wav-1m", ".wav", "audio/wav", MIB, 0.16),
)
LARGE_KINDS = (
    Kind("scan-10m", ".pdf", "application/pdf", 10 * MIB, 0.5, large=True),
    Kind("pdf-10m", ".pdf", "application/pdf", 10 * MIB, 0.3, large=True),
    Kind("wav-10m", ".wav", "audio/wav", 10 * MIB, 0.2, large=True),
)
KINDS = {kind.name: kind for kind in (*SMALL_KINDS, *LARGE_KINDS)}


def _pdf(objects: list[bytes]) -> bytes:
    """Write numbered objects as a PDF with a cross-reference table.

    Object 1 must be the catalog.

    Args:
        objects (list[bytes]): Object bodies, numbered from 1.

    Returns:
        bytes: The document.
    """
    document = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(document)
    size = len(objects) + 1
    document += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    document += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    document += (
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(document)


def _stream(entries: str, data: bytes) -> bytes:
    head = f"<< {entries} /Length {len(data)} >>\nstream\n".encode()
    return head + data + b"\nendstream"


def _picture(size: int, rng: random.Random) -> bytes:
    """Return a grey image object of roughly `size` bytes of random pixels."""
    width = 1024
    height = max(size // width, 1)
    entries = (
        f"/Type /XObject /Subtype /Image /Width {width} /Height {height} "
        "/ColorSpace /DeviceGray /BitsPerComponent 8"
    )
    return _stream(entries, rng.randbytes(width * height))


def _pages_pdf(pages: list[tuple[bytes, bytes | None]]) -> bytes:
    """Build a PDF from the content stream and picture, if any, of each page."""
    # 1 catalog, 2 page tree, 3 font, then the objects of each page.
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids: list[str] = []
    for content, picture in pages:
        page_id = len(objects) + 1
        kids.append(f"{page_id} 0 R")
        resources = "/Font << /F1 3 0 R >>"
        if picture is not None:
            resources += f" /XObject << /Im1 {page_id + 2} 0 R >>"
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << {resources} >> /Contents {page_id + 1} 0 R >>"
            ).encode()
        )
        objects.append(_stream("", content))
        if picture is not None:
            objects.append(picture)
    objects[1] = (
        f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    )
    return _pdf(objects)


def text_pdf(size: int, rng: random.Random) -> bytes:
    """Return a born-digital PDF: pages of text and one small figure."""
    text = "".join(
        f"BT /F1 10 Tf 50 {750 - 14 * line} Td "
        f"(Line {line}: the quick brown fox jumps over the lazy dog) Tj ET\n"
        for line in range(30)
    ).encode()
    # The figure is 2% of the page, too small to make the page look scanned.
    figure = text + b"q 100 0 0 100 450 60 cm /Im1 Do Q\n"
    pages = 8
    padding = max(size - pages * len(text) - 4096, 1024)
    return _pages_pdf([(figure, _picture(padding, rng)), *[(text, None)] * (pages - 1)])


def scanned_pdf(size: int, rng: random.Random) -> bytes:
    """Return a scan: pages that are one picture each, with no text."""
    pages = 5
    full_page = b"q 612 0 0 792 0 0 cm /Im1 Do Q\n"
    each = max((size - 4096) // pages, 1024)
    return _pages_pdf([(full_page, _picture(each, rng)) for _ in range(pages)])


def png_image(size: int, rng: random.Random) -> bytes:
    """Return a grey PNG of roughly `size` bytes of random pixels."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    width = 1024
    height = max(size // (width + 1), 1)
    rows = b"".join(b"\0" + rng.randbytes(width) for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, level=0))
        + chunk(b"IEND", b"")
    )


def wav_audio(size: int, rng: random.Random) -> bytes:
    """Return a PCM WAV file of `size` bytes: 8 kHz, 16 bit, mono."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(rng.randbytes((size - 44) // 2 * 2))
    return buffer.getvalue()


def make_content(kind: Kind, seed: int = 1) -> bytes:
    """Build the content of one kind of file.

    Args:
        kind (Kind): What to build.
        seed (int): Makes the random parts repeatable.

    Returns:
        bytes: The file. All uploads of a kind share it.
    """
    rng = random.Random(f"{seed}-{kind.name}")
    if kind.name.startswith("pdf"):
        return text_pdf(kind.size, rng)
    if kind.name.startswith("scan"):
        return scanned_pdf(kind.size, rng)
    if kind.name.startswith("png"):
        return png_image(kind.size, rng)
    return wav_audio(kind.size, rng)


# --- Plan ---------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedFile:
    """One file a user will upload.

    Attributes:
        name (str): File name, unique in the run.
        kind (Kind): What it is.
    """

    name: str
    kind: Kind


def allocate(total: int, shares: Sequence[float]) -> list[int]:
    """Split a number by shares so that the parts add up to it exactly.

    Args:
        total (int): What to split.
        shares (Sequence[float]): Relative weight of each part.

    Returns:
        list[int]: The parts, by largest remainder.
    """
    exact = [total * share / sum(shares) for share in shares]
    parts = [int(value) for value in exact]
    by_remainder = sorted(
        range(len(shares)), key=lambda i: exact[i] - parts[i], reverse=True
    )
    for i in by_remainder[: total - sum(parts)]:
        parts[i] += 1
    return parts


def plan_uploads(
    users: int,
    files: int,
    *,
    large_share: float,
    per_upload: int,
    seed: int,
) -> list[list[list[PlannedFile]]]:
    """Decide who uploads what, and in which requests.

    Every kind gets its share of the files exactly, the files are shuffled and
    dealt to the users. A 10 MB file is a request of its own; the others go in
    groups of up to `per_upload`.

    Args:
        users (int): Number of users.
        files (int): Number of files in total.
        large_share (float): Share of the files that are 10 MB.
        per_upload (int): Most small files in one request.
        seed (int): Makes the plan repeatable.

    Returns:
        list[list[list[PlannedFile]]]: For each user, the requests in order, and
        in each the files.
    """
    rng = random.Random(seed)
    large = round(files * large_share)
    counts = [
        *allocate(files - large, [kind.share for kind in SMALL_KINDS]),
        *allocate(large, [kind.share for kind in LARGE_KINDS]),
    ]
    kinds = [
        kind
        for kind, count in zip((*SMALL_KINDS, *LARGE_KINDS), counts, strict=True)
        for _ in range(count)
    ]
    rng.shuffle(kinds)
    plan: list[list[list[PlannedFile]]] = []
    for user in range(users):
        mine = [
            PlannedFile(f"u{user:03d}-{i:03d}-{kind.name}{kind.extension}", kind)
            for i, kind in enumerate(kinds[user::users])
        ]
        small = [file for file in mine if not file.kind.large]
        requests = [[file] for file in mine if file.kind.large]
        requests += [
            small[i : i + per_upload] for i in range(0, len(small), per_upload)
        ]
        rng.shuffle(requests)
        plan.append(requests)
    return plan


def client_address(user: int, users_per_address: int) -> str:
    """Return the address a user's requests appear to come from.

    Args:
        user (int): User number.
        users_per_address (int): How many users share one address, as behind one
            office router.

    Returns:
        str: An address in 198.18.0.0/15, which is reserved for benchmarking.
    """
    number = user // users_per_address
    return f"198.18.{number // 250}.{number % 250 + 1}"


# --- Arithmetic ---------------------------------------------------------------


def percentile(values: Sequence[float], percent: float) -> float | None:
    """Return a percentile by nearest rank: the smallest sample that covers it.

    "The 95th percentile is under 2 s" then means that at least 95% of the
    samples were under 2 s. Interpolating between two samples does not: with six
    uploads it can report less than 2 s although one in six took longer.

    Args:
        values (Sequence[float]): Samples in any order.
        percent (float): From 0 to 100.

    Returns:
        float | None: The percentile, or None without samples.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil(len(ordered) * percent / 100)
    return ordered[max(rank, 1) - 1]


def busiest_rate(points: Sequence[tuple[float, float]], window: float) -> float:
    """Return the fastest growth of a running total over any window.

    Args:
        points (Sequence[tuple[float, float]]): Time and running total, in order.
        window (float): Shortest stretch to average over, in seconds. A series
            shorter than this is averaged as a whole.

    Returns:
        float: Growth per second. 0 with fewer than two points.
    """
    if len(points) < 2:
        return 0.0
    best: float | None = None
    end = 0
    for start_time, start_total in points:
        while end < len(points) and points[end][0] - start_time < window:
            end += 1
        if end == len(points):
            break
        rate = (points[end][1] - start_total) / (points[end][0] - start_time)
        best = rate if best is None else max(best, rate)
    if best is None:
        elapsed = points[-1][0] - points[0][0]
        best = (points[-1][1] - points[0][1]) / elapsed if elapsed else 0.0
    return best


def describe_status(response: httpx.Response) -> str:
    """Name a refused request by its status, and for 429 by the limit hit.

    Args:
        response (httpx.Response): The answer.

    Returns:
        str: For the error table.
    """
    name = f"HTTP {response.status_code}"
    if response.status_code != 429:
        return name
    try:
        return f"{name} ({response.json()['message']})"
    except (ValueError, KeyError, TypeError):
        return name


def _timestamp(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


# --- What was measured --------------------------------------------------------


@dataclass
class Measured:
    """The figures of one run that the targets are judged by.

    Attributes:
        users (int): Users asked for.
        files (int): Files asked for.
        problems (list[str]): Why the figures of this run cannot be relied on.
        upload_large (list[float]): Seconds per upload of one 10 MB file, from
            the first attempt; infinite if it did not get in.
        screen_live (list[float]): Seconds from a job finishing to a user with a
            live connection seeing it.
        event_delay (list[float]): Seconds from a status change to its event
            arriving on the socket.
        peak_sessions (int): Most users active at the same time.
        failed_requests (int): Requests and connections that failed.
        completed_jobs (int): Files processed successfully.
        lost_files (int): Planned files that did not end as completed.
        processing_window (float): Seconds from the first upload to the last job.
        gateway_cpu_busiest (float): Busiest stretch, as a share of one CPU.
        gateway_cpu_mean (float): Whole run, as a share of one CPU.
        gateway_peak_bytes (int): Most memory of the gateway and its children.
    """

    users: int
    files: int
    problems: list[str] = field(default_factory=list)
    upload_large: list[float] = field(default_factory=list)
    screen_live: list[float] = field(default_factory=list)
    event_delay: list[float] = field(default_factory=list)
    peak_sessions: int = 0
    failed_requests: int = 0
    completed_jobs: int = 0
    lost_files: int = 0
    processing_window: float = 0.0
    gateway_cpu_busiest: float = 0.0
    gateway_cpu_mean: float = 0.0
    gateway_peak_bytes: int = 0

    @property
    def reduced_load(self) -> bool:
        """Tell whether the run asked for less than the targets speak of.

        Returns:
            bool: True with fewer users or files.
        """
        return self.users < TARGET_USERS or self.files < TARGET_FILES_PER_HOUR

    @property
    def files_per_hour(self) -> float:
        """Return the rate at which files were processed.

        Returns:
            float: Completed files per hour, 0 if none.
        """
        if not self.processing_window:
            return 0.0
        return self.completed_jobs * 3600 / self.processing_window


def _seconds(value: float | None) -> str:
    if value is None:
        return "-"
    if math.isinf(value):
        return "failed"
    return f"{value * 1000:.0f} ms" if value < 1 else f"{value:.2f} s"


def _spread(values: Sequence[float]) -> str:
    if not values:
        return "no samples"
    return (
        f"p50 {_seconds(percentile(values, 50))}, "
        f"p95 {_seconds(percentile(values, 95))}, "
        f"max {_seconds(max(values))} (n={len(values)})"
    )


def _verdict(met: bool, m: Measured) -> str:
    if not met:
        # A miss stays visible, but a busy machine can cause one.
        return "NOT MET (see Caution)" if m.problems else "NOT MET"
    # A pass must not be quoted from a run that does not show it.
    if m.problems:
        return "not judged (see Caution)"
    return "met at reduced load" if m.reduced_load else "met"


def target_rows(m: Measured) -> list[tuple[str, str, str, str]]:
    """Judge a run against each row of tech spec section 7.

    Args:
        m (Measured): The run's figures.

    Returns:
        list[tuple[str, str, str, str]]: Measure, target, measured and result.
    """
    upload = percentile(m.upload_large, 95)
    screen = percentile(m.screen_live, 95)
    if m.users >= TARGET_USERS and (m.failed_requests or m.lost_files):
        users = _verdict(met=False, m=m)
    elif m.peak_sessions >= TARGET_USERS:
        users = _verdict(met=True, m=m)
    else:
        users = f"not tested (at most {m.peak_sessions} at once)"
    delay = f"{_spread(m.screen_live)}"
    if m.event_delay:
        delay += f"; the event arrives in p95 {_seconds(percentile(m.event_delay, 95))}"
    return [
        (
            "Upload of a 10 MB file, p95",
            f"under {TARGET_UPLOAD_P95_SECONDS:.0f} s",
            _spread(m.upload_large),
            "not measured"
            if upload is None
            else _verdict(upload < TARGET_UPLOAD_P95_SECONDS, m),
        ),
        (
            "Status change to user's screen, p95 (live connection)",
            f"under {TARGET_DELAY_P95_SECONDS:.0f} s",
            delay,
            "not measured"
            if screen is None
            else _verdict(screen < TARGET_DELAY_P95_SECONDS, m),
        ),
        (
            "Users at the same time",
            str(TARGET_USERS),
            (
                f"{m.peak_sessions} active at once, {m.failed_requests} failed requests, "
                f"{m.lost_files} files not completed"
            ),
            users,
        ),
        (
            "Files per hour, all services together",
            f"{TARGET_FILES_PER_HOUR:,}",
            (
                f"{m.files_per_hour:,.0f} ({m.completed_jobs} files in "
                f"{m.processing_window:.0f} s)"
            ),
            _verdict(m.files_per_hour >= TARGET_FILES_PER_HOUR, m),
        ),
        (
            "Gateway processor use",
            f"under {TARGET_GATEWAY_CPU:.0%} of one CPU",
            (
                f"busiest {BUSY_WINDOW_SECONDS:.0f} s {m.gateway_cpu_busiest:.0%}, "
                f"whole run {m.gateway_cpu_mean:.0%}"
            ),
            _verdict(m.gateway_cpu_busiest < TARGET_GATEWAY_CPU, m)
            if m.gateway_cpu_busiest
            else "not measured",
        ),
        (
            "Gateway memory use",
            f"under {TARGET_GATEWAY_BYTES // MIB} MB",
            f"peak {m.gateway_peak_bytes / MIB:.0f} MB",
            _verdict(m.gateway_peak_bytes < TARGET_GATEWAY_BYTES, m)
            if m.gateway_peak_bytes
            else "not measured",
        ),
    ]


def run_problems(
    errors: Sequence[str],
    *,
    lost_files: int,
    files: int,
    busy_before: float,
    machine_busiest: float,
    cpus: int,
    lag: float,
    sample_gap: float,
) -> list[str]:
    """Say why a run's figures cannot be relied on.

    Args:
        errors (Sequence[str]): The types of error counted.
        lost_files (int): Planned files that did not end as completed.
        files (int): Planned files.
        busy_before (float): Share of the machine in use before the run.
        machine_busiest (float): CPUs in use over the busiest stretch.
        cpus (int): CPUs the run may use.
        lag (float): 95th percentile of the load generator's own delay.
        sample_gap (float): Longest time between two readings of the processes.

    Returns:
        list[str]: One sentence part for each reason, none for a sound run.
    """
    problems = [
        f"the run did not finish ({error.removeprefix('run: ')})"
        for error in errors
        if error.startswith("run:")
    ]
    if lost_files:
        problems.append(
            f"{lost_files} of {files} files were not completed, "
            "so the planned load was not applied"
        )
    if busy_before > BUSY_BEFORE_LIMIT:
        problems.append(f"the machine was {busy_before:.0%} busy before the run")
    if machine_busiest > SATURATED_LIMIT * cpus:
        problems.append(
            f"the machine ran out of CPU ({machine_busiest:.1f} of {cpus} in use)"
        )
    if lag > LAG_LIMIT_SECONDS:
        problems.append(
            f"the load generator fell behind by {_seconds(lag)}, "
            "so it measured itself too"
        )
    if sample_gap > SAMPLE_GAP_LIMIT_SECONDS:
        problems.append(
            f"processor and memory use were not read for {_seconds(sample_gap)}"
        )
    return problems


def markdown_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Write rows as a Markdown table.

    Args:
        header (Sequence[str]): Column titles.
        rows (Sequence[Sequence[str]]): Cells.

    Returns:
        str: The table.
    """
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join(f"| {' | '.join(cells)} |" for cells in lines)


# --- Processes ----------------------------------------------------------------


def free_ports(count: int) -> list[int]:
    """Find ports in the range that nothing listens on.

    Args:
        count (int): How many.

    Returns:
        list[int]: The ports.

    Raises:
        RuntimeError: If the range has too few.
    """
    ports = list(PORT_RANGE)
    random.SystemRandom().shuffle(ports)
    found: list[int] = []
    for port in ports:
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        found.append(port)
        if len(found) == count:
            return found
    raise RuntimeError(f"fewer than {count} free ports in {PORT_RANGE}")


def _wait_until(what: str, check: Callable[[], bool], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise RuntimeError(f"timed out waiting for {what}")
        time.sleep(0.05)


def _set_stop_signals(handler: Any) -> dict[signal.Signals, Any]:
    """Handle the stop signals, except those the caller of the run ignores."""
    previous = {number: signal.getsignal(number) for number in STOP_SIGNALS}
    for number, before in previous.items():
        # Under nohup a hangup is meant to be ignored.
        if before != signal.SIG_IGN:
            signal.signal(number, handler)
    return previous


@contextlib.contextmanager
def uninterrupted() -> Generator[None]:
    """Ignore the stop signals while the block runs.

    Yields:
        None: While they are ignored.
    """
    previous = _set_stop_signals(signal.SIG_IGN)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def split_cpus(available: Iterable[int], gateway: int) -> tuple[set[int], set[int]]:
    """Divide the CPUs between the gateway and everything else the run starts.

    Sharing a CPU with the load generator or a worker would take time from the
    gateway, which then appears to need less of its CPU than it does.

    Args:
        available (Iterable[int]): The CPUs this program may use.
        gateway (int): How many the gateway gets; 0 means no limit.

    Returns:
        tuple[set[int], set[int]]: The gateway's and the others'. They overlap
        only if there is no limit or there are not enough CPUs.
    """
    ordered = sorted(available)
    if not gateway:
        return set(ordered), set(ordered)
    mine = set(ordered[:gateway])
    return mine, set(ordered) - mine or set(ordered)


def owns_port(pid: int, port: int) -> bool:
    """Tell whether a process is the one listening on a port.

    Other programs on the machine may use the same range, so that something
    answers on a port does not say it is the process started here.

    Args:
        pid (int): The process.
        port (int): The TCP port.

    Returns:
        bool: True if the process holds the listening socket.
    """
    listening = "0A"
    inodes = {
        f"socket:[{fields[9]}]"
        for fields in (
            line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]
        )
        if fields[3] == listening and int(fields[1].rsplit(":", 1)[1], 16) == port
    }
    for handle in Path(f"/proc/{pid}/fd").glob("*"):
        with contextlib.suppress(OSError):
            if str(handle.readlink()) in inodes:
                return True
    return False


def _worker_names(args: argparse.Namespace) -> list[str]:
    """Name the workers of a run: those for all queues, then those for documents."""
    return [
        *(f"worker-{n}" for n in range(1, args.workers + 1)),
        *(f"{DOCUMENT_WORKER_PREFIX}{n}" for n in range(1, args.document_workers + 1)),
    ]


@dataclass
class System:
    """The running system under test.

    Attributes:
        url (str): Base URL of the gateway.
        access (Any): Signs the users' tokens (tests.e2e.access.LocalAccess).
        gateway (Any): The gateway (tests.e2e.conftest.Process).
        workers (list[Any]): The RQ workers.
        stand_ins (Any): The process that serves both stand-ins.
        redis_server (subprocess.Popen[bytes]): Redis.
        redis_port (int): Its port.
    """

    url: str
    access: Any
    gateway: Any
    workers: list[Any]
    stand_ins: Any
    redis_server: subprocess.Popen[bytes]
    redis_port: int

    def exited(self) -> list[str]:
        """Name the processes that have ended, which none should.

        Returns:
            list[str]: Names.
        """
        dead = [
            process.name
            for process in (self.gateway, self.stand_ins, *self.workers)
            if process.popen.poll() is not None
        ]
        if self.redis_server.poll() is not None:
            dead.append("redis")
        return dead


@contextlib.contextmanager
def running_system(args: argparse.Namespace, root: Path) -> Generator[System]:
    """Start Redis, the stand-ins, the gateway and the workers; stop them after.

    Args:
        args (argparse.Namespace): The command line.
        root (Path): Directory for data and logs.

    Yields:
        System: Ready to take uploads.

    Raises:
        RuntimeError: If something does not start.
    """
    # Imported here: they read settings, which must not come from a .env file.
    from rq import Worker

    from tests.e2e.access import AUDIENCE, TEAM_DOMAIN, serve_access
    from tests.e2e.conftest import Process, clean_environment

    binary = shutil.which("redis-server")
    if binary is None:
        raise RuntimeError("redis-server is not installed")
    redis_port, gateway_port, doc_port, audio_port, access_port = free_ports(5)
    (root / "redis").mkdir()
    (root / "access").mkdir()
    shared = clean_environment() | {
        "RAG_PROCESSOR_REDIS_HOST": "127.0.0.1",
        "RAG_PROCESSOR_REDIS_PORT": str(redis_port),
        "RAG_PROCESSOR_REDIS_PASSWORD": "",
        "RAG_PROCESSOR_REDIS_DB": "0",
        "RAG_PROCESSOR_UPLOAD_DIR": str(root / "uploads"),
        "RAG_PROCESSOR_RESULT_DIR": str(root / "results"),
        "RAG_PROCESSOR_ENQUEUE_ENABLED": "true",
        # As in docker-compose.prod.yml
        "RAG_PROCESSOR_JSON_LOGS": "true",
        "RAG_PROCESSOR_LOG_LEVEL": args.log_level,
    }
    processes: list[Any] = []
    available = os.sched_getaffinity(0)
    gateway_cpus, other_cpus = split_cpus(available, args.gateway_cpus)
    # What is started from here on, and the load generator, stay off the
    # gateway's CPU.
    os.sched_setaffinity(0, other_cpus)
    with (root / "redis.log").open("wb") as output:
        # Persistence and memory limit as in docker-compose.yml.
        redis_server = subprocess.Popen(
            [
                binary,
                *("--port", str(redis_port), "--bind", "127.0.0.1"),
                *("--dir", str(root / "redis")),
                *("--appendonly", "yes", "--appendfsync", "everysec", "--save", ""),
                *("--maxmemory", "2gb", "--maxmemory-policy", "noeviction"),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        client = redis.Redis(port=redis_port, socket_timeout=5)

        def own_redis() -> bool:
            # #CRITICAL: Data Integrity: the workers take jobs from whatever
            # answers on this port, and another program may own it.
            # #VERIFY: the server that answers must be the process started here.
            try:
                return client.info("server")["process_id"] == redis_server.pid
            except redis.RedisError:
                return False

        _wait_until("our redis-server", own_redis, 10)

        with serve_access(root / "access", port=access_port) as access:
            stand_ins = Process(
                "stand-ins",
                [
                    str(Path(__file__).resolve()),
                    *("--serve-stand-ins", str(doc_port), str(audio_port)),
                    *("--processing-seconds", str(args.processing_seconds)),
                ],
                shared,
                root / "stand-ins.log",
            )
            processes.append(stand_ins)
            _wait_until(
                "the stand-ins",
                lambda: all(
                    owns_port(stand_ins.popen.pid, port)
                    for port in (doc_port, audio_port)
                ),
            )

            gateway_env = shared | {
                "RAG_PROCESSOR_ENVIRONMENT": "production",
                "RAG_PROCESSOR_DOCS_ENABLED": "false",
                "RAG_PROCESSOR_CLOUDFLARE_ENABLED": "true",
                "RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN": TEAM_DOMAIN,
                "RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG": AUDIENCE,
                # Rate limiting stays on with its real limits. As in production,
                # the gateway believes the proxy in front of it about who the
                # client is; here the load generator on loopback is that proxy.
                "RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES": '["127.0.0.1/32"]',
                "RAG_PROCESSOR_RATE_LIMIT_CLIENT_IP_HEADER": "X-Forwarded-For",
                "FORWARDED_ALLOW_IPS": "127.0.0.1",
                "HTTPS_PROXY": access.proxy_url,
                "SSL_CERT_FILE": str(access.ca_file),
            }
            gateway = Process(
                "gateway",
                [
                    *("-m", "uvicorn", "rag_processor.main:app"),
                    *("--host", "127.0.0.1", "--port", str(gateway_port)),
                ],
                gateway_env,
                root / "gateway.log",
            )
            processes.append(gateway)
            # Before it has started threads or children, which inherit it.
            os.sched_setaffinity(gateway.popen.pid, gateway_cpus)
            url = f"http://127.0.0.1:{gateway_port}"

            def ready() -> bool:
                if gateway.popen.poll() is not None:
                    raise RuntimeError(f"gateway exited:\n{gateway.tail()}")
                if not owns_port(gateway.popen.pid, gateway_port):
                    return False
                try:
                    response = httpx.get(
                        f"{url}/health/ready", timeout=2, trust_env=False
                    )
                except httpx.TransportError:
                    return False
                checks = response.json().get("checks", [])
                healthy = {c["name"] for c in checks if c["healthy"]}
                return {"redis", "event_bridge"} <= healthy

            _wait_until("the gateway", ready)

            worker_env = shared | {
                "PREPARE_DOC_URL": f"http://127.0.0.1:{doc_port}",
                "PREPARE_DOC_API_KEY": DOC_KEY,
                "PREPARE_AUDIO_URL": f"http://127.0.0.1:{audio_port}",
                "PREPARE_AUDIO_API_KEY": AUDIO_KEY,
            }
            workers: list[Any] = []
            for name in _worker_names(args):
                documents_only = name.startswith(DOCUMENT_WORKER_PREFIX)
                worker = Process(
                    name,
                    [
                        "-m",
                        "rag_processor.queue.worker",
                        *(["--no-recordings"] if documents_only else []),
                    ],
                    worker_env,
                    root / f"{name}.log",
                )
                workers.append(worker)
                processes.append(worker)

            def registered() -> bool:
                for worker in workers:
                    if worker.popen.poll() is not None:
                        raise RuntimeError(f"worker exited:\n{worker.tail()}")
                pids = {w.pid for w in Worker.all(connection=client)}
                return {worker.popen.pid for worker in workers} <= pids

            _wait_until("the workers", registered)
            yield System(
                url, access, gateway, workers, stand_ins, redis_server, redis_port
            )
    finally:
        # #CRITICAL: Concurrency: the processes run in sessions of their own, so
        # a second Ctrl-C that cut this short would leave them running.
        # #VERIFY: no stop signal is heard until all of them have ended.
        with uninterrupted():
            # Only what was started here: workers, then gateway and stand-ins.
            for process in reversed(processes):
                process.stop()
            redis_server.terminate()
            try:
                redis_server.wait(10)
            except subprocess.TimeoutExpired:
                redis_server.kill()
            os.sched_setaffinity(0, available)


def serve_stand_ins(doc_port: int, audio_port: int, seconds: float) -> None:
    """Run both stand-ins until the process is stopped.

    Args:
        doc_port (int): Port for Prepare-Doc.
        audio_port (int): Port for Prepare-Audio.
        seconds (float): How long each file takes to process.
    """
    from tests.e2e import stand_ins

    class TimedDoc(stand_ins.StandIn):
        # Prepare-Doc answers the upload when the document is done.
        async def wait_if_held(self, filename: str) -> None:  # noqa: ARG002
            await asyncio.sleep(seconds)

    class TimedAudio(stand_ins.AudioStandIn):
        # Prepare-Audio takes the recording at once and is polled until done.
        def __init__(self, api_key: str) -> None:
            super().__init__(api_key)
            self.submitted: dict[str, float] = {}

        async def wait_if_held(self, filename: str) -> None:
            self.submitted[filename] = time.monotonic()

        def poll(self, job_id: str) -> str:
            if time.monotonic() - self.submitted[self.jobs[job_id]] >= seconds:
                return super().poll(job_id)
            self.statuses[job_id] = "transcribing"
            return "transcribing"

    doc = TimedDoc(DOC_KEY)
    audio = TimedAudio(AUDIO_KEY)
    with (
        stand_ins.serve(stand_ins.doc_app(doc), doc, port=doc_port),
        stand_ins.serve(stand_ins.audio_app(audio), audio, port=audio_port),
    ):
        signal.pause()


# --- Resource use -------------------------------------------------------------


def _process_table() -> dict[int, tuple[int, float, float]]:
    """Read parent, own CPU seconds and reaped children's CPU seconds of all."""
    ticks = os.sysconf("SC_CLK_TCK")
    table: dict[int, tuple[int, float, float]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # The command name is in brackets and may hold spaces.
        fields = stat.rsplit(")", 1)[1].split()
        own = (int(fields[11]) + int(fields[12])) / ticks
        children = (int(fields[13]) + int(fields[14])) / ticks
        table[int(entry.name)] = (int(fields[1]), own, children)
    return table


def _tree(root: int, table: dict[int, tuple[int, float, float]]) -> list[int]:
    members = [root] if root in table else []
    for pid in members:
        members.extend(child for child, row in table.items() if row[0] == pid)
    return members


def _memory_field(path: str, name: str) -> int:
    try:
        text = Path(path).read_text()
    except OSError:
        return 0
    found = re.search(rf"^{name}:\s+(\d+) kB", text, re.MULTILINE)
    return int(found.group(1)) * 1024 if found else 0


def group_bytes(rows: Sequence[dict[str, int]]) -> int:
    """Return the memory of a group of processes from their `smaps_rollup`.

    A container is charged once for each page its processes share. `Pss` does not
    say that: it also divides a page by the processes outside the group that map
    it, such as the other Python programs of this run. So the group counts as its
    private pages and the largest set of shared ones, or its `Pss` if more.

    Args:
        rows (Sequence[dict[str, int]]): For each process, bytes by field name.

    Returns:
        int: Bytes.
    """
    private = sum(r.get("Private_Clean", 0) + r.get("Private_Dirty", 0) for r in rows)
    shared = max(
        (r.get("Shared_Clean", 0) + r.get("Shared_Dirty", 0) for r in rows), default=0
    )
    return max(private + shared, sum(r.get("Pss", 0) for r in rows))


def _rollup(pid: int) -> dict[str, int]:
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text()
    except OSError:
        return {}
    fields = re.findall(r"^(\w+):\s+(\d+) kB", text, re.MULTILINE)
    return {name: int(value) * 1024 for name, value in fields}


def _machine_cpu() -> tuple[float, float]:
    """Return busy and total CPU time of the machine, in ticks."""
    values = [
        int(v) for v in Path("/proc/stat").read_text().split("\n")[0].split()[1:9]
    ]
    idle = values[3] + values[4]
    return float(sum(values) - idle), float(sum(values))


def busy_share(seconds: float = 2.0) -> float:
    """Measure how much of the machine is in use.

    Args:
        seconds (float): How long to watch.

    Returns:
        float: Share of all CPUs that was busy.
    """
    busy, total = _machine_cpu()
    time.sleep(seconds)
    busy_after, total_after = _machine_cpu()
    return (busy_after - busy) / max(total_after - total, 1)


class Sampler(threading.Thread):
    """Watches memory and CPU of the processes, Redis and the queue.

    A process group is a process and everything it started. Its memory counts
    pages shared inside it about once, as a container's memory limit does
    (`group_bytes`).

    Args:
        system (System): What to watch.
    """

    def __init__(self, system: System) -> None:
        super().__init__(daemon=True)
        self.roots = {"gateway": system.gateway.popen.pid}
        self.roots |= {w.name: w.popen.pid for w in system.workers}
        self.roots["stand-ins"] = system.stand_ins.popen.pid
        self.redis = redis.Redis(port=system.redis_port, socket_timeout=5)
        self.peak_bytes: Counter[str] = Counter()
        self.cpu: dict[str, list[tuple[float, float]]] = {}
        self.redis_peak = 0
        self.queue_peak = 0
        self.gateway_main_peak = 0
        self._done = threading.Event()
        self._machine = _machine_cpu()
        self._machine_total = 0.0
        self.sample()

    def sample(self) -> None:
        """Take one reading."""
        now = time.monotonic()
        table = _process_table()
        for name, root in self.roots.items():
            members = _tree(root, table)
            if not members:
                continue
            memory = group_bytes([_rollup(pid) for pid in members])
            self.peak_bytes[name] = max(self.peak_bytes[name], memory)
            # Reaped children are in their parent's total, so short-lived work
            # such as a PDF probe or an RQ job is counted too.
            used = sum(table[pid][1] + table[pid][2] for pid in members)
            self.cpu.setdefault(name, []).append((now, used))
        self.cpu.setdefault("load generator", []).append((now, time.process_time()))
        busy, total = _machine_cpu()
        self._machine_total += busy - self._machine[0]
        self._machine = (busy, total)
        self.cpu.setdefault("machine", []).append(
            (now, self._machine_total / os.sysconf("SC_CLK_TCK"))
        )
        self.gateway_main_peak = max(
            self.gateway_main_peak,
            _memory_field(f"/proc/{self.roots['gateway']}/status", "VmHWM"),
        )
        with contextlib.suppress(redis.RedisError):
            self.redis_peak = max(
                self.redis_peak, self.redis.info("memory")["used_memory_peak"]
            )
            waiting = sum(self.redis.llen(key) for key in QUEUE_KEYS)
            self.queue_peak = max(self.queue_peak, waiting)

    def run(self) -> None:
        """Sample until `stop` is called."""
        while not self._done.wait(SAMPLE_SECONDS):
            self.sample()

    def stop(self) -> None:
        """Take a last reading and end."""
        self._done.set()
        self.join()
        self.sample()

    def longest_gap(self) -> float:
        """Return the longest time between two readings.

        Returns:
            float: Seconds. Long if the sampling thread stalled or died.
        """
        times = [when for when, _ in self.cpu.get("machine", [])]
        gaps = (later - earlier for earlier, later in pairwise(times))
        return max(gaps, default=0.0)

    def busiest(self, name: str) -> float:
        """Return the CPU use of a group over its busiest stretch.

        Args:
            name (str): Group.

        Returns:
            float: CPUs in use.
        """
        return busiest_rate(self.cpu.get(name, []), BUSY_WINDOW_SECONDS)

    def mean(self, name: str) -> float:
        """Return the CPU use of a group over the whole run.

        Args:
            name (str): Group.

        Returns:
            float: CPUs in use.
        """
        points = self.cpu.get(name, [])
        if len(points) < 2:
            return 0.0
        (start, first), (end, last) = points[0], points[-1]
        return (last - first) / (end - start)


# --- Simulated users ----------------------------------------------------------


class Urgency(enum.IntEnum):
    """Why a page wants a turn, as in frontend/src/lib/pacing.ts."""

    ROUTINE = 0  # a poll or a new socket, which only checks
    NEWS = 1  # there has been a change
    NOW = 2  # a user is waiting for it


@dataclass(eq=False)
class Turn:
    """One request that waits for its turn.

    Attributes:
        urgency (Urgency): Why it is wanted.
        taken (asyncio.Future[None]): Done once the turn has come.
    """

    urgency: Urgency
    taken: asyncio.Future[None]


class Pacer:
    """The turns of one user's page, as frontend/src/lib/pacing.ts hands them out.

    Every status request and every new socket of the page waits for a turn:
    at most UI_MAX_PER_MINUTE in any 60 s and UI_MAX_PER_SECOND in any second,
    UI_BURST at once and then one every UI_PACE_SECONDS. What a user waits for
    goes first and is not spread out, only limited. News and routine checks take
    turns while both wait. Checks leave UI_KEPT_FOR_NEWS turns of each minute
    unused, and news and checks together leave UI_KEPT_FOR_USERS. A 429 stops
    them all.
    """

    def __init__(self) -> None:
        self.waiting: list[Turn] = []
        self.taken_at: list[float] = []
        self.pace_at = 0.0
        self.paused_until = 0.0
        self.check_due = False
        self._timer: asyncio.TimerHandle | None = None

    def delay(self, now: float, urgency: Urgency) -> float:
        """Return how long a turn has to wait.

        Args:
            now (float): The time on a monotonic clock.
            urgency (Urgency): Why it is wanted.

        Returns:
            float: Seconds, 0 if it can be taken now.
        """
        self.taken_at = [at for at in self.taken_at if now - at < 60]
        leaves = {
            Urgency.ROUTINE: UI_KEPT_FOR_NEWS,
            Urgency.NEWS: UI_KEPT_FOR_USERS,
            Urgency.NOW: 0,
        }
        delays = [self.paused_until - now]
        for limit, window in (
            (UI_MAX_PER_MINUTE - leaves[urgency], 60),
            (UI_MAX_PER_SECOND, 1),
        ):
            if len(self.taken_at) >= limit:
                delays.append(self.taken_at[-limit] + window - now)
        if urgency is not Urgency.NOW:
            delays.append(self.pace_at - (UI_BURST - 1) * UI_PACE_SECONDS - now)
        return max(0.0, *delays)

    def take(self, now: float) -> None:
        """Count a turn.

        Args:
            now (float): The time on a monotonic clock.
        """
        self.taken_at.append(now)
        ahead = max(self.pace_at, now) + UI_PACE_SECONDS
        self.pace_at = min(ahead, now + UI_BURST * UI_PACE_SECONDS)

    def pause(self, now: float, seconds: float) -> None:
        """Hand out no turns for a while, and no burst when it ends.

        Args:
            now (float): The time on a monotonic clock.
            seconds (float): How long.
        """
        self.paused_until = max(self.paused_until, now + seconds)
        resume = self.paused_until + (UI_BURST - 1) * UI_PACE_SECONDS
        self.pace_at = max(self.pace_at, resume)

    async def note(self, response: httpx.Response) -> None:
        """Pause after a 429, on whatever request it came.

        Args:
            response (httpx.Response): Every answer the page gets.
        """
        if response.status_code != 429:
            return
        try:
            seconds = float(response.headers.get("Retry-After", ""))
        except ValueError:
            seconds = 0.0
        if seconds > 0:
            seconds = min(seconds, UI_MAX_RETRY_AFTER_SECONDS)
        else:
            seconds = UI_RETRY_AFTER_SECONDS
        self.pause(time.monotonic(), seconds)
        if self.waiting:
            self._hand_out()

    def join(self, urgency: Urgency) -> Turn:
        """Start waiting for a turn, which may come at once.

        Args:
            urgency (Urgency): Why it is wanted.

        Returns:
            Turn: To pass to `wait`.
        """
        turn = Turn(urgency, asyncio.get_running_loop().create_future())
        self.waiting.append(turn)
        self._hand_out()
        return turn

    def hurry(self, turn: Turn, urgency: Urgency) -> None:
        """Move a waiting turn up, to the back of those it joins.

        Args:
            turn (Turn): From `join`; nothing happens once it has been taken.
            urgency (Urgency): Why it is wanted now.
        """
        if urgency <= turn.urgency or turn not in self.waiting:
            return
        self.waiting.remove(turn)
        turn.urgency = urgency
        self.waiting.append(turn)
        self._hand_out()

    async def wait(self, turn: Turn) -> None:
        """Wait until the turn has come, or give it up when cancelled.

        Args:
            turn (Turn): From `join`.
        """
        try:
            await turn.taken
        finally:
            if turn in self.waiting:
                self.waiting.remove(turn)

    async def turn(self, urgency: Urgency = Urgency.ROUTINE) -> None:
        """Wait until it is this request's turn.

        Args:
            urgency (Urgency): Why it is wanted.
        """
        await self.wait(self.join(urgency))

    def _place(self, turn: Turn) -> int:
        if turn.urgency is Urgency.NOW:
            return 0
        return 1 if (turn.urgency is Urgency.ROUTINE) == self.check_due else 2

    def _hand_out(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        while True:
            # A request that was given up takes no turn.
            self.waiting = [t for t in self.waiting if not t.taken.done()]
            if not self.waiting:
                return
            now = time.monotonic()
            # The sort is stable: within each place, in the order they came.
            ordered = sorted(self.waiting, key=self._place)
            delays = [self.delay(now, t.urgency) for t in ordered]
            if 0.0 not in delays:
                loop = asyncio.get_running_loop()
                self._timer = loop.call_later(min(delays), self._hand_out)
                return
            turn = ordered[delays.index(0.0)]
            self.waiting.remove(turn)
            self.take(now)
            if turn.urgency is not Urgency.NOW:
                others = any(t.urgency is Urgency.ROUTINE for t in self.waiting)
                self.check_due = turn.urgency is Urgency.NEWS and others
            turn.taken.set_result(None)


class Load:
    """The users and everything they observed.

    Args:
        args (argparse.Namespace): The command line.
        system (System): What they use.
    """

    def __init__(self, args: argparse.Namespace, system: System) -> None:
        self.args = args
        self.system = system
        self.plan = plan_uploads(
            args.users,
            args.files,
            large_share=args.large_share,
            per_upload=args.files_per_upload,
            seed=args.seed,
        )
        self.content = {
            name: make_content(kind, args.seed) for name, kind in KINDS.items()
        }
        self.errors: Counter[str] = Counter()
        self.job_failures: Counter[str] = Counter()
        self.jobs: dict[str, tuple[str, float | None]] = {}
        self.accepted = 0
        self.upload_all: list[float] = []
        self.upload_large: list[float] = []
        self.screen_live: list[float] = []
        self.screen_polled: list[float] = []
        self.event_delay: list[float] = []
        self.events_expected = 0
        self.events_missed = 0
        self.status_requests = 0
        self.job_seconds: list[float] = []
        self.lag: list[float] = []
        self.lag_uploading: list[float] = []
        self.sessions = 0
        self.peak_sessions = 0
        self.uploading = 0
        self.peak_uploading = 0
        self.first_upload = 0.0
        self.last_upload = 0.0

    async def run(self) -> None:
        """Let every user do their uploads and follow them to the end."""
        rng = random.Random(self.args.seed)
        await asyncio.gather(
            *(
                self._user(number, requests, rng.uniform(0, self.args.ramp_up))
                for number, requests in enumerate(self.plan)
            )
        )

    async def _user(
        self, number: int, requests: list[list[PlannedFile]], start: float
    ) -> None:
        await asyncio.sleep(start)
        rng = random.Random(f"{self.args.seed}-{number}")
        token = self.system.access.token(
            f"load-user-{number:03d}@example.com", lifetime_seconds=TOKEN_SECONDS
        )
        headers = {
            "Cf-Access-Jwt-Assertion": token,
            "X-Forwarded-For": client_address(number, self.args.users_per_address),
        }
        pacer = Pacer()
        async with self._client(headers) as client:
            client.event_hooks = {"response": [pacer.note]}
            self.sessions += 1
            self.peak_sessions = max(self.peak_sessions, self.sessions)
            # The upload page asks whether the service is up for as long as it is
            # open.
            health = asyncio.create_task(self._check_health(client))
            try:
                # What the page asks for when it opens.
                await self._get(client, "/api/v1/user/me", "page")
                await self._get(client, "/api/v1/ingest/limits", "page")
                live = number < self.args.ws_listeners
                followers: list[asyncio.Task[None]] = []
                for index, files in enumerate(requests):
                    if index:
                        pause = rng.uniform(0.5, 1.5) * self.args.think_seconds
                        await asyncio.sleep(pause)
                    batch_id = await self._upload(client, files)
                    if batch_id is None:
                        continue
                    view = BatchView(batch_id, live=live, uploaded_at=time.time())
                    follow = self._follow(client, view, headers, pacer)
                    followers.append(asyncio.create_task(follow))
                await asyncio.gather(*followers)
            finally:
                await self._stop(health, "health")
                self.sessions -= 1

    async def _stop(self, task: asyncio.Task[None], what: str) -> None:
        """End a task that runs until told to, and count what it died of."""
        task.cancel()
        # Unlike awaiting the task, this does not swallow our own cancellation.
        for result in await asyncio.gather(task, return_exceptions=True):
            if isinstance(result, Exception):
                self.errors[f"{what}: {type(result).__name__}"] += 1

    def _client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.system.url,
            headers=headers,
            # The limits of the UI are on each request as a whole, around the call.
            timeout=httpx.Timeout(UI_UPLOAD_TIMEOUT_SECONDS),
            trust_env=False,
        )

    async def _check_health(self, client: httpx.AsyncClient) -> None:
        while True:
            await self._get(client, "/health/ready", "health")
            await asyncio.sleep(UI_HEALTH_POLL_SECONDS)

    async def _get(
        self, client: httpx.AsyncClient, path: str, what: str
    ) -> httpx.Response | None:
        """Ask for something as the web UI does, and count what goes wrong.

        Returns:
            httpx.Response | None: The answer whatever its status, or None if
            none came in time.
        """
        try:
            async with asyncio.timeout(UI_REQUEST_TIMEOUT_SECONDS):
                response = await client.get(path)
        except (httpx.HTTPError, TimeoutError) as exc:
            self.errors[f"{what}: {type(exc).__name__}"] += 1
            return None
        if response.status_code != 200:
            self.errors[f"{what}: {describe_status(response)}"] += 1
        return response

    async def _upload(
        self, client: httpx.AsyncClient, files: list[PlannedFile]
    ) -> str | None:
        parts = [
            ("files", (f.name, self.content[f.kind.name], f.kind.mime_type))
            for f in files
        ]
        # One key for all attempts, as the UI does.
        key = str(uuid.uuid4())
        # #CRITICAL: Data Integrity: a 10 MB upload that does not get in must
        # not drop out of the percentile, or the slowest ones improve the figure.
        # #VERIFY: every such request leaves one sample, infinite on failure.
        alone = len(files) == 1 and files[0].kind.large
        taken = math.inf
        batch_id: str | None = None
        began = time.perf_counter()
        for _ in range(UPLOAD_ATTEMPTS):
            self.first_upload = self.first_upload or time.time()
            self.uploading += 1
            self.peak_uploading = max(self.peak_uploading, self.uploading)
            started = time.perf_counter()
            try:
                async with asyncio.timeout(UI_UPLOAD_TIMEOUT_SECONDS):
                    response = await client.post(
                        "/api/v1/ingest",
                        files=parts,
                        data={"priority": "normal"},
                        headers={"Idempotency-Key": key},
                    )
            except (httpx.HTTPError, TimeoutError) as exc:
                self.errors[f"upload: {type(exc).__name__}"] += 1
                break
            finally:
                self.uploading -= 1
            if response.status_code == 201:
                body = response.json()
                self.last_upload = time.time()
                self.accepted += len(body["jobs"])
                for rejected in body["rejected"]:
                    self.errors[f"upload: file rejected: {rejected['reason']}"] += 1
                self.upload_all.append(time.perf_counter() - started)
                if body["jobs"]:
                    # Includes the wait after a 429: the user sat through it.
                    taken = time.perf_counter() - began
                batch_id = str(body["batch_id"])
                break
            self.errors[f"upload: {describe_status(response)}"] += 1
            if response.status_code != 429:
                break
            await asyncio.sleep(float(response.headers.get("Retry-After", "60")))
        if alone:
            self.upload_large.append(taken)
        return batch_id

    async def _status(self, view: BatchView, client: httpx.AsyncClient) -> None:
        self.status_requests += 1
        response = await self._get(client, f"/api/v1/batch/{view.batch_id}", "status")
        if response is None or response.status_code != 200:
            view.failed = True
            # The page stops asking when asking again cannot help.
            view.stopped = (
                response is not None and response.status_code in FINAL_STATUSES
            )
            return
        view.failed = False
        body = response.json()
        delays = view.update(body, time.time())
        (self.screen_live if view.live else self.screen_polled).extend(delays)
        for job in body["jobs"]:
            done = job["completed_at"]
            finished = _timestamp(done) if done else None
            known = self.jobs.get(job["job_id"], ("", None))[0]
            if job["status"] in FINISHED_JOB and known not in FINISHED_JOB:
                if job["status"] == "failed":
                    self.job_failures[str(job["error_code"])] += 1
                if finished and job["started_at"]:
                    self.job_seconds.append(finished - _timestamp(job["started_at"]))
            self.jobs[job["job_id"]] = (job["status"], finished)

    async def _follow(
        self,
        client: httpx.AsyncClient,
        view: BatchView,
        headers: dict[str, str],
        pacer: Pacer,
    ) -> None:
        """Follow a batch as its status panel does, until there is no more to see.

        The panel asks on a fixed interval, however often events make it ask in
        between: every 5 s, or every 30 s while its socket is connected and the
        last request succeeded. Each request waits for the page's turn, and what
        asks for one meanwhile is served by it.
        """
        wake = asyncio.Event()
        link = Link()
        timer = Interval()
        socket_task: asyncio.Task[None] | None = None

        wanted = Urgency.ROUTINE
        queued: Turn | None = None
        # Something wants the status now. A lost socket only changes the interval.
        asking = False

        def ask_again(urgency: Urgency) -> None:
            nonlocal wanted, asking
            wanted = max(wanted, urgency)
            asking = True
            wake.set()
            if queued is not None:
                pacer.hurry(queued, urgency)

        async def ask(urgency: Urgency = Urgency.ROUTINE) -> None:
            nonlocal wanted, queued, asking
            queued = pacer.join(max(urgency, wanted))
            try:
                await pacer.wait(queued)
            finally:
                queued = None
            # Sent now, so it serves all that asked while it waited.
            wake.clear()
            wanted, asking = Urgency.ROUTINE, False
            await self._status(view, client)
            # A poll that fell due meanwhile is left out, as the panel does.
            timer.tick(time.monotonic())

        try:
            await ask(Urgency.NOW)
            while not view.finished and not view.stopped:
                # The page connects only once it has had an answer.
                if view.live and view.answered and socket_task is None:
                    listen = self._listen(view, headers, link, ask_again, wake, pacer)
                    socket_task = asyncio.create_task(listen)
                slow = link.connected and not view.failed
                period = UI_LIVE_POLL_SECONDS if slow else UI_POLL_SECONDS
                try:
                    await asyncio.wait_for(
                        wake.wait(), timer.wait(period, time.monotonic())
                    )
                except TimeoutError:
                    pass
                else:
                    if not asking:
                        wake.clear()
                        continue
                await ask()
            if link.connected and view.finished:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(link.last_event.wait(), LAST_EVENT_SECONDS)
            # A socket that closed by itself is already among the errors.
            if link.connected and link.connected_at is not None:
                expected = view.finished_after(link.connected_at)
                self.events_expected += len(expected)
                missed = len(expected - link.received)
                self.events_missed += missed
                if missed:
                    self.errors["websocket: event missed"] += missed
        finally:
            if socket_task is not None:
                await self._stop(socket_task, "websocket")

    async def _listen(
        self,
        view: BatchView,
        headers: dict[str, str],
        link: Link,
        ask_again: Callable[[Urgency], None],
        changed: asyncio.Event,
        pacer: Pacer,
    ) -> None:
        """Hold the panel's socket until it closes or the panel is done with it."""
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus, WebSocketException

        url = f"{self.system.url.replace('http', 'ws', 1)}/ws/batch/{view.batch_id}"
        pending: asyncio.Task[None] | None = None

        async def ask_later() -> None:
            nonlocal pending
            await asyncio.sleep(UI_EVENT_DELAY_SECONDS)
            pending = None
            ask_again(Urgency.NEWS)

        async def ping(socket_: Any) -> None:
            while True:
                await asyncio.sleep(UI_PING_SECONDS)
                await socket_.send(json.dumps({"type": "ping"}))

        # The server counts a new socket as a request.
        await pacer.turn()
        try:
            async with connect(
                url, additional_headers=headers, proxy=None, open_timeout=30
            ) as socket_:
                pinger = asyncio.create_task(ping(socket_))
                try:
                    async for raw in socket_:
                        arrived = time.time()
                        message = json.loads(raw)
                        if message.get("type") == "connected":
                            link.connected, link.connected_at = True, arrived
                            ask_again(Urgency.ROUTINE)
                        if message.get("type") == "ping":
                            await socket_.send(json.dumps({"type": "pong"}))
                        event = message.get("event_type")
                        if event is None:
                            continue
                        if event in STATUS_EVENTS:
                            self.event_delay.append(
                                arrived - _timestamp(message["timestamp"])
                            )
                        if event in {"job_completed", "job_failed"}:
                            link.received.add(message["job_id"])
                        if event in {"batch_completed", "batch_failed"}:
                            link.last_event.set()
                        if pending is None:
                            pending = asyncio.create_task(ask_later())
                    self.errors[f"websocket: closed {socket_.close_code}"] += 1
                finally:
                    tasks = [t for t in (pinger, pending) if t is not None]
                    for task in tasks:
                        task.cancel()
                    for result in await asyncio.gather(*tasks, return_exceptions=True):
                        if isinstance(result, Exception):
                            self.errors[f"websocket: {type(result).__name__}"] += 1
        except InvalidStatus as exc:
            # A refused handshake, for example by the rate limiter.
            self.errors[f"websocket: HTTP {exc.response.status_code}"] += 1
        except (OSError, TimeoutError, WebSocketException) as exc:
            self.errors[f"websocket: {type(exc).__name__}"] += 1
        finally:
            # The panel polls every 5 s again if the connection is lost. It does
            # not ask at once.
            link.connected = False
            changed.set()


@dataclass
class Link:
    """What one panel's WebSocket has seen.

    Attributes:
        connected (bool): Whether it is open and the server has greeted it.
        connected_at (float | None): When the server greeted it.
        received (set[str]): Jobs whose finishing it was told about.
        last_event (asyncio.Event): Set once the batch's last event arrived.
    """

    connected: bool = False
    connected_at: float | None = None
    received: set[str] = field(default_factory=set)
    last_event: asyncio.Event = field(default_factory=asyncio.Event)


class Interval:
    """When a `setInterval` of the status page next fires."""

    def __init__(self) -> None:
        self.period = 0.0
        self.due = 0.0

    def wait(self, period: float, now: float) -> float:
        """Return how long until it fires. A new period starts it over.

        Args:
            period (float): Seconds between firings.
            now (float): The time on a monotonic clock.

        Returns:
            float: Seconds, 0 if it is overdue.
        """
        if period != self.period:
            self.period, self.due = period, now + period
        return max(self.due - now, 0.0)

    def tick(self, now: float) -> None:
        """Move past the firings that have happened, which count only once.

        Args:
            now (float): The time on a monotonic clock.
        """
        while self.period and self.due <= now:
            self.due += self.period


class BatchView:
    """What one user's status panel has seen of one batch.

    Args:
        batch_id (str): The batch.
        live (bool): Whether this panel uses a WebSocket.
        uploaded_at (float): When the upload was answered, which is when the
            user began to wait for changes.
    """

    def __init__(self, batch_id: str, *, live: bool, uploaded_at: float) -> None:
        self.batch_id = batch_id
        self.live = live
        self.uploaded_at = uploaded_at
        self.finished = False
        self.failed = False
        self.stopped = False
        self._done_at: dict[str, float] = {}
        self._first = True

    @property
    def answered(self) -> bool:
        """Tell whether a status answer has arrived yet.

        Returns:
            bool: True after the first one.
        """
        return not self._first

    def update(self, body: dict[str, Any], now: float) -> list[float]:
        """Take in a status answer.

        Args:
            body (dict[str, Any]): The batch as the API returns it.
            now (float): When it arrived.

        Returns:
            list[float]: For each job that this answer shows as finished for the
            first time, how long ago it finished. A job that had finished before
            the upload was answered is not a change the user waited for.
        """
        delays: list[float] = []
        for job in body["jobs"]:
            job_id = job["job_id"]
            if job["status"] not in FINISHED_JOB or job_id in self._done_at:
                continue
            done = _timestamp(job["completed_at"])
            self._done_at[job_id] = done
            # A slow first answer keeps the user waiting like any other.
            if not self._first or done > self.uploaded_at:
                delays.append(now - done)
        self._first = False
        self.finished = body["status"] in FINISHED_BATCH
        return delays

    def finished_after(self, moment: float) -> set[str]:
        """List the jobs that finished after a moment.

        Args:
            moment (float): Time in seconds since the epoch.

        Returns:
            set[str]: Job IDs.
        """
        return {job for job, done in self._done_at.items() if done > moment}


# --- Run and report -----------------------------------------------------------


async def _watch(load: Load) -> None:
    """Report progress, and fail if part of the system ends."""
    started = time.monotonic()
    reported = started
    while True:
        await asyncio.sleep(1)
        if dead := load.system.exited():
            raise RuntimeError(f"exited during the run: {', '.join(dead)}")
        if time.monotonic() - reported >= 15:
            reported = time.monotonic()
            done = sum(s in FINISHED_JOB for s, _ in load.jobs.values())
            print(
                f"  {reported - started:5.0f} s: {load.accepted} of "
                f"{load.args.files} files uploaded, {done} seen finished, "
                f"{sum(load.errors.values())} errors",
                file=sys.stderr,
                flush=True,
            )


async def _measure_lag(load: Load) -> None:
    """Note how late this program's own timers fire.

    Everything the users time passes through the same event loop, so a late loop
    adds to the measured latencies. The delays while uploads run are also kept
    by themselves: a long quiet drain would hide them.
    """
    while True:
        started = time.monotonic()
        uploading = load.uploading
        await asyncio.sleep(LAG_SAMPLE_SECONDS)
        late = max(time.monotonic() - started - LAG_SAMPLE_SECONDS, 0.0)
        load.lag.append(late)
        if uploading or load.uploading:
            load.lag_uploading.append(late)


def _worst_lag(load: Load) -> float:
    return max(
        percentile(load.lag, 95) or 0.0, percentile(load.lag_uploading, 95) or 0.0
    )


async def _drive(load: Load, limit_seconds: float) -> None:
    lag = asyncio.create_task(_measure_lag(load))
    users = asyncio.create_task(load.run())
    watch = asyncio.create_task(_watch(load))
    done, _ = await asyncio.wait(
        {users, watch}, timeout=limit_seconds, return_when=asyncio.FIRST_COMPLETED
    )
    for task in (users, watch, lag):
        task.cancel()
    results = await asyncio.gather(users, watch, return_exceptions=True)
    with contextlib.suppress(asyncio.CancelledError):
        await lag
    if not done:
        load.errors[f"run: not finished within {limit_seconds:.0f} s"] += 1
    for result in results:
        if isinstance(result, Exception):
            load.errors[f"run: {type(result).__name__}: {result}"] += 1
    # One may have ended after the watch last looked.
    stopped = any(error.startswith("run:") for error in load.errors)
    if not stopped and (dead := load.system.exited()):
        load.errors[f"run: exited: {', '.join(dead)}"] += 1


def _log_errors(root: Path) -> Counter[str]:
    """Count error entries in the gateway's and workers' logs."""
    counts: Counter[str] = Counter()
    for log in (*root.glob("gateway.log"), *root.glob("worker-*.log")):
        found = sum(
            bool(re.search(r'"level": ?"(error|critical)"|^ERROR|^Traceback', line))
            for line in log.read_text(errors="replace").splitlines()
        )
        if found:
            counts[f"log: error entries in {log.name}"] += found
    return counts


def measure(load: Load, sampler: Sampler, busy_before: float) -> Measured:
    """Collect the figures the targets are judged by.

    Args:
        load (Load): What the users observed.
        sampler (Sampler): What the processes used.
        busy_before (float): Share of the machine in use before the run.

    Returns:
        Measured: The figures.
    """
    finished = [done for _, done in load.jobs.values() if done]
    completed = sum(status == "completed" for status, _ in load.jobs.values())
    failed_requests = sum(
        count
        for name, count in load.errors.items()
        if not name.startswith(("log:", "run:"))
    )
    lost_files = load.args.files - completed
    return Measured(
        users=load.args.users,
        files=load.args.files,
        problems=run_problems(
            list(load.errors),
            lost_files=lost_files,
            files=load.args.files,
            busy_before=busy_before,
            machine_busiest=sampler.busiest("machine"),
            cpus=len(os.sched_getaffinity(0)),
            lag=_worst_lag(load),
            sample_gap=sampler.longest_gap(),
        ),
        upload_large=load.upload_large,
        screen_live=load.screen_live,
        event_delay=load.event_delay,
        peak_sessions=load.peak_sessions,
        failed_requests=failed_requests,
        completed_jobs=completed,
        lost_files=lost_files,
        processing_window=max(finished, default=load.first_upload) - load.first_upload,
        gateway_cpu_busiest=sampler.busiest("gateway"),
        gateway_cpu_mean=sampler.mean("gateway"),
        gateway_peak_bytes=sampler.peak_bytes["gateway"],
    )


def report(load: Load, sampler: Sampler, busy_before: float) -> str:
    """Write the result of a run as Markdown.

    Args:
        load (Load): What the users observed.
        sampler (Sampler): What the processes used.
        busy_before (float): Share of the machine in use before the run.

    Returns:
        str: The report.
    """
    args = load.args
    m = measure(load, sampler, busy_before)
    finished = [done for _, done in load.jobs.values() if done]
    drain = max(finished, default=load.last_upload) - load.last_upload
    # With jobs still waiting there is no drain time yet.
    drained = 0 < load.accepted <= len(finished)
    workers = _worker_names(args)
    cpus = len(os.sched_getaffinity(0))
    other = [
        ("Files accepted / completed", f"{load.accepted} / {m.completed_jobs}"),
        (
            "Queue drain time after the last upload",
            f"{drain:.1f} s" if drained else "not drained",
        ),
        ("Most jobs waiting in the queue", str(sampler.queue_peak)),
        ("Time a worker had a job, started to completed", _spread(load.job_seconds)),
        ("Upload request that succeeded, all sizes", _spread(load.upload_all)),
        ("Most uploads in progress at once", str(load.peak_uploading)),
        ("Status event over the WebSocket", _spread(load.event_delay)),
        (
            "Finish events expected / missed",
            f"{load.events_expected} / {load.events_missed}",
        ),
        ("Finish seen on screen, polling only", _spread(load.screen_polled)),
        ("Status requests", str(load.status_requests)),
        (
            "Gateway memory, main process peak RSS",
            f"{sampler.gateway_main_peak / MIB:.0f} MB",
        ),
        (
            "Worker memory, peak (largest / all)",
            (
                f"{max(sampler.peak_bytes[w] for w in workers) / MIB:.0f} MB / "
                f"{sum(sampler.peak_bytes[w] for w in workers) / MIB:.0f} MB"
            ),
        ),
        ("Redis memory, peak", f"{sampler.redis_peak / MIB:.1f} MB"),
        (
            f"CPUs in use, busiest {BUSY_WINDOW_SECONDS:.0f} s (of {cpus})",
            (
                f"machine {sampler.busiest('machine'):.1f}, "
                f"load generator {sampler.busiest('load generator'):.1f}, "
                f"workers {sum(sampler.busiest(w) for w in workers):.1f}, "
                f"stand-ins {sampler.busiest('stand-ins'):.1f}"
            ),
        ),
        ("Machine CPU in use before the run", f"{busy_before:.0%}"),
        (
            "Load generator running late, p95 (all run / while uploading)",
            (
                f"{_seconds(percentile(load.lag, 95))} / "
                f"{_seconds(percentile(load.lag_uploading, 95))}"
            ),
        ),
    ]
    errors = load.errors + Counter(
        {f"job failed: {code}": n for code, n in load.job_failures.items()}
    )
    pinned = (
        f", {args.gateway_cpus} of them for the gateway alone"
        if 0 < args.gateway_cpus < cpus
        else ""
    )
    settings = (
        f"{args.users} users, {args.files} files ({args.large_share:.0%} of them "
        f"10 MB), {args.workers} worker(s) and {args.document_workers} for "
        f"documents only, {args.processing_seconds} s processing "
        f"per file, {min(args.ws_listeners, args.users)} users with a WebSocket "
        f"and {max(args.users - args.ws_listeners, 0)} without, "
        f"users start over {args.ramp_up:.0f} s, {args.users_per_address} user(s) "
        f"per client address, {cpus} CPUs{pinned}."
    )
    warning = ""
    if m.problems:
        warning += (
            f"\n**Caution:** do not use these figures: {'; '.join(m.problems)}.\n"
        )
    if m.reduced_load:
        warning += (
            f"\n**Reduced load:** the targets speak of {TARGET_USERS} users and "
            f"{TARGET_FILES_PER_HOUR:,} files; this run had {args.users} and "
            f"{args.files}.\n"
        )
    return "\n".join(
        [
            "# Load test result",
            "",
            f"{datetime.now(tz=UTC):%Y-%m-%d %H:%M} UTC. {settings}",
            warning,
            "## Targets (tech spec section 7)",
            "",
            markdown_table(("Measure", "Target", "Measured", "Result"), target_rows(m)),
            "",
            "## Other figures",
            "",
            markdown_table(("Figure", "Value"), other),
            "",
            "## Errors",
            "",
            markdown_table(
                ("Type", "Count"),
                [(name, str(count)) for name, count in errors.most_common()],
            )
            if errors
            else "None.",
            "",
        ]
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Read the command line.

    Args:
        argv (list[str] | None): Arguments. Defaults to `sys.argv`.

    Returns:
        argparse.Namespace: The settings of the run.
    """
    parser = argparse.ArgumentParser(description="Load test the upload gateway.")
    add = parser.add_argument
    add("--users", type=int, default=TARGET_USERS, help="default %(default)s")
    add("--files", type=int, default=TARGET_FILES_PER_HOUR, help="in total")
    add(
        "--workers",
        type=int,
        default=2,
        help="RQ workers for all queues (default %(default)s, as in compose)",
    )
    add(
        "--document-workers",
        type=int,
        default=1,
        help="RQ workers that take no recordings (default %(default)s, as in compose)",
    )
    add(
        "--processing-seconds",
        type=float,
        default=2.0,
        help="time a stand-in takes for each file (default %(default)s)",
    )
    add(
        "--ws-listeners",
        type=int,
        help="users whose pages get a WebSocket (default: all, as the web UI "
        "does); the others ask about every batch every 5 s",
    )
    add("--files-per-upload", type=int, default=5, help="small files per request")
    add("--large-share", type=float, default=0.1, help="share of 10 MB files")
    add("--users-per-address", type=int, default=1, help="users behind one address")
    add("--ramp-up", type=float, default=30.0, help="seconds until all have started")
    add("--think-seconds", type=float, default=5.0, help="mean pause between uploads")
    add(
        "--gateway-cpus",
        type=int,
        default=1,
        help="CPUs for the gateway and its children alone; 0: no limit "
        "(compose allows 1)",
    )
    add("--timeout", type=float, help="give up after this many seconds")
    add("--seed", type=int, default=1)
    add("--log-level", default="WARNING", help="of the gateway and workers")
    add("--report", type=Path, help="also write the result to this file")
    add("--work-dir", type=Path, help="parent of the run's data and logs")
    add("--keep", action="store_true", help="keep the run's data and logs")
    add("--serve-stand-ins", nargs=2, type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    for name in ("users", "files", "workers", "files_per_upload", "users_per_address"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be at least 1")
    if args.document_workers < 0:
        parser.error("--document-workers must not be negative")
    if args.ws_listeners is None:
        args.ws_listeners = args.users
    if args.files < args.users:
        parser.error("--files must be at least --users, so that everyone uploads")
    if not 0 <= args.large_share <= 1:
        parser.error("--large-share must be between 0 and 1")
    if args.timeout is None:
        # Twice what the workers need, with room for audio, which is first asked
        # about after 2 s.
        per_file = max(args.processing_seconds, 2.5)
        args.timeout = 2 * args.files * per_file / args.workers + args.ramp_up + 300
    return args


def _interrupt(*_: object) -> None:
    # One is enough: a second one would cut short the cleaning up that follows.
    _set_stop_signals(signal.SIG_IGN)
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    """Run the load test.

    Args:
        argv (list[str] | None): Arguments. Defaults to `sys.argv`.

    Returns:
        int: Exit code.
    """
    args = parse_args(argv)
    # For tests.e2e, and so that no developer's .env configures the run.
    sys.path.insert(0, str(PROJECT_ROOT))
    os.environ["RAG_PROCESSOR_ENV_FILE"] = ""
    if args.serve_stand_ins:
        doc_port, audio_port = args.serve_stand_ins
        serve_stand_ins(doc_port, audio_port, args.processing_seconds)
        return 0

    # So that Ctrl-C, `kill` and a closed terminal all stop what is started here.
    _set_stop_signals(_interrupt)
    if args.work_dir:
        args.work_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="rag-load-", dir=args.work_dir))
    failed = True
    try:
        busy_before = busy_share()
        with running_system(args, root) as system:
            load = Load(args, system)
            sampler = Sampler(system)
            sampler.start()
            try:
                asyncio.run(_drive(load, args.timeout))
            finally:
                sampler.stop()
        # The processes have stopped, so their logs are complete.
        load.errors.update(_log_errors(root))
        text = report(load, sampler, busy_before)
        print(text)
        if args.report:
            args.report.write_text(text, encoding="utf-8")
        completed = sum(status == "completed" for status, _ in load.jobs.values())
        failed = bool(load.errors) or completed != args.files
    finally:
        # Uploads and results are large; the logs are kept when something failed.
        if not args.keep:
            for data in ("uploads", "results", "redis"):
                shutil.rmtree(root / data, ignore_errors=True)
        if args.keep or failed:
            print(f"Logs are in {root}", file=sys.stderr)
        else:
            shutil.rmtree(root, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted; what this run started has been stopped.", file=sys.stderr)
        sys.exit(130)
