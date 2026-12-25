"""Starts the whole system for the end-to-end tests.

A real Redis, the real gateway (`uvicorn rag_processor.main:app`) and the real
worker (`python -m rag_processor.queue.worker`), each in its own process, with
`config/pipelines.yaml` as shipped. Prepare-Doc, Prepare-Audio and Cloudflare
Access are stand-ins on loopback ports.

Redis is taken from the first of these that applies:

1. `E2E_REDIS_URL`, for example `redis://127.0.0.1:6390/0`. Nothing is flushed.
   Use a server of its own; one with waiting jobs or a worker is refused.
2. A throwaway server, if `redis-server` is installed.

Without either, the tests are skipped. Set `E2E_REQUIRE_REDIS=1` (as CI does) to
make that a failure instead.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TypeVar
from urllib.parse import unquote, urlsplit

import httpx
import pytest
import redis
from rq import Queue, Worker

from rag_processor.queue.client import QUEUE_DEFAULT, QUEUE_HIGH, QUEUE_LOW
from tests.e2e import stand_ins
from tests.e2e.access import AUDIENCE, TEAM_DOMAIN, LocalAccess, serve_access

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ACCESS_HEADER = "Cf-Access-Jwt-Assertion"
POLL_SECONDS = 0.05
# Generous, because it only ends a run that has already gone wrong.
WAIT_SECONDS = 30.0

DOC_KEY = "e2e-doc-key"
AUDIO_KEY = "e2e-audio-key"

_T = TypeVar("_T")


# Not `def wait_for[T]`: the project still supports Python 3.11.
def wait_for(  # noqa: UP047
    what: str, check: Callable[[], _T | None], timeout: float = WAIT_SECONDS
) -> _T:
    """Poll until a check returns something true.

    Args:
        what (str): What is awaited, for the failure message.
        check (Callable[[], _T | None]): Returns a true value once it has happened.
        timeout (float): Seconds to give it.

    Returns:
        _T: The true value.
    """
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= deadline:
            pytest.fail(f"Timed out after {timeout:.0f} s waiting for {what}")
        time.sleep(POLL_SECONDS)


# --- Redis ------------------------------------------------------------------


@dataclass(frozen=True)
class RedisAddress:
    """Where the Redis for this run is.

    Attributes:
        host (str): Host name.
        port (int): Port.
        password (str): Password, or empty.
        db (int): Database number.
    """

    host: str
    port: int
    password: str = ""
    db: int = 0

    def client(self) -> redis.Redis:
        """Open a client that returns bytes, as RQ needs.

        Returns:
            redis.Redis: The client.
        """
        return redis.Redis(
            host=self.host,
            port=self.port,
            password=self.password or None,
            db=self.db,
            socket_connect_timeout=2,
            socket_timeout=5,
        )

    def answers(self) -> bool:
        """Tell whether the server replies to PING.

        Returns:
            bool: True if it does.
        """
        try:
            with self.client() as client:
                return bool(client.ping())
        except redis.RedisError:
            return False


def _no_redis(reason: str) -> NoReturn:
    """Skip, or fail where a Redis is mandatory.

    # #CRITICAL: Data Integrity: a CI job whose Redis did not come up must not
    # turn green by skipping every test.
    # #VERIFY: the CI job sets E2E_REQUIRE_REDIS=1.

    Args:
        reason (str): What is missing.
    """
    if os.environ.get("E2E_REQUIRE_REDIS", "") not in {"", "0"}:
        pytest.fail(f"E2E_REQUIRE_REDIS is set, but {reason}", pytrace=False)
    pytest.skip(f"end-to-end tests need a real Redis: {reason}")


def _refuse_redis_in_use(address: RedisAddress) -> None:
    """Fail if the Redis has jobs waiting or a worker registered.

    # #CRITICAL: Data Integrity: the test worker takes jobs from whatever Redis
    # it is given, and the stand-ins "complete" them with made-up results.
    # #VERIFY: refuse a Redis that a worker or a backlog shows to be in use.

    Args:
        address (RedisAddress): The server named by `E2E_REDIS_URL`.
    """
    queues = (QUEUE_HIGH, QUEUE_DEFAULT, QUEUE_LOW)
    with address.client() as client:
        waiting = sum(Queue(name, connection=client).count for name in queues)
        workers = len(Worker.all(connection=client))
    if waiting or workers:
        pytest.fail(
            f"E2E_REDIS_URL is in use ({waiting} jobs waiting, {workers} workers). "
            "Use a Redis of its own.",
            pytrace=False,
        )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(scope="package")
def stop_on_sigterm() -> Iterator[None]:
    """Make SIGTERM end the run like Ctrl-C, so that the teardown still happens.

    Python's default for SIGTERM (from `timeout`, `kill` or an IDE's stop button)
    ends pytest at once and would leave the gateway, the worker and Redis running.

    Yields:
        None: While the handler is installed.
    """

    def interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.fixture(scope="package")
def redis_address(
    stop_on_sigterm: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[RedisAddress]:
    """Provide a real Redis.

    Args:
        stop_on_sigterm (None): So that a private server is stopped on SIGTERM.
        tmp_path_factory (pytest.TempPathFactory): For a private server's files.

    Yields:
        RedisAddress: Where it listens.
    """
    url = os.environ.get("E2E_REDIS_URL")
    if url:
        parts = urlsplit(url)
        address = RedisAddress(
            parts.hostname or "127.0.0.1",
            parts.port or 6379,
            unquote(parts.password or ""),
            int(parts.path.lstrip("/") or 0),
        )
        if not address.answers():
            _no_redis(f"nothing answers at {address.host}:{address.port}")
        _refuse_redis_in_use(address)
        yield address
        return

    binary = shutil.which("redis-server")
    if binary is None:
        _no_redis("E2E_REDIS_URL is not set and redis-server is not installed")
    address = RedisAddress("127.0.0.1", _free_port())
    directory = tmp_path_factory.mktemp("redis")
    with (directory / "redis.log").open("wb") as output:
        server = subprocess.Popen(  # noqa: S603 - fixed arguments, found on PATH
            [
                binary,
                *("--port", str(address.port), "--bind", address.host),
                *("--dir", str(directory), "--save", "", "--appendonly", "no"),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        wait_for("redis-server to start", address.answers, timeout=10)
        yield address
    finally:
        server.terminate()
        server.wait(10)


# --- Gateway and worker -----------------------------------------------------


class Process:
    """A program of the system under test, with its output in a file.

    Args:
        name (str): Name used in failure reports.
        arguments (list[str]): Arguments to the Python interpreter.
        env (dict[str, str]): Its whole environment.
        log (Path): Where its output goes.
    """

    def __init__(
        self, name: str, arguments: list[str], env: dict[str, str], log: Path
    ) -> None:
        self.name = name
        self.log = log
        with log.open("wb") as output:
            self.popen = subprocess.Popen(  # noqa: S603 - our own modules
                [sys.executable, *arguments],
                cwd=PROJECT_ROOT,
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def tail(self, lines: int = 60) -> str:
        """Return the end of the output.

        Args:
            lines (int): How many lines.

        Returns:
            str: The last lines.
        """
        return "\n".join(self.log.read_text(errors="replace").splitlines()[-lines:])

    def check_running(self) -> None:
        """Fail the test if the process has exited."""
        if self.popen.poll() is not None:
            pytest.fail(
                f"{self.name} exited with {self.popen.returncode}:\n{self.tail()}"
            )

    def stop(self) -> None:
        """Stop the process and whatever it started.

        # #EDGE: Concurrency: RQ runs each job in a process group of its own,
        # which a signal to the worker's group does not reach. The first SIGTERM
        # lets a running job finish; the second makes the worker kill it.
        # #VERIFY: a test that fails while a job is running leaves no process.
        """
        # More than a second apart, or RQ ignores the second one.
        for signum in (signal.SIGTERM, signal.SIGTERM, signal.SIGKILL):
            with suppress(ProcessLookupError):
                os.killpg(self.popen.pid, signum)
            with suppress(subprocess.TimeoutExpired):
                self.popen.wait(5)
                return


@dataclass
class Stack:
    """The running system.

    Attributes:
        url (str): Base URL of the gateway.
        doc (stand_ins.StandIn): Prepare-Doc.
        audio (stand_ins.AudioStandIn): Prepare-Audio.
        access (LocalAccess): Issues the users' tokens.
        processes (list[Process]): Gateway and worker.
    """

    url: str
    doc: stand_ins.StandIn
    audio: stand_ins.AudioStandIn
    access: LocalAccess
    processes: list[Process]

    def client(self, token: str | None) -> httpx.Client:
        """Open an HTTP client that signs in with a token.

        Args:
            token (str | None): Cloudflare Access JWT, or None for no token.

        Returns:
            httpx.Client: Client for the gateway.
        """
        headers = {ACCESS_HEADER: token} if token else {}
        # trust_env off: a developer's proxy settings must not apply here.
        return httpx.Client(
            base_url=self.url, headers=headers, timeout=15, trust_env=False
        )

    def check_running(self) -> None:
        """Fail the test if the gateway or the worker has exited."""
        for process in self.processes:
            process.check_running()


def _clean_environment() -> dict[str, str]:
    """Copy the environment without anything that would configure the system.

    Returns:
        dict[str, str]: Environment with no application, service or proxy settings.
    """
    clean = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("RAG_PROCESSOR_", "PREPARE_", "SENTRY_"))
        and not name.upper().endswith("_PROXY")
    }
    # The processes run in the repository root, where a developer's .env would
    # otherwise configure them. Empty reads no file (as in tests/conftest.py).
    return clean | {"RAG_PROCESSOR_ENV_FILE": ""}


def _wait_until_ready(url: str, gateway: Process) -> None:
    def ready() -> bool:
        gateway.check_running()
        try:
            response = httpx.get(f"{url}/health/ready", timeout=2, trust_env=False)
        except httpx.TransportError:
            return False
        if response.status_code != 200:
            return False
        # Live events published before the bridge subscribed would be lost.
        checks = {c["name"]: c["healthy"] for c in response.json()["checks"]}
        return bool(checks.get("redis") and checks.get("event_bridge"))

    wait_for("the gateway to be ready", ready)


@pytest.fixture(scope="package")
def stack(
    redis_address: RedisAddress, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Stack]:
    """Start the stand-ins, the gateway and the worker once for all tests.

    Args:
        redis_address (RedisAddress): The Redis to use.
        tmp_path_factory (pytest.TempPathFactory): For uploads, results and logs.

    Yields:
        Stack: The running system.
    """
    root = tmp_path_factory.mktemp("stack")
    shared = _clean_environment() | {
        "RAG_PROCESSOR_REDIS_HOST": redis_address.host,
        "RAG_PROCESSOR_REDIS_PORT": str(redis_address.port),
        "RAG_PROCESSOR_REDIS_PASSWORD": redis_address.password,
        "RAG_PROCESSOR_REDIS_DB": str(redis_address.db),
        "RAG_PROCESSOR_UPLOAD_DIR": str(root / "uploads"),
        "RAG_PROCESSOR_RESULT_DIR": str(root / "results"),
        "RAG_PROCESSOR_ENQUEUE_ENABLED": "true",
        "RAG_PROCESSOR_LOG_LEVEL": "INFO",
    }
    doc = stand_ins.StandIn(DOC_KEY)
    audio = stand_ins.AudioStandIn(AUDIO_KEY)
    processes: list[Process] = []
    with (
        stand_ins.serve(stand_ins.doc_app(doc), doc),
        stand_ins.serve(stand_ins.audio_app(audio), audio),
        serve_access(tmp_path_factory.mktemp("access")) as access,
    ):
        port = _free_port()
        gateway_env = shared | {
            # Refuses to start unless authentication is on.
            "RAG_PROCESSOR_ENVIRONMENT": "production",
            "RAG_PROCESSOR_CLOUDFLARE_ENABLED": "true",
            "RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN": TEAM_DOMAIN,
            "RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG": AUDIENCE,
            # Status polling would hit the default of 60 requests a minute.
            "RAG_PROCESSOR_RATE_LIMITING_ENABLED": "false",
            "HTTPS_PROXY": access.proxy_url,
            "SSL_CERT_FILE": str(access.ca_file),
        }
        worker_env = shared | {
            "PREPARE_DOC_URL": doc.url,
            "PREPARE_DOC_API_KEY": DOC_KEY,
            "PREPARE_AUDIO_URL": audio.url,
            "PREPARE_AUDIO_API_KEY": AUDIO_KEY,
            # Not the default, to show that the setting reaches the service.
            "PREPARE_AUDIO_LANGUAGE": "de",
        }
        try:
            processes.append(
                Process(
                    "gateway",
                    ["-m", "uvicorn", "rag_processor.main:app", "--port", str(port)],
                    gateway_env,
                    root / "gateway.log",
                )
            )
            url = f"http://127.0.0.1:{port}"
            _wait_until_ready(url, processes[0])
            worker = Process(
                "worker",
                ["-m", "rag_processor.queue.worker"],
                worker_env,
                root / "worker.log",
            )
            processes.append(worker)
            with redis_address.client() as client:

                def registered() -> bool:
                    worker.check_running()
                    return any(
                        w.pid == worker.popen.pid for w in Worker.all(connection=client)
                    )

                wait_for("the worker to register", registered)
            yield Stack(url, doc, audio, access, processes)
        finally:
            # A request still held would keep its job, and the worker, running.
            doc.release_all()
            audio.release_all()
            for process in reversed(processes):
                process.stop()
                # Shown when setting up failed; a failed test has its own report.
                sys.stderr.write(f"--- {process.name} output ---\n{process.tail()}\n")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Add the gateway's and worker's output to the report of a failed test.

    Args:
        item (pytest.Item): The test.

    Returns:
        Generator[None, pytest.TestReport, pytest.TestReport]: The report.
    """
    report = yield
    stack = getattr(item, "funcargs", {}).get("stack")
    if report.failed and isinstance(stack, Stack):
        report.sections.extend(
            (f"{process.name} output", process.tail()) for process in stack.processes
        )
    return report
