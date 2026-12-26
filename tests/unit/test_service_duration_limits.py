"""Recordings longer than Prepare-Audio transcribes are refused at upload.

The service measures them with FFprobe and refuses those over its
`AUDIO_MAX_DURATION_HOURS`, 4 by default. Accepted here, such a recording could
only fail later. A recording whose length cannot be told is accepted.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from rag_processor.api import ingest
from rag_processor.core.config import settings
from rag_processor.core.exceptions import ConfigurationError
from rag_processor.core.pipeline_config import load_pipeline_config
from rag_processor.main import app
from rag_processor.models.job import Pipeline
from tests.unit import media_samples as media

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from httpx import Response

SHIPPED = Path(__file__).parents[2] / "config" / "pipelines.yaml"
HOUR = 3600

# Every audio and video type that can be uploaded, at the given length.
RECORDINGS: dict[str, tuple[Callable[[float], bytes], str]] = {
    "talk.wav": (media.wav, "audio/wav"),
    "talk.mp3": (lambda s: media.id3() + media.mp3(s), "audio/mpeg"),
    "talk.m4a": (lambda s: media.mp4(s, b"M4A "), "audio/mp4"),
    "talk.ogg": (media.ogg, "audio/ogg"),
    "talk.flac": (media.flac, "audio/flac"),
    "talk.mp4": (media.mp4, "video/mp4"),
    "talk.mov": (lambda s: media.mp4(s, b"qt  "), "video/quicktime"),
    "talk.webm": (media.webm, "video/webm"),
}


@pytest.fixture(autouse=True)
def _processing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn processing on."""
    monkeypatch.delenv("PREPARE_AUDIO_MAX_DURATION_HOURS", raising=False)
    monkeypatch.setattr(settings, "enqueue_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))


@pytest.fixture(autouse=True)
def _shipped_config(_processing: None) -> Iterator[None]:
    """Use the shipped pipeline settings, as the environment fills them in."""
    with (
        patch(
            "rag_processor.pipelines.runner.get_pipeline_config",
            side_effect=lambda: load_pipeline_config(SHIPPED),
        ),
        patch("rag_processor.api.ingest.enqueue_batch_jobs", MagicMock()),
    ):
        yield


def _upload(*files: tuple[str, bytes, str]) -> Response:
    return TestClient(app).post(
        "/api/v1/ingest", files=[("files", file) for file in files]
    )


def _recording(name: str, seconds: float) -> tuple[str, bytes, str]:
    build, mime_type = RECORDINGS[name]
    return (name, build(seconds), mime_type)


def _errors(response: Response) -> list[str]:
    return response.json()["detail"]["errors"]


def test_the_shipped_limit_is_that_of_the_service() -> None:
    pipelines = load_pipeline_config(SHIPPED).pipelines

    assert pipelines[Pipeline.TRANSCRIPTION].max_duration_hours == 4
    assert pipelines[Pipeline.OCR].max_duration_hours is None


@pytest.mark.parametrize("name", RECORDINGS)
def test_a_recording_over_the_limit_is_refused_with_the_limit(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")

    response = _upload(_recording(name, 450))

    assert response.status_code == 400, response.text
    assert _errors(response) == [
        (
            f"{name}: This recording lasts 7 minutes. Audio and video files longer "
            "than 6 minutes cannot be processed."
        )
    ]
    assert not list(Path(settings.upload_dir).rglob("*.*"))


@pytest.mark.parametrize("name", RECORDINGS)
def test_a_recording_within_the_limit_is_accepted(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")

    response = _upload(_recording(name, 300))

    assert response.status_code == 201, response.text


def test_the_default_limit_is_four_hours() -> None:
    response = _upload(
        ("long.wav", media.wav(4.5 * HOUR, rate=20), "audio/wav"),
        ("day.wav", media.wav(4 * HOUR, rate=20), "audio/wav"),
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert [job["filename"] for job in body["jobs"]] == ["day.wav"]
    (rejected,) = body["rejected"]
    assert rejected["reason"] == (
        "This recording lasts 4 hours 30 minutes. Audio and video files longer "
        "than 4 hours cannot be processed."
    )


@pytest.mark.parametrize(
    ("seconds", "status"),
    [(360, 201), (364, 201), (367, 400)],
    ids=["at the limit", "within the margin", "over the margin"],
)
def test_a_margin_is_left_for_readers_that_differ(
    seconds: float, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")

    assert _upload(_recording("talk.wav", seconds)).status_code == status


@pytest.mark.parametrize(
    ("hours", "seconds", "length", "limit"),
    [
        # Whole minutes would read as within the limit, so seconds are shown.
        ("1", HOUR + 8, "1 hour 8 seconds", "1 hour"),
        ("4", 4 * HOUR + 6, "4 hours 6 seconds", "4 hours"),
        ("4", 4 * HOUR + 125, "4 hours 2 minutes", "4 hours"),
        # A limit that is no whole number of minutes is named as it is.
        ("0.125", 470, "7 minutes 50 seconds", "7 minutes 30 seconds"),
        ("0.125", 500, "8 minutes", "7 minutes 30 seconds"),
    ],
)
def test_the_refusal_states_the_true_length_and_limit(
    hours: str,
    seconds: int,
    length: str,
    limit: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", hours)

    response = _upload(("talk.wav", media.wav(seconds, rate=20), "audio/wav"))

    assert _errors(response) == [
        (
            f"talk.wav: This recording lasts {length}. Audio and video files longer "
            f"than {limit} cannot be processed."
        )
    ]


def test_a_video_the_reader_does_not_know_is_left_to_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # AVI is not accepted as shipped, but an operator can allow it, and
    # Prepare-Audio takes it. It must not be measured as if it were an MP3.
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")
    monkeypatch.setattr(
        settings,
        "allowed_mime_types",
        [*settings.allowed_mime_types, "video/x-msvideo"],
    )
    # 30 s of sound and 4 MB of picture: read as MP3, more than 8 minutes.
    avi = b"RIFF\0\0\0\0AVI LIST" + bytes(16) + media.mp3(30, kbps=64)

    response = _upload(("clip.avi", avi + b"\x11" * 4_000_000, "video/x-msvideo"))

    assert response.status_code == 201, response.text
    assert response.json()["jobs"][0]["pipeline"] == "transcription"


@pytest.mark.parametrize(
    "file",
    [
        ("browser.webm", media.webm(None), "video/webm"),
        ("piped.flac", media.flac(0), "audio/flac"),
        (
            "live.mp4",
            media.movie(media.track(0, declared=0, sampled=0)),
            "video/mp4",
        ),
    ],
    ids=["webm without duration", "flac without sample count", "fragmented mp4"],
)
def test_a_recording_of_unknown_length_is_accepted(
    file: tuple[str, bytes, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")

    assert _upload(file).status_code == 201


def test_a_fault_in_the_reader_does_not_refuse_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")

    with patch(
        "rag_processor.routing.media_duration.measure_length",
        side_effect=IndexError("parser fault"),
    ):
        response = _upload(_recording("talk.wav", 450))

    assert response.status_code == 201, response.text


def test_documents_are_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    measure = MagicMock()
    monkeypatch.setattr(ingest, "read_length", measure)

    assert _upload(("note.md", b"# Note\n", "text/markdown")).status_code == 201
    measure.assert_not_called()


def test_nothing_is_refused_when_files_are_only_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")
    monkeypatch.setattr(settings, "enqueue_enabled", False)

    assert _upload(_recording("talk.wav", 450)).status_code == 201


def test_the_limit_has_to_be_one_the_service_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for value in ("0", "0.05", "-1", "nan", "inf", "four"):
        monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", value)
        with pytest.raises(ConfigurationError, match="max_duration_hours"):
            load_pipeline_config(SHIPPED)


def _lengths_of_jobs(*files: tuple[str, bytes, str]) -> list[float | None]:
    """Upload files and return the length kept on each job."""
    with patch("rag_processor.api.ingest.enqueue_batch_jobs") as enqueue:
        response = _upload(*files)
    assert response.status_code == 201, response.text
    _batch, jobs = enqueue.call_args.args
    return [job.duration_seconds for job in jobs]


@pytest.mark.parametrize("name", RECORDINGS)
def test_the_length_of_a_recording_is_kept_on_its_job(name: str) -> None:
    (seconds,) = _lengths_of_jobs(_recording(name, 450))

    assert seconds == pytest.approx(450, abs=1)


def test_the_length_is_kept_where_the_service_has_no_limit() -> None:
    with patch("rag_processor.api.ingest.duration_limit", return_value=None):
        (seconds,) = _lengths_of_jobs(_recording("talk.wav", 450))

    assert seconds == pytest.approx(450)


@pytest.mark.parametrize(
    "file",
    [
        ("browser.webm", media.webm(None), "video/webm"),
        # Varying bit rate and no frame count: the reading is only a floor
        ("vbr.mp3", media.id3() + media.mp3(30) + media.mp3(30, kbps=64), "audio/mpeg"),
        # The first fragment only: the rest of the recording follows it
        (
            "frag.m4a",
            media.movie(media.track(5), media.box(b"mvex"), brand=b"M4A "),
            "audio/mp4",
        ),
        ("note.md", b"# Note\n", "text/markdown"),
    ],
    ids=["no duration", "only a floor", "a first fragment", "a document"],
)
def test_no_length_is_kept_where_it_is_not_known(
    file: tuple[str, bytes, str],
) -> None:
    assert _lengths_of_jobs(file) == [None]


def test_a_floor_under_the_length_still_refuses_a_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREPARE_AUDIO_MAX_DURATION_HOURS", "0.1")
    content = media.id3() + media.mp3(400) + media.mp3(400, kbps=64)

    response = _upload(("vbr.mp3", content, "audio/mpeg"))

    assert response.status_code == 400, response.text
    (error,) = _errors(response)
    assert "cannot be processed" in error
