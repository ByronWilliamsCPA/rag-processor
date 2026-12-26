"""Stand-ins for Prepare-Doc and Prepare-Audio.

They follow what the real services do, not what our client expects, so that a
wrong assumption in `rag_processor.pipelines` makes the end-to-end test fail.
Each rule below cites the real code, relative to the service's source package:

* DOC: https://github.com/williaby/image-preprocessing-detector at eba4da1,
  `src/image_preprocessing_detector/`
* AUDIO: https://github.com/ByronWilliamsCPA/audio-processor at 8f3958c,
  `src/audio_processor/`

Not reproduced: model inference, ffmpeg conversion, Deepgram, the arq worker.

# #ASSUME: External Resources: the real services still behave like this.
# #VERIFY: nothing here is checked against them automatically. Compare the cited
# lines when either service changes its HTTP API.
"""

# Route handlers are used by FastAPI through their decorator, never by name.
# pyright: reportUnusedFunction=false

from __future__ import annotations

import asyncio
import io
import json
import socket
import threading
import time
import uuid
import wave
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePath
from typing import TYPE_CHECKING, Annotated, Any

import uvicorn
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, PlainTextResponse, Response

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator

# How long a held request waits to be released before it answers anyway, so a
# failed test cannot leave the worker hanging.
_HOLD_LIMIT_SECONDS = 30.0


@dataclass
class Upload:
    """One file a stand-in received.

    Attributes:
        filename (str): Name in the multipart part.
        correlation_id (str | None): `X-Correlation-ID` header.
        fields (dict[str, str]): Form fields and query parameters sent with it.
        status (int): HTTP status the stand-in answered with.
    """

    filename: str
    correlation_id: str | None
    fields: dict[str, str]
    status: int = 0


@dataclass
class Hold:
    """A request the test wants to keep waiting.

    Attributes:
        arrived (threading.Event): Set once the request is in the service.
        release (threading.Event): The test sets this to let it finish.
    """

    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)


class StandIn:
    """What a test can tell a stand-in to do, and what it saw.

    Behaviour is chosen by filename, so tests do not affect each other.

    Args:
        api_key (str): The only `X-API-Key` the service accepts.
    """

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.url = ""
        self.uploads: list[Upload] = []
        self._faults: dict[str, deque[int]] = {}
        self._holds: dict[str, Hold] = {}
        self._seconds: dict[str, float] = {}

    def fail_next(self, filename: str, *statuses: int) -> None:
        """Answer the next uploads of a file with these statuses.

        Args:
            filename (str): Name the service will see.
            *statuses (int): One status per upload, then it works again.
        """
        self._faults[filename] = deque(statuses)

    def next_fault(self, filename: str) -> int | None:
        """Take the next scripted failure for a file.

        Args:
            filename (str): Name the service sees.

        Returns:
            int | None: Status to answer with, or None to work normally.
        """
        faults = self._faults.get(filename)
        return faults.popleft() if faults else None

    def hold(self, filename: str) -> Hold:
        """Keep the upload of a file waiting until the test releases it.

        Args:
            filename (str): Name the service will see.

        Returns:
            Hold: Tells when the request arrived, and lets it continue.
        """
        return self._holds.setdefault(filename, Hold())

    def take(self, filename: str, seconds: float) -> None:
        """Make the work on a file last a known time.

        Args:
            filename (str): Name the service will see.
            seconds (float): How long.
        """
        self._seconds[filename] = seconds

    def seconds_for(self, filename: str) -> float:
        """Return how long the work on a file is to last.

        Args:
            filename (str): Name the service sees.

        Returns:
            float: Seconds, 0 unless the test said otherwise.
        """
        return self._seconds.get(filename, 0.0)

    def release_all(self) -> None:
        """Let every held request finish."""
        for hold in self._holds.values():
            hold.release.set()

    async def wait_if_held(self, filename: str) -> None:
        """Block a request the test is holding.

        Args:
            filename (str): Name the service sees.
        """
        hold = self._holds.get(filename)
        if hold:
            hold.arrived.set()
            await asyncio.to_thread(hold.release.wait, _HOLD_LIMIT_SECONDS)

    def uploads_of(self, filename: str) -> list[Upload]:
        """Return the uploads of one file, oldest first.

        Args:
            filename (str): Name the service saw.

        Returns:
            list[Upload]: Every request for it, including refused ones.
        """
        return [upload for upload in self.uploads if upload.filename == filename]


# --- Prepare-Doc ------------------------------------------------------------

# DOC api/routes/process.py:55 SUPPORTED_EXTENSIONS, and the signature each one
# must start with, DOC utils/file_validation.py:102-130.
_DOC_MAGIC: dict[str, tuple[bytes, ...]] = {
    ".pdf": (b"%PDF-",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".tif": (b"II*\x00", b"MM\x00*"),
    ".tiff": (b"II*\x00", b"MM\x00*"),
    ".webp": (b"RIFF",),
    ".bmp": (b"BM",),
}
# DOC api/middleware.py:153 PUBLIC_PATHS
_DOC_PUBLIC = frozenset({"/", "/health", "/ready", "/version", "/openapi.json"})
# DOC api/config.py:173 max_file_size_mb. Lower than our gateway's 100 MB.
_DOC_MAX_BYTES = 50 * 1024 * 1024


def doc_result(filename: str) -> dict[str, Any]:
    """Build the `result` block of a successful Prepare-Doc response.

    Args:
        filename (str): Name the service saw.

    Returns:
        dict[str, Any]: DOC api/models.py:118 ProcessingResult.
    """
    return {
        "document_id": str(uuid.uuid5(uuid.NAMESPACE_URL, filename)),
        "file_name": filename,
        "num_pages": 1,
        "pages_truncated": 0,
        "pdf_type": "born_digital" if filename.endswith(".pdf") else None,
        "dqs": {
            "degradation_score": 0.25,
            "structural_complexity_score": 0.3,
            "pre_ocr_risk": None,
        },
        "ocr_routing_recommendation": "ocr_fast",
        "pages": [
            {
                "page_index": 0,
                "width_px": 2550,
                "height_px": 3300,
                "issues_detected": 0,
                "corrections_applied": 0,
                "iqa_scores": None,
            }
        ],
        "processing_time_ms": 12.5,
        "device_used": "cpu",
    }


def _doc_failure(
    status: int, code: str, message: str, correlation_id: str | None
) -> JSONResponse:
    """Refuse a document the way Prepare-Doc does.

    Args:
        status (int): 400 for a file it will not take, 422 if processing failed.
        code (str): DOC api/models.py:25 ErrorCode value.
        message (str): Explanation.
        correlation_id (str | None): The caller's correlation ID.

    Returns:
        JSONResponse: DOC api/models.py:149 ProcessResponse with `status=failed`.
    """
    error = {
        "error": code,
        "message": message,
        "details": None,
        "correlation_id": correlation_id,
    }
    return JSONResponse(
        status_code=status,
        content={
            "status": "failed",
            "result": None,
            "metadata_url": None,
            "corrected_images_url": None,
            "error": error,
        },
    )


def _check_document(
    filename: str, content: bytes, correlation_id: str | None
) -> JSONResponse | None:
    """Apply Prepare-Doc's upload checks.

    Args:
        filename (str): Name in the multipart part.
        content (bytes): File content.
        correlation_id (str | None): The caller's correlation ID.

    Returns:
        JSONResponse | None: The refusal, or None if the file is accepted.
    """
    # DOC api/routes/process.py:67-117 (name and extension), :658-712 (size,
    # magic bytes, empty). The declared content type is not checked (:109).
    extension = PurePath(filename).suffix.lower()
    problem: tuple[str, str] | None = None
    if extension not in _DOC_MAGIC:
        problem = ("invalid_file_type", f"Unsupported file type: {extension}")
    elif not content:
        problem = ("empty_file", "Uploaded file is empty")
    elif len(content) > _DOC_MAX_BYTES:
        problem = ("file_too_large", "File exceeds the size limit")
    elif not content.startswith(_DOC_MAGIC[extension]):
        problem = ("invalid_file_type", "File content does not match the extension")
    if problem is None:
        return None
    return _doc_failure(400, problem[0], problem[1], correlation_id)


def doc_app(stand_in: StandIn) -> FastAPI:
    """Build the Prepare-Doc stand-in.

    Args:
        stand_in (StandIn): Behaviour and record of requests.

    Returns:
        FastAPI: The application.
    """
    app = FastAPI()

    @app.middleware("http")
    async def api_key(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # DOC api/middleware.py:226-270: 401 without a key, 403 with a wrong one.
        given = request.headers.get("X-API-Key")
        if request.url.path in _DOC_PUBLIC or given == stand_in.api_key:
            return await call_next(request)
        status, code = (403, "forbidden") if given else (401, "unauthorized")
        return JSONResponse(
            status_code=status,
            content={"error": code, "message": "API key required or invalid."},
        )

    # DOC api/routes/process.py:43 (prefix "/process") and :466 (POST "", 200).
    @app.post("/process")
    async def process(
        request: Request,
        file: Annotated[UploadFile, File()],
        x_correlation_id: Annotated[str | None, Header()] = None,
    ) -> Response:
        content = await file.read()
        filename = file.filename or ""
        upload = Upload(filename, x_correlation_id, dict(request.query_params))
        stand_in.uploads.append(upload)
        await stand_in.wait_if_held(filename)

        refusal: Response | None = _check_document(filename, content, x_correlation_id)
        fault = stand_in.next_fault(filename)
        if fault == 422:
            # DOC api/routes/process.py:747-760: the pipeline could not process it.
            refusal = _doc_failure(
                422,
                "processing_failed",
                "Document processing failed: cannot parse page 1",
                x_correlation_id,
            )
        elif fault is not None:
            # Not sent by the service's /process itself: a proxy or load balancer
            # in front of it while it restarts.
            refusal = PlainTextResponse("Service Unavailable", status_code=fault)
        if refusal is not None:
            upload.status = refusal.status_code
            return refusal

        upload.status = 200
        await asyncio.sleep(stand_in.seconds_for(filename))
        # DOC api/routes/process.py:742, api/models.py:149
        return JSONResponse(
            {
                "status": "completed",
                "result": doc_result(filename),
                "metadata_url": None,
                "corrected_images_url": None,
                "error": None,
            }
        )

    return app


# --- Prepare-Audio ----------------------------------------------------------

# AUDIO api/routes.py:537 ARTIFACT_CONTENT_TYPES
_ARTIFACT_TYPES = {
    "docling_dom.json": "application/json",
    "transcript.txt": "text/plain; charset=utf-8",
    "transcript_simple.txt": "text/plain; charset=utf-8",
    "transcript.srt": "text/plain; charset=utf-8",
    "transcript.vtt": "text/vtt; charset=utf-8",
}


def transcript_of(filename: str) -> str:
    """Return the transcript the Prepare-Audio stand-in produces for a file.

    Args:
        filename (str): Name the service saw.

    Returns:
        str: The transcript.
    """
    return f"Speaker 1: this is what {filename} says."


def artifacts_of(filename: str) -> dict[str, str]:
    """Return the artifacts the Prepare-Audio stand-in generates for a file.

    Args:
        filename (str): Name the service saw.

    Returns:
        dict[str, str]: AUDIO services/transcript_formatter.py:391-406.
    """
    text = transcript_of(filename)
    return {
        "transcript.txt": f"[00:00] {text}\n",
        "transcript_simple.txt": f"{text}\n",
        "transcript.srt": f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n",
        "transcript.vtt": f"WEBVTT\n\n00:00.000 --> 00:01.000\n{text}\n",
        "docling_dom.json": json.dumps({"name": filename, "texts": [text]}),
    }


class AudioStandIn(StandIn):
    """Prepare-Audio's jobs, on top of the common stand-in behaviour.

    Args:
        api_key (str): The only `X-API-Key` the service accepts.
    """

    def __init__(self, api_key: str) -> None:
        super().__init__(api_key)
        self.jobs: dict[str, str] = {}  # job ID to filename
        self.statuses: dict[str, str] = {}  # job ID to the status it is in
        self.status_polls: list[str] = []  # statuses reported, in order
        self._steps: dict[str, deque[str]] = {}
        self.without_artifacts: set[str] = set()  # filenames
        self._done_at: dict[str, float] = {}  # job ID to time.monotonic()
        # Filename to fixed seconds and seconds per second of audio
        self._speeds: dict[str, tuple[float, float]] = {}

    def take_by_length(self, filename: str, fixed: float, per_second: float) -> None:
        """Make the work on a recording last according to its length.

        Args:
            filename (str): Name the service will see.
            fixed (float): Seconds for any recording.
            per_second (float): Seconds more for each second of its audio.
        """
        self._speeds[filename] = (fixed, per_second)

    def accept(self, filename: str, content: bytes) -> str:
        """Take a recording on as a new job.

        Args:
            filename (str): Name of the file.
            content (bytes): The recording.

        Returns:
            str: The job's ID.
        """
        job_id = str(uuid.uuid4())
        self.jobs[job_id] = filename
        self.statuses[job_id] = "queued"
        seconds = self.seconds_for(filename)
        if filename in self._speeds:
            fixed, per_second = self._speeds[filename]
            seconds = fixed + per_second * _wav_seconds(content)
        self._done_at[job_id] = time.monotonic() + seconds
        return job_id

    def report_steps(self, filename: str, *statuses: str) -> None:
        """Report these statuses, one per poll, before `completed`.

        A job stays unfinished, and has no results, until `completed` has been
        reported.

        Args:
            filename (str): Name the service will see.
            *statuses (str): AUDIO core/models.py:26 JobStatus values.
        """
        self._steps[filename] = deque(statuses)

    def poll(self, job_id: str) -> str:
        """Answer one status poll.

        Args:
            job_id (str): The job asked about.

        Returns:
            str: The status to report.
        """
        steps = self._steps.get(self.jobs[job_id])
        status = steps.popleft() if steps else "completed"
        if status == "completed" and time.monotonic() < self._done_at.get(job_id, 0):
            status = "processing"
        self.statuses[job_id] = status
        self.status_polls.append(status)
        return status


def _wav_seconds(content: bytes) -> float:
    """Read the length of a WAV file.

    Args:
        content (bytes): File content.

    Returns:
        float: Seconds of audio.

    Raises:
        wave.Error: If it is not a WAV file.
        EOFError: If it is cut short.
    """
    with wave.open(io.BytesIO(content)) as recording:
        return recording.getnframes() / recording.getframerate()


def _audio_refusal(content: bytes) -> tuple[int, str] | None:
    """Apply Prepare-Audio's validation, using the WAV header instead of ffprobe.

    Args:
        content (bytes): File content.

    Returns:
        tuple[int, str] | None: Status and `detail`, or None if accepted.
    """
    try:
        seconds = _wav_seconds(content)
    except (wave.Error, EOFError):
        # AUDIO services/audio_converter.py:175: a file ffprobe cannot read raises
        # AudioProcessorError, which api/routes.py:375-383 turns into a 500.
        return 500, "Failed to process audio upload"
    if seconds < 1.0:
        # AUDIO services/audio_converter.py:534-540, api/routes.py:302-306
        return 400, f"Duration {seconds}s is too short (minimum 1 second)"
    return None


def _add_submit_route(router: APIRouter, stand_in: AudioStandIn) -> None:
    """Add `POST /process`.

    Args:
        router (APIRouter): Router under `/api/v1`.
        stand_in (AudioStandIn): Behaviour and record of requests.
    """

    # AUDIO api/routes.py:194-253: multipart form, 202 with the job ID.
    # The real service ignores X-Correlation-ID; it is read here only so that a
    # test can see what the client sends.
    @router.post("/process", status_code=202)
    async def process(
        request: Request,
        file: Annotated[UploadFile, File()],
        enable_diarization: Annotated[bool, Form()] = True,
        enable_summarization: Annotated[bool, Form()] = True,
        language: Annotated[str, Form()] = "en",
        x_correlation_id: Annotated[str | None, Header()] = None,
    ) -> Response:
        content = await file.read()
        filename = file.filename or ""
        # Only what the client really sent, not the defaults filled in above.
        form = await request.form()
        sent = {key: value for key, value in form.items() if isinstance(value, str)}
        upload = Upload(filename, x_correlation_id, sent)
        stand_in.uploads.append(upload)
        await stand_in.wait_if_held(filename)

        fault = stand_in.next_fault(filename)
        if fault == 429:
            # AUDIO api/security.py:148-155: the service's own rate limit.
            upload.status = 429
            return JSONResponse(
                {"detail": "Rate limit exceeded. Please retry later."},
                status_code=429,
                headers={"Retry-After": "1"},
            )
        if fault is not None:
            upload.status = fault
            return PlainTextResponse("Service Unavailable", status_code=fault)
        refusal = _audio_refusal(content)
        if refusal:
            upload.status = refusal[0]
            return JSONResponse({"detail": refusal[1]}, status_code=refusal[0])

        job_id = stand_in.accept(filename, content)
        upload.status = 202
        # AUDIO core/models.py:341 ProcessAudioResponse
        return JSONResponse(
            {
                "job_id": job_id,
                "status": "queued",
                "status_url": f"{request.base_url}api/v1/status/{job_id}",
                "message": "Audio file queued for processing.",
            },
            status_code=202,
        )


def _artifact_response(
    stand_in: AudioStandIn, filename: str, artifact_name: str
) -> Response:
    """Answer a request for one artifact of a finished job.

    Args:
        stand_in (AudioStandIn): Behaviour and record of requests.
        filename (str): Name of the file the job is for.
        artifact_name (str): The artifact asked for.

    Returns:
        Response: The artifact.

    Raises:
        HTTPException: If the name is unknown or nothing was stored.
    """
    if artifact_name not in _ARTIFACT_TYPES:
        raise HTTPException(400, detail=f"Unknown artifact: {artifact_name}")
    if filename in stand_in.without_artifacts:
        # AUDIO api/routes.py:600-605: nothing was stored for this job.
        raise HTTPException(404, detail="Artifacts not available for this job")
    return Response(
        content=artifacts_of(filename)[artifact_name],
        media_type=_ARTIFACT_TYPES[artifact_name],
        headers={"Content-Disposition": f'attachment; filename="{artifact_name}"'},
    )


def _add_job_routes(router: APIRouter, stand_in: AudioStandIn) -> None:
    """Add the routes that tell about an accepted job.

    Args:
        router (APIRouter): Router under `/api/v1`.
        stand_in (AudioStandIn): Behaviour and record of requests.
    """

    def accepted_file(job_id: str) -> str:
        # AUDIO api/routes.py:415-419, :480-484, :579-583
        if job_id not in stand_in.jobs:
            raise HTTPException(404, detail=f"Job not found: {job_id}")
        return stand_in.jobs[job_id]

    def finished_file(job_id: str) -> str:
        # AUDIO api/routes.py:486-490 and :585-589: results and artifacts are
        # refused until the job is completed.
        filename = accepted_file(job_id)
        status = stand_in.statuses[job_id]
        if status != "completed":
            detail = f"Job not completed. Current status: {status}"
            raise HTTPException(400, detail=detail)
        return filename

    # AUDIO api/routes.py:391-454, core/models.py:357 JobStatusResponse
    @router.get("/status/{job_id}")
    async def job_status(request: Request, job_id: str) -> dict[str, Any]:
        accepted_file(job_id)
        status = stand_in.poll(job_id)
        done = status == "completed"
        now = datetime.now(tz=UTC).isoformat()
        return {
            "job_id": job_id,
            "status": status,
            "progress": None,
            "result_url": (
                f"{request.base_url}api/v1/results/{job_id}" if done else None
            ),
            "error": "Transcription failed" if status == "failed" else None,
            "created_at": now,
            "completed_at": now if done else None,
        }

    # AUDIO api/routes.py:456-533
    @router.get("/results/{job_id}")
    async def results(request: Request, job_id: str) -> dict[str, Any]:
        filename = finished_file(job_id)
        base = f"{request.base_url}api/v1/artifacts/{job_id}"
        # AUDIO jobs/audio_tasks.py:262-299: what the worker stores as `result`.
        result = {
            "job_id": job_id,
            "status": "completed",
            "quality": {"snr_db": 30.0},
            "transcription": {
                "transcript": transcript_of(filename),
                "summary": None,
                "speaker_count": 1,
                "word_count": len(transcript_of(filename).split()),
                "duration_ms": 1500,
                "language": "en",
                "speakers": [],
                "utterances": [],
            },
        }
        if filename in stand_in.without_artifacts:
            # AUDIO jobs/audio_tasks.py:287-291: a failure to generate the
            # artifacts is recorded, and the job still completes.
            result["artifacts_error"] = "Docling DOM could not be built"
        now = datetime.now(tz=UTC).isoformat()
        return {
            "job_id": job_id,
            "status": "completed",
            "processing": {"created_at": now, "completed_at": now},
            # The real service reads these from the wrong level, so they are
            # always the defaults (api/routes.py:507-516).
            "transcription": {
                "language": "en",
                "word_count": 0,
                "speaker_count": 0,
                "duration_ms": 0,
            },
            "quality": None,
            "artifacts": {
                name.rsplit(".", 1)[0]: f"{base}/{name}" for name in _ARTIFACT_TYPES
            },
            "result": result,
        }

    # AUDIO api/routes.py:546-628
    @router.get("/artifacts/{job_id}/{artifact_name}")
    async def artifact(job_id: str, artifact_name: str) -> Response:
        return _artifact_response(stand_in, finished_file(job_id), artifact_name)


def audio_app(stand_in: AudioStandIn) -> FastAPI:
    """Build the Prepare-Audio stand-in.

    Args:
        stand_in (AudioStandIn): Behaviour and record of requests.

    Returns:
        FastAPI: The application.
    """

    # AUDIO api/security.py:49-83
    def require_api_key(
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> None:
        if x_api_key != stand_in.api_key:
            raise HTTPException(
                401,
                detail="Invalid or missing API key",
                headers={"WWW-Authenticate": "API-Key"},
            )

    # AUDIO api/routes.py:53-57: prefix and router-wide API key.
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)])
    _add_submit_route(router, stand_in)
    _add_job_routes(router, stand_in)
    app = FastAPI()
    app.include_router(router)
    return app


# --- Serving ----------------------------------------------------------------


@contextmanager
def serve(
    app: FastAPI, stand_in: StandIn, port: int = 0
) -> Generator[None, None, None]:
    """Serve a stand-in on a loopback port while the block runs.

    Args:
        app (FastAPI): The application.
        stand_in (StandIn): Gets the base URL.
        port (int): Port to listen on, or 0 for any free one.

    Yields:
        None: While the server is up.

    Raises:
        RuntimeError: If the server does not start.
    """
    listener = socket.socket()
    listener.bind(("127.0.0.1", port))
    # No logging setup: by default uvicorn reconfigures the `uvicorn.*` loggers of
    # this whole pytest process, which breaks the tests that run after this one.
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                msg = "stand-in service did not start"
                raise RuntimeError(msg)
            time.sleep(0.01)
        stand_in.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        yield
    finally:
        stand_in.release_all()
        server.should_exit = True
        thread.join(10)
        listener.close()
