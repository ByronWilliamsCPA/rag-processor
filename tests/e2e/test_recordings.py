"""Long recordings must not keep a document waiting.

The workers are started as `docker-compose.yml` starts them, with the arguments
and default numbers it gives, against the real gateway and a real Redis. A
stand-in Prepare-Audio keeps each recording for as long as the test says, the way
a long transcription keeps a worker busy.
"""

from __future__ import annotations

import re
import shlex
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import yaml
from rq import Worker

from tests.e2e import stand_ins
from tests.e2e.conftest import (
    AUDIO_KEY,
    DOC_KEY,
    PROJECT_ROOT,
    Process,
    _clean_environment,
    _free_port,
    _wait_until_ready,
    wait_for,
)
from tests.unit import file_samples as samples

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.e2e.conftest import RedisAddress

pytestmark = pytest.mark.integration

PDF = "application/pdf"
WAV = "audio/wav"
# What ends a document's wait, when nothing keeps it waiting.
DOCUMENT_SECONDS = 15.0
_WORKER_MODULE = "rag_processor.queue.worker"


def compose_workers() -> dict[str, list[list[str]]]:
    """Read the workers that `docker compose up` starts.

    Returns:
        dict[str, list[list[str]]]: By service, the arguments of each worker.
    """
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    workers: dict[str, list[list[str]]] = {}
    for name, service in compose["services"].items():
        command = shlex.split(str(service.get("command", "")))
        if _WORKER_MODULE not in command:
            continue
        replicas = str(service["deploy"]["replicas"])
        default = re.fullmatch(r"\$\{\w+:-(\d+)\}", replicas)
        assert default, f"{name}: cannot read the default of {replicas}"
        arguments = command[command.index(_WORKER_MODULE) + 1 :]
        workers[name] = [arguments] * int(default[1])
    return workers


@dataclass
class Deployment:
    """The gateway and the workers of the default Compose stack.

    Attributes:
        client (httpx.Client): Client for the gateway.
        audio (stand_ins.AudioStandIn): Prepare-Audio.
        processes (list[Process]): Gateway and workers.
    """

    client: httpx.Client
    audio: stand_ins.AudioStandIn
    processes: list[Process]

    def upload(self, filename: str, content: bytes, kind: str, priority: str) -> str:
        """Upload one file.

        Args:
            filename (str): Its name.
            content (bytes): Its content.
            kind (str): Its MIME type.
            priority (str): `high`, `normal` or `low`.

        Returns:
            str: The batch ID.
        """
        return self.upload_together([(filename, content, kind)], priority)

    def upload_together(
        self, files: list[tuple[str, bytes, str]], priority: str = "normal"
    ) -> str:
        """Upload several files as one batch.

        Args:
            files (list[tuple[str, bytes, str]]): Name, content and MIME type of
                each, in the order they are sent.
            priority (str): `high`, `normal` or `low`.

        Returns:
            str: The batch ID.
        """
        response = self.client.post(
            "/api/v1/ingest",
            data={"priority": priority},
            files=[("files", file) for file in files],
        )
        assert response.status_code == 201, response.text
        return str(response.json()["batch_id"])

    def status(self, batch_id: str) -> str:
        """Read the status of a batch.

        Args:
            batch_id (str): The batch.

        Returns:
            str: Its status.
        """
        for process in self.processes:
            process.check_running()
        response = self.client.get(f"/api/v1/batch/{batch_id}")
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return str(body["status"])


@pytest.fixture
def deployment(
    request: pytest.FixtureRequest,
    redis_address: RedisAddress,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Deployment]:
    """Start the gateway and Compose's workers on a Redis database of their own.

    Args:
        request (pytest.FixtureRequest): Its parameter, if it has one, names the
            workers to start instead of Compose's, as `compose_workers` does.
        redis_address (RedisAddress): The server.
        tmp_path_factory (pytest.TempPathFactory): For uploads, results and logs.

    Yields:
        Deployment: The running system.
    """
    address = replace(redis_address, db=(redis_address.db + 2) % 16)
    with address.client() as client:
        if client.dbsize():
            pytest.fail(f"Redis database {address.db} is not empty", pytrace=False)
    root = tmp_path_factory.mktemp("recordings")
    env = _clean_environment() | {
        "RAG_PROCESSOR_REDIS_HOST": address.host,
        "RAG_PROCESSOR_REDIS_PORT": str(address.port),
        "RAG_PROCESSOR_REDIS_PASSWORD": address.password,
        "RAG_PROCESSOR_REDIS_DB": str(address.db),
        "RAG_PROCESSOR_UPLOAD_DIR": str(root / "uploads"),
        "RAG_PROCESSOR_RESULT_DIR": str(root / "results"),
        "RAG_PROCESSOR_ENQUEUE_ENABLED": "true",
        "RAG_PROCESSOR_CLOUDFLARE_ENABLED": "false",
        "RAG_PROCESSOR_RATE_LIMITING_ENABLED": "false",
    }
    doc = stand_ins.StandIn(DOC_KEY)
    audio = stand_ins.AudioStandIn(AUDIO_KEY)
    processes: list[Process] = []
    with (
        stand_ins.serve(stand_ins.doc_app(doc), doc),
        stand_ins.serve(stand_ins.audio_app(audio), audio),
    ):
        env |= {
            "PREPARE_DOC_URL": doc.url,
            "PREPARE_DOC_API_KEY": DOC_KEY,
            "PREPARE_AUDIO_URL": audio.url,
            "PREPARE_AUDIO_API_KEY": AUDIO_KEY,
        }
        try:
            port = _free_port()
            gateway = Process(
                "gateway",
                ["-m", "uvicorn", "rag_processor.main:app", "--port", str(port)],
                env,
                root / "gateway.log",
            )
            processes.append(gateway)
            url = f"http://127.0.0.1:{port}"
            _wait_until_ready(url, gateway)
            workers = getattr(request, "param", None) or compose_workers()
            for service, replicas in workers.items():
                for number, arguments in enumerate(replicas, start=1):
                    name = f"{service}-{number}"
                    processes.append(
                        Process(
                            name,
                            ["-m", _WORKER_MODULE, *arguments],
                            env,
                            root / f"{name}.log",
                        )
                    )
            with address.client() as client:

                def all_registered() -> bool:
                    for process in processes:
                        process.check_running()
                    return len(Worker.all(connection=client)) == len(processes) - 1

                wait_for("the workers to register", all_registered)

                # A worker that waits for a job is handed it differently from one
                # that looks for the next job, so let them all start to wait.
                # Counted in this database alone: the worker of the other tests
                # keeps running beside these.
                def all_waiting() -> bool:
                    blocked = [
                        one
                        for one in client.client_list()
                        if "b" in one["flags"] and int(one["db"]) == address.db
                    ]
                    return len(blocked) == len(processes) - 1

                wait_for("the workers to wait for jobs", all_waiting)
            with httpx.Client(base_url=url, timeout=15, trust_env=False) as http:
                yield Deployment(http, audio, processes)
        finally:
            # A held request would keep its job, and its worker, running.
            audio.release_all()
            for process in reversed(processes):
                process.stop()
            with address.client() as client:
                client.flushdb()


@pytest.mark.parametrize(
    ("recordings", "priority", "transcribing"),
    [
        # The two workers that take every job are busy.
        pytest.param(2, "normal", 2, id="two-recordings"),
        # The priority worker takes one too.
        pytest.param(3, "high", 3, id="three-high-priority-recordings"),
        pytest.param(5, "normal", 2, id="more-recordings-than-workers"),
    ],
)
def test_long_recordings_do_not_delay_a_document(
    deployment: Deployment, recordings: int, priority: str, transcribing: int
) -> None:
    names = [f"long-{uuid.uuid4().hex[:8]}.wav" for _ in range(recordings)]
    holds = [deployment.audio.hold(name) for name in names]
    batches = [
        deployment.upload(name, samples.wav(2.0), WAV, priority) for name in names
    ]
    # They stay with Prepare-Audio until the end of the test.
    wait_for(
        f"{transcribing} recordings to reach Prepare-Audio",
        lambda: sum(hold.arrived.is_set() for hold in holds) >= transcribing,
    )

    document = deployment.upload("after.pdf", samples.text_pdf(), PDF, "normal")
    wait_for(
        "the document to finish",
        lambda: deployment.status(document) == "completed",
        timeout=DOCUMENT_SECONDS,
    )

    assert {deployment.status(batch) for batch in batches} <= {"queued", "processing"}
    assert not any(hold.release.is_set() for hold in holds)
    deployment.audio.release_all()
    for batch in batches:
        wait_for(
            f"recording batch {batch} to finish",
            lambda batch=batch: deployment.status(batch) == "completed",
        )


@pytest.mark.parametrize(
    "deployment", [{"worker": [[]]}], indirect=True, ids=["one-plain-worker"]
)
def test_an_idle_worker_takes_a_document_before_a_recording_sent_with_it(
    deployment: Deployment,
) -> None:
    """The order within one priority holds also for files uploaded together.

    Redis hands a waiting worker the entry that was added first, not the one from
    the queue the worker names first.
    """
    name = f"long-{uuid.uuid4().hex[:8]}.wav"
    hold = deployment.audio.hold(name)

    batch = deployment.upload_together(
        [(name, samples.wav(2.0), WAV), ("after.pdf", samples.text_pdf(), PDF)]
    )
    wait_for("the recording to reach Prepare-Audio", hold.arrived.is_set)

    response = deployment.client.get(f"/api/v1/batch/{batch}")
    states = {job["filename"]: job["status"] for job in response.json()["jobs"]}
    assert states["after.pdf"] == "completed"
    deployment.audio.release_all()
    wait_for("the batch to finish", lambda: deployment.status(batch) == "completed")
