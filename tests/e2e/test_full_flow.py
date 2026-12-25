"""Upload, queue, worker, status and result, across real processes.

See `conftest.py` for what runs. Every test uses its own filenames, because the
stand-ins behave by filename and the system is shared by all tests.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from tests.e2e import stand_ins
from tests.e2e.conftest import ACCESS_HEADER, wait_for
from tests.unit import file_samples as samples

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx

    from tests.e2e.conftest import Stack

pytestmark = pytest.mark.integration

PDF = "application/pdf"
WAV = "audio/wav"
FINISHED = frozenset({"completed", "partial", "failed"})

# What the user reads, written out so that a change to it is deliberate.
REJECTED_MESSAGE = "The file could not be read. It may be damaged, too large or empty."
FAILED_MESSAGE = "The file was read, but processing it failed."
SERVICE_ERROR_MESSAGE = (
    "The processing service failed on this file. The file may be damaged, or the"
    " service may have a problem."
)


@pytest.fixture
def email() -> str:
    return f"alice-{uuid.uuid4().hex[:8]}@example.com"


@pytest.fixture
def token(stack: Stack, email: str) -> str:
    return stack.access.token(email)


@pytest.fixture
def alice(stack: Stack, token: str) -> Iterator[httpx.Client]:
    with stack.client(token) as client:
        yield client


def upload(
    client: httpx.Client, *files: tuple[str, bytes, str]
) -> tuple[str, dict[str, str]]:
    """Upload files and check that all were queued.

    Args:
        client (httpx.Client): Signed-in client.
        *files (tuple[str, bytes, str]): Filename, content and type of each.

    Returns:
        tuple[str, dict[str, str]]: Batch ID, and job ID by filename.
    """
    response = client.post("/api/v1/ingest", files=[("files", file) for file in files])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["tracked"] is True
    assert body["rejected"] == []
    return body["batch_id"], {job["filename"]: job["job_id"] for job in body["jobs"]}


def finished_batch(
    stack: Stack, client: httpx.Client, batch_id: str
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Wait until no job of a batch is queued or processing.

    Args:
        stack (Stack): The running system.
        client (httpx.Client): Signed-in client.
        batch_id (str): The batch.

    Returns:
        tuple[str, dict[str, dict[str, Any]]]: Batch status, and jobs by filename.
    """

    def finished() -> dict[str, Any] | None:
        stack.check_running()
        response = client.get(f"/api/v1/batch/{batch_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        return body if body["status"] in FINISHED else None

    batch = wait_for(f"batch {batch_id} to finish", finished)
    return batch["status"], {job["filename"]: job for job in batch["jobs"]}


def unzip(response: httpx.Response) -> dict[str, bytes]:
    """Read a downloaded archive.

    Args:
        response (httpx.Response): A ZIP download.

    Returns:
        dict[str, bytes]: Content by name in the archive.
    """
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def close_code(url: str, token: str | None) -> int | None:
    """Open a WebSocket that the gateway is expected to close.

    Args:
        url (str): WebSocket URL.
        token (str | None): Cloudflare Access JWT, or None for no token.

    Returns:
        int | None: The close code the gateway sent.
    """
    headers = {ACCESS_HEADER: token} if token else {}
    with (
        connect(url, additional_headers=headers, proxy=None) as ws,
        pytest.raises(ConnectionClosed) as closed,
    ):
        ws.recv(timeout=10)
    return closed.value.rcvd.code if closed.value.rcvd else None


def test_pdf_and_audio_complete_and_results_download(
    stack: Stack, alice: httpx.Client, email: str
) -> None:
    # Prepare-Audio reports other states before "completed".
    stack.audio.report_steps("meeting.wav", "transcribing")

    batch_id, job_ids = upload(
        alice,
        ("report.pdf", samples.text_pdf(), PDF),
        ("meeting.wav", samples.wav(1.5), WAV),
    )
    status, jobs = finished_batch(stack, alice, batch_id)

    assert status == "completed", jobs
    assert {name: job["pipeline"] for name, job in jobs.items()} == {
        "report.pdf": "doc_processing",
        "meeting.wav": "transcription",
    }
    assert all(job["has_result"] for job in jobs.values())

    # Each service got its file once, traceable to the job, in the form it takes.
    (document,) = stack.doc.uploads_of("report.pdf")
    (recording,) = stack.audio.uploads_of("meeting.wav")
    assert document.correlation_id == jobs["report.pdf"]["trace_id"]
    assert recording.correlation_id == jobs["meeting.wav"]["trace_id"]
    assert recording.fields == {"language": "de"}
    assert "transcribing" in stack.audio.status_polls

    # One result file is sent as it is.
    response = alice.get(f"/api/v1/batch/job/{job_ids['report.pdf']}/result")
    assert response.status_code == 200, response.text
    assert 'filename="report-result.json"' in response.headers["content-disposition"]
    assert response.json() == stand_ins.doc_result("report.pdf")

    # Several are sent as a ZIP.
    files = unzip(alice.get(f"/api/v1/batch/job/{job_ids['meeting.wav']}/result"))
    assert set(files) == {
        "result.json",
        "docling_dom.json",
        "transcript.txt",
        "transcript.srt",
        "transcript.vtt",
    }
    artifacts = stand_ins.artifacts_of("meeting.wav")
    for name in set(files) - {"result.json"}:
        assert files[name].decode() == artifacts[name]
    transcription = json.loads(files["result.json"])["result"]["transcription"]
    assert transcription["transcript"] == stand_ins.transcript_of("meeting.wav")

    # The whole batch is one folder per file, plus a description of the batch.
    everything = unzip(alice.get(f"/api/v1/batch/{batch_id}/results"))
    described = everything.pop("metadata.json")
    assert email.encode() not in described  # the archive is often passed on
    metadata = json.loads(described)
    assert metadata["batch_id"] == batch_id
    assert [(entry["name"], entry["status"]) for entry in metadata["files"]] == [
        ("report.pdf", "completed"),
        ("meeting.wav", "completed"),
    ]
    listed = [name for entry in metadata["files"] for name in entry["result_files"]]
    assert sorted(listed) == sorted(everything)
    folders = sorted({name.split("/")[0] for name in everything})
    assert [folder[:4] for folder in folders] == ["001-", "002-"]
    assert sorted(folder[4:] for folder in folders) == ["meeting", "report"]
    by_file = {name[4:]: content for name, content in everything.items()}
    assert set(by_file) == {"report/result.json"} | {
        f"meeting/{name}" for name in files
    }
    assert by_file["meeting/transcript.txt"] == files["transcript.txt"]


def test_a_recording_without_transcript_files_says_so(
    stack: Stack, alice: httpx.Client
) -> None:
    stack.audio.without_artifacts.add("call.wav")
    batch_id, jobs = upload(alice, ("call.wav", samples.wav(1.5), WAV))

    status, finished = finished_batch(stack, alice, batch_id)

    assert status == "completed"
    (warning,) = finished["call.wav"]["warnings"]
    assert warning["code"] == "transcript_files_missing"
    assert "transcript.txt" in warning["message"]
    assert "The text of the transcript is in result.json" in warning["message"]
    assert alice.get(f"/api/v1/batch/{batch_id}").json()["warning_files"] == 1
    download = alice.get(f"/api/v1/batch/job/{jobs['call.wav']}/result")
    assert download.status_code == 200, download.text
    stored = download.json()
    assert stored["gateway_warnings"][0]["code"] == "transcript_files_missing"
    assert stored["result"]["transcription"]["transcript"]
    everything = unzip(alice.get(f"/api/v1/batch/{batch_id}/results"))
    (entry,) = json.loads(everything["metadata.json"])["files"]
    assert [w["code"] for w in entry["warnings"]] == ["transcript_files_missing"]


def test_rejected_files_fail_with_a_plain_message_and_are_not_sent_again(
    stack: Stack, alice: httpx.Client
) -> None:
    # Prepare-Doc answers 422; Prepare-Audio refuses anything under 1 s with 400.
    stack.doc.fail_next("damaged.pdf", 422, 422)

    batch_id, job_ids = upload(
        alice,
        ("damaged.pdf", samples.text_pdf(), PDF),
        ("blip.wav", samples.wav(0.5), WAV),
    )
    status, jobs = finished_batch(stack, alice, batch_id)

    assert status == "failed"
    for name, code, message in (
        ("damaged.pdf", "processing_failed", FAILED_MESSAGE),
        ("blip.wav", "file_rejected", REJECTED_MESSAGE),
    ):
        job = jobs[name]
        assert (job["status"], job["error_code"], job["error_message"]) == (
            "failed",
            code,
            message,
        )
        assert job["suggested_action"]
        assert job["has_result"] is False
        response = alice.get(f"/api/v1/batch/job/{job_ids[name]}/result")
        assert response.status_code == 404

    assert [u.status for u in stack.doc.uploads_of("damaged.pdf")] == [422]
    assert [u.status for u in stack.audio.uploads_of("blip.wav")] == [400]
    assert alice.get(f"/api/v1/batch/{batch_id}/results").status_code == 404


def test_an_unreadable_recording_may_be_damaged(
    stack: Stack, alice: httpx.Client
) -> None:
    # A WAV header with nothing readable behind it. Prepare-Audio answers 500.
    damaged = b"RIFF\x04\x00\x00\x00WAVE" + b"\x13" * 4000
    batch_id, _ = upload(alice, ("damaged.wav", damaged, WAV))

    status, jobs = finished_batch(stack, alice, batch_id)

    assert status == "failed", jobs
    job = jobs["damaged.wav"]
    assert job["error_code"] == "service_error"
    assert job["error_message"] == SERVICE_ERROR_MESSAGE
    assert "plays on your computer" in job["suggested_action"]
    assert job["retryable"] is True
    # Sent once: the service may have taken it, and would transcribe it twice.
    assert [u.status for u in stack.audio.uploads_of("damaged.wav")] == [500]


def test_temporary_failures_are_retried(stack: Stack, alice: httpx.Client) -> None:
    # 503 from whatever is in front of Prepare-Doc; 429 from Prepare-Audio's own
    # rate limit. Both mean that the file was not taken, so it may be sent again.
    stack.doc.fail_next("restarting.pdf", 503)
    stack.audio.fail_next("busy.wav", 429)

    batch_id, _ = upload(
        alice,
        ("restarting.pdf", samples.text_pdf(), PDF),
        ("busy.wav", samples.wav(1.5), WAV),
    )
    status, jobs = finished_batch(stack, alice, batch_id)

    assert status == "completed", jobs
    for uploads, statuses in (
        (stack.doc.uploads_of("restarting.pdf"), [503, 200]),
        (stack.audio.uploads_of("busy.wav"), [429, 202]),
    ):
        assert [u.status for u in uploads] == statuses
        # Retried inside one run of the job, not as a new run.
        assert len({u.correlation_id for u in uploads}) == 1
    assert [job["retry_count"] for job in jobs.values()] == [0, 0]


def test_failed_job_can_be_retried_by_its_owner(
    stack: Stack, alice: httpx.Client
) -> None:
    stack.doc.fail_next("second-time.pdf", 422)
    batch_id, job_ids = upload(alice, ("second-time.pdf", samples.text_pdf(), PDF))
    status, jobs = finished_batch(stack, alice, batch_id)
    assert status == "failed", jobs
    retry = f"/api/v1/batch/job/{job_ids['second-time.pdf']}/retry"

    response = alice.post(retry)

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    status, jobs = finished_batch(stack, alice, batch_id)
    job = jobs["second-time.pdf"]
    assert (status, job["retry_count"], job["error_code"]) == ("completed", 1, None)
    first, second = stack.doc.uploads_of("second-time.pdf")
    assert (first.status, second.status) == (422, 200)
    # A retry is a new run with its own results folder.
    assert first.correlation_id != second.correlation_id == job["trace_id"]
    result = alice.get(f"/api/v1/batch/job/{job['job_id']}/result")
    assert result.status_code == 200
    assert alice.post(retry).status_code == 409


def test_websocket_reports_a_job_finishing(
    stack: Stack, alice: httpx.Client, token: str
) -> None:
    # The service holds the file, so the client is connected before the change.
    held = stack.doc.hold("watched.pdf")
    batch_id, job_ids = upload(alice, ("watched.pdf", samples.text_pdf(), PDF))
    assert held.arrived.wait(30), "the worker never sent the file"
    assert alice.get(f"/api/v1/batch/{batch_id}").json()["status"] == "processing"

    url = f"{stack.url.replace('http', 'ws', 1)}/ws/batch/{batch_id}"
    with connect(url, additional_headers={ACCESS_HEADER: token}, proxy=None) as ws:
        assert json.loads(ws.recv(timeout=10))["type"] == "connected"
        held.release.set()

        # By type: the earlier "processing" event may still be on its way, and
        # keepalive pings have no type.
        events: dict[str, dict[str, Any]] = {}
        while "batch_completed" not in events:
            message = json.loads(ws.recv(timeout=20))
            events[message.get("event_type", "ping")] = message

    job_done, batch_done = events["job_completed"], events["batch_completed"]
    assert job_done["job_id"] == job_ids["watched.pdf"]
    assert job_done["status"] == "completed"
    assert batch_done["status"] == "completed"
    assert batch_done["batch_id"] == batch_id
    assert batch_done["sequence"] > job_done["sequence"] > 0


def test_another_user_cannot_see_or_touch_the_batch(
    stack: Stack, alice: httpx.Client
) -> None:
    stack.doc.fail_next("private-failed.pdf", 422)
    batch_id, job_ids = upload(
        alice,
        ("private.pdf", samples.text_pdf(), PDF),
        ("private-failed.pdf", samples.text_pdf(), PDF),
    )
    status, _ = finished_batch(stack, alice, batch_id)
    assert status == "partial"
    done, failed = job_ids["private.pdf"], job_ids["private-failed.pdf"]
    bob_token = stack.access.token(f"bob-{uuid.uuid4().hex[:8]}@example.com")

    with stack.client(bob_token) as bob:
        for path in (
            f"/api/v1/batch/{batch_id}",
            f"/api/v1/batch/{batch_id}/results",
            f"/api/v1/batch/job/{done}",
            f"/api/v1/batch/job/{done}/result",
        ):
            assert alice.get(path).status_code == 200, path
            assert bob.get(path).status_code == 404, path
        assert bob.post(f"/api/v1/batch/job/{failed}/retry").status_code == 404
        assert bob.get("/api/v1/batch").json()["batches"] == []
    listed = alice.get("/api/v1/batch").json()["batches"]
    assert [batch["batch_id"] for batch in listed] == [batch_id]

    url = f"{stack.url.replace('http', 'ws', 1)}/ws/batch/{batch_id}"
    assert close_code(url, bob_token) == 4404


@pytest.mark.parametrize("kind", ["missing", "forged"])
def test_requests_without_a_valid_token_are_refused(
    stack: Stack, email: str, kind: str
) -> None:
    # Signed with another key under the right key ID, so only the signature
    # check can tell. This is what makes the ownership test above mean something.
    token = stack.access.token(email, forged=True) if kind == "forged" else None

    with stack.client(token) as client:
        assert client.get("/api/v1/batch").status_code == 401
        response = client.post(
            "/api/v1/ingest", files=[("files", ("x.pdf", samples.text_pdf(), PDF))]
        )
        assert response.status_code == 401

    url = f"{stack.url.replace('http', 'ws', 1)}/ws/batch/{uuid.uuid4()}"
    assert close_code(url, token) == 4401
    # The keys were fetched from the local Access, so tokens were really checked.
    if token:
        assert stack.access.key_requests > 0
    assert stack.doc.uploads_of("x.pdf") == []
