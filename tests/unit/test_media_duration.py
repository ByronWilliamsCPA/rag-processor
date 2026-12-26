"""The length of a recording is read from its headers, and never overstated.

The gateway refuses recordings over Prepare-Audio's limit. A figure longer than
the one FFprobe gives the service would refuse a recording that the service
takes, so wherever the two could differ, the reader has to give less, or nothing.
"""

from __future__ import annotations

import io
import json
import random
import shutil
import struct
import subprocess
from typing import TYPE_CHECKING

import pytest

from rag_processor.routing import media_duration
from rag_processor.routing.media_duration import (
    measure_length,
    read_length,
)
from tests.unit import media_samples as media

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _seconds_of(path: Path) -> float | None:
    length = read_length(path)
    return None if length is None else length.seconds


def _seconds(content: bytes) -> float | None:
    length = measure_length(io.BytesIO(content), len(content))
    return None if length is None else length.seconds


# --- Every format ------------------------------------------------------------

WHOLE_FILES: dict[str, tuple[Callable[[], bytes], float]] = {
    "wav": (lambda: media.wav(90), 90),
    "wav 16 bit stereo": (lambda: media.wav(90, channels=2, bits=16), 90),
    "wav float": (lambda: media.wav(90, bits=32, tag=3), 90),
    "wav extensible": (
        lambda: media.wav_extensible(90, valid_bits=16, bits=16),
        90,
    ),
    "wav adpcm": (lambda: media.wav(90, tag=2, byte_rate=57, fact=9000), 90),
    "rf64": (lambda: media.rf64(90), 90),
    "flac": (lambda: media.flac(90), 90),
    "flac behind id3": (lambda: media.id3() + media.flac(90), 90),
    "ogg opus": (lambda: media.ogg(90, "opus"), 90),
    "ogg vorbis": (lambda: media.ogg(90, "vorbis"), 90),
    "ogg speex": (lambda: media.ogg(90, "speex"), 90),
    "ogg flac": (lambda: media.ogg(90, "flac"), 90),
    "mp4": (lambda: media.mp4(90), 90),
    "m4a": (lambda: media.mp4(90, b"M4A "), 90),
    "mov": (lambda: media.mp4(90, b"qt  "), 90),
    "mp4 with 64-bit header": (lambda: media.movie(media.track(90, version=1)), 90),
    "mp4 with the headers last": (
        lambda: media.movie(media.track(90), moov_last=True),
        90,
    ),
    "webm": (lambda: media.webm(90), 90),
    "webm with fine ticks": (lambda: media.webm(90, scale=1000), 90),
    "mp3": (lambda: media.mp3(90), 90),
    "mp3 behind id3": (lambda: media.id3(5000) + media.mp3(90), 90),
    "mp3 behind junk": (lambda: bytes(3000) + media.mp3(90), 90),
}


@pytest.mark.parametrize("name", WHOLE_FILES)
def test_the_length_is_read(name: str) -> None:
    build, seconds = WHOLE_FILES[name]

    assert _seconds(build()) == pytest.approx(seconds, abs=0.1)


@pytest.mark.parametrize("name", WHOLE_FILES)
def test_a_cut_off_file_is_never_measured_longer(name: str) -> None:
    build, seconds = WHOLE_FILES[name]
    content = build()
    rng = random.Random(name)
    cuts = {*range(min(400, len(content))), len(content) - 1}
    cuts |= {rng.randrange(len(content)) for _ in range(200)}

    for cut in cuts:
        measured = _seconds(content[:cut])
        assert measured is None or 0 < measured <= seconds + 0.1, cut


@pytest.mark.parametrize("name", WHOLE_FILES)
def test_a_damaged_header_does_no_harm(name: str) -> None:
    content = WHOLE_FILES[name][0]()
    rng = random.Random(name)
    extremes = (b"\0\0\0\0", b"\xff\xff\xff\xff", b"\x7f\xff\xff\xff", b"\0\0\0\x01")

    for _ in range(300):
        damaged = bytearray(content)
        for _ in range(rng.randrange(1, 8)):
            where = rng.randrange(min(len(damaged), 600))
            damaged[where : where + 4] = rng.choice((*extremes, rng.randbytes(4)))
        # Raises on a parser fault; `read_length` would hide one.
        measured = _seconds(bytes(damaged))
        assert measured is None or measured > 0


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not a recording at all",
        b"RIFF",
        b"RIFF\0\0\0\0WAVE",
        b"fLaC",
        b"OggS",
        b"\x1aE\xdf\xa3",
        b"\0\0\0\x08ftyp",
        b"ID3\x04\0\0\x7f\x7f\x7f\x7f" + bytes(100),  # a tag longer than the file
        b"\xff" * 1000,
        b"\xff\xfb\x90\0" + bytes(100),  # a single MPEG frame
    ],
)
def test_what_is_not_a_recording_has_no_length(content: bytes) -> None:
    assert _seconds(content) is None


# --- WAV ----------------------------------------------------------------------


def test_wav_data_claimed_but_missing_does_not_count() -> None:
    assert _seconds(media.wav(90, declared=0x7FFFFFF0)) == pytest.approx(90)


@pytest.mark.parametrize("declared", [0, 0xFFFFFFFF])
def test_wav_with_no_data_size_runs_to_the_end(declared: int) -> None:
    # A recorder that could not go back to fill in the header.
    assert _seconds(media.wav(90, declared=declared)) == pytest.approx(90)


def test_wav_data_behind_the_declared_size_does_not_count() -> None:
    assert _seconds(media.wav(90, declared=100 * 30)) == pytest.approx(30)


def test_wav_chunk_behind_the_data_does_not_count() -> None:
    tail = media.wav_chunk(b"LIST", bytes(5000))

    assert _seconds(media.wav(90, after=tail)) == pytest.approx(90)


def test_wav_of_wider_stored_samples_is_not_overstated() -> None:
    # 16 valid bits in 32-bit containers: FFprobe may go by the valid bits and
    # say twice as long. The container is what takes up the room.
    content = media.wav_extensible(90, valid_bits=16, bits=32)

    assert _seconds(content) == pytest.approx(90)


@pytest.mark.parametrize(
    ("fact", "expected"),
    [(None, None), (2_000_000_000, 90), (100 * 40, 40)],
    ids=["no fact chunk", "fact too high", "fact too low"],
)
def test_compressed_wav_takes_the_shorter_of_its_two_figures(
    fact: int | None, expected: float | None
) -> None:
    content = media.wav(90, tag=2, byte_rate=57, fact=fact)

    assert _seconds(content) == (None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize(
    "tag", [0x0002, 0x0011, 0x0020, 0x028F], ids=["microsoft", "ima", "yamaha", "g722"]
)
def test_adpcm_wav_is_not_measured_by_a_wrong_byte_rate(tag: int) -> None:
    # FFmpeg writes up to four times the true byte rate for some of these.
    content = media.wav(90, bits=4, tag=tag, byte_rate=50, fact=9000)
    content = content.replace(struct.pack("<II", 100, 50), struct.pack("<II", 100, 200))

    assert _seconds(content) == pytest.approx(90)


def test_adpcm_wav_sample_count_beyond_the_data_is_capped() -> None:
    content = media.wav(90, bits=4, tag=0x11, byte_rate=50, fact=2_000_000_000)

    assert _seconds(content) == pytest.approx(90)


# --- FLAC ---------------------------------------------------------------------


def test_flac_written_to_a_pipe_has_no_length() -> None:
    assert _seconds(media.flac(0)) is None


# --- Ogg ----------------------------------------------------------------------


def test_ogg_cut_from_a_longer_stream_is_not_counted_from_zero() -> None:
    content = media.ogg(90, begins_at=36_000)

    assert _seconds(content) == pytest.approx(90)


def test_ogg_page_with_a_wrong_checksum_is_passed_over() -> None:
    broken = bytearray(media.ogg_page(bytes(10), granule=48_000 * 36_000, sequence=4))
    broken[-1] ^= 1

    assert _seconds(media.ogg(90) + bytes(broken)) == pytest.approx(90)


@pytest.mark.parametrize(
    "content",
    [
        media.ogg(90) + media.ogg(90, serial=2),
        media.ogg_page(b"OpusHead" + bytes(11), granule=0, flags=0x02)
        + media.ogg(90, serial=2),
        media.ogg(90) + bytes(70_000),
        media.ogg_page(b"\x80theora" + bytes(40), granule=0, flags=0x02)
        + media.ogg_page(bytes(10), granule=5),
    ],
    ids=["chained streams", "two streams at once", "no page at the end", "video"],
)
def test_ogg_that_does_not_settle_the_question_has_no_length(content: bytes) -> None:
    assert _seconds(content) is None


# --- MP4, M4A and QuickTime ---------------------------------------------------


@pytest.mark.parametrize("movie_seconds", [0, 1, 1_000_000])
def test_mp4_movie_header_is_not_believed(movie_seconds: float) -> None:
    content = media.movie(media.track(90), movie_seconds=movie_seconds)

    assert _seconds(content) == pytest.approx(90)


@pytest.mark.parametrize(
    ("trak", "expected"),
    [
        (media.track(90, declared=36_000), 90),
        (media.track(90, sampled=36_000), 90),
        (media.track(90, edits=((30, 0),)), 30),
        (media.track(90, edits=((36_000, 0),)), 90),
        # A gap before the sound delays it; it is not length of the sound.
        (media.track(90, edits=((50, -1), (90, 0))), 90),
        (media.track(90, edits=((0, 0),)), 90),
    ],
    ids=[
        "header longer than samples",
        "samples longer than header",
        "edit list cuts",
        "edit list too long",
        "edit list starts with a gap",
        "edit list without lengths",
    ],
)
def test_mp4_track_takes_its_shortest_figure(trak: bytes, expected: float) -> None:
    assert _seconds(media.movie(trak)) == pytest.approx(expected)


@pytest.mark.parametrize("seconds", [(90, 30), (30, 90)], ids=["video", "sound"])
def test_mp4_lasts_as_long_as_its_longest_track(seconds: tuple[int, int]) -> None:
    video, sound = seconds
    content = media.movie(media.track(video, handler=b"vide"), media.track(sound))

    assert _seconds(content) == pytest.approx(90)


def test_mp4_tracks_that_are_not_played_do_not_count() -> None:
    content = media.movie(media.track(30), media.track(36_000, handler=b"text"))

    assert _seconds(content) == pytest.approx(30)


def test_fragmented_mp4_has_no_length() -> None:
    content = media.movie(media.track(0, declared=0, sampled=0))

    assert _seconds(content) is None


def test_mp4_negative_sample_durations_are_not_counted() -> None:
    entries = struct.pack(">IIII", 900, 100, 5, 0xFFFFFFFF)
    content = media.movie(media.track(90, declared=36_000))
    old = media.box(b"stts", struct.pack(">II", 0, 1), struct.pack(">II", 900, 100))
    new = media.box(b"stts", struct.pack(">II", 0, 2), entries)
    content = content.replace(old, new)
    for name in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
        at = content.index(name) - 4
        size = int.from_bytes(content[at : at + 4]) + 8
        content = content[:at] + size.to_bytes(4) + content[at + 4 :]

    assert _seconds(content) == pytest.approx(90)


def test_mp4_of_an_absurd_length_has_none() -> None:
    content = media.movie(media.track(5_000_000, scale=1))

    assert _seconds(content) is None


# --- WebM ---------------------------------------------------------------------


def test_webm_from_a_browser_recorder_has_no_length() -> None:
    assert _seconds(media.webm(None)) is None


@pytest.mark.parametrize("ticks", [float("nan"), float("inf"), -5.0, 0.0, 1e300])
def test_webm_duration_that_is_no_length_is_ignored(ticks: float) -> None:
    assert _seconds(media.webm(None, ticks=ticks)) is None


# --- MPEG audio ---------------------------------------------------------------


def test_mp3_with_a_frame_count_uses_it() -> None:
    frames = round(90 / media.MP3_FRAME_SECONDS)
    content = media.xing_frame(frames) + media.mp3(90, kbps=16)

    assert _seconds(content) == pytest.approx(90, abs=0.1)


def test_mp3_frame_count_beyond_what_the_file_can_hold_is_capped() -> None:
    content = media.xing_frame(100_000_000) + media.mp3(90)

    assert _seconds(content) == pytest.approx(90, abs=0.2)


def test_joined_mp3_files_are_not_measured_longer_than_their_first_count() -> None:
    frames = round(30 / media.MP3_FRAME_SECONDS)
    first = media.xing_frame(frames, 0) + media.mp3(30)
    first = media.xing_frame(frames, len(first)) + media.mp3(30)

    assert _seconds(first + media.mp3(600)) == pytest.approx(30, abs=0.1)


def test_mp3_whose_bit_rate_varies_is_not_overstated() -> None:
    # FFprobe divides the size by the bit rate of the first frames: here the
    # quiet ones, so it says far longer than the file is. Frames further on
    # show a higher rate, and the reader goes by the highest it sees.
    content = media.mp3(30) + media.mp3(30, kbps=64)

    measured = _seconds(content)

    assert measured is not None
    assert measured <= len(content) * 8 / 64_000


@pytest.mark.parametrize(
    "tag",
    [
        b"TAG" + bytes(125),
        bytes(3000)
        + b"APETAGEX"
        + struct.pack("<IIII", 2000, 3032, 1, 0x80000000)
        + bytes(8),
    ],
    ids=["id3v1", "ape"],
)
def test_mp3_tags_at_the_end_are_not_counted_as_sound(tag: bytes) -> None:
    content = media.mp3(90)
    if b"APETAGEX" in tag:
        footer = tag[tag.index(b"APETAGEX") :]
        tag = bytes(32) + bytes(3000 - 32) + footer  # header, items, footer

    assert _seconds(content + tag) == pytest.approx(90, abs=0.1)


# Anything the reader does not know is read as MPEG audio. A container of
# another kind can hold such frames among far more bytes of picture, and size
# over bit rate would then say many times the true length. libmagic calls only a
# file that opens with an ID3 tag or a frame audio/mpeg.
@pytest.mark.parametrize(
    "opening",
    [b"RIFF\0\0\0\0AVI LIST", b"\0\0\x01\xba", b"BW64\xff\xff\xff\xffWAVE"],
    ids=["avi", "mpeg program stream", "bw64"],
)
def test_sound_inside_an_unknown_container_has_no_length(opening: bytes) -> None:
    # 30 s of sound and 2 MB of picture: read as MP3, 280 s.
    content = opening + bytes(16) + media.mp3(30, kbps=64) + b"\x11" * 2_000_000

    assert _seconds(content) is None


# --- A length, or only a floor under it ---------------------------------------


def _whole(content: bytes) -> bool:
    length = measure_length(io.BytesIO(content), len(content))
    assert length is not None
    return length.whole


@pytest.mark.parametrize(
    "content",
    [
        media.wav(90),
        media.flac(90),
        media.ogg(90),
        media.mp4(90),
        media.webm(90),
        media.mp3(90),
        media.id3() + media.mp3(90, kbps=64),
        media.xing_frame(round(90 / media.MP3_FRAME_SECONDS)) + media.mp3(90, kbps=16),
    ],
    ids=["wav", "flac", "ogg", "mp4", "webm", "cbr mp3", "id3 mp3", "counted mp3"],
)
def test_a_length_that_the_headers_give_is_whole(content: bytes) -> None:
    assert _whole(content)


def test_the_first_fragment_of_an_mp4_is_only_a_floor() -> None:
    """As FFmpeg writes with `-movflags frag_keyframe`: the rest follows."""
    opening = media.movie(media.track(5), media.box(b"mvex", bytes(8)))

    length = measure_length(io.BytesIO(opening), len(opening))

    assert length == (pytest.approx(5), False)


@pytest.mark.parametrize(
    "trak",
    [
        media.track(90, declared=600),
        media.track(600, declared=90),
    ],
    ids=["samples missing", "header short"],
)
def test_an_mp4_whose_header_and_samples_disagree_is_not_whole(trak: bytes) -> None:
    assert not _whole(media.movie(trak))


def test_the_rounding_of_an_mp4_header_leaves_its_length_whole() -> None:
    assert _whole(media.movie(media.track(90, declared=90.04)))


@pytest.mark.parametrize("fact", [90, 2_000_000_000], ids=["too low", "too high"])
def test_a_compressed_wav_whose_figures_disagree_is_not_whole(fact: int) -> None:
    # The sample count says 0.9 s, or months; the data holds 90 s.
    assert not _whole(media.wav(90, tag=2, byte_rate=57, fact=fact))


def test_the_padding_of_a_compressed_wav_leaves_its_length_whole() -> None:
    # The sample count leaves out what fills up the last block.
    assert _whole(media.wav(90, tag=2, byte_rate=57, fact=8950))


def test_an_mp3_of_varying_bit_rate_without_a_count_is_only_a_floor() -> None:
    assert not _whole(media.mp3(30) + media.mp3(30, kbps=64))


@pytest.mark.parametrize(
    "content",
    [
        # More frames claimed than the file can hold
        media.xing_frame(100_000_000) + media.mp3(90),
        # Much longer than its header says, as joined files are
        media.xing_frame(round(30 / media.MP3_FRAME_SECONDS), 4000) + media.mp3(600),
        # Much shorter, as a file cut off is
        media.xing_frame(round(600 / media.MP3_FRAME_SECONDS), 600_000) + media.mp3(30),
    ],
    ids=["count beyond the file", "joined", "cut off"],
)
def test_an_mp3_whose_header_and_size_disagree_is_not_whole(content: bytes) -> None:
    assert not _whole(content)


# --- Cost ---------------------------------------------------------------------


class _Counting(io.BytesIO):
    """A file that counts what is read from it."""

    total = 0

    def read(self, size: int | None = -1) -> bytes:
        data = super().read(size)
        self.total += len(data)
        return data


_MIB = 1024 * 1024


@pytest.mark.parametrize(
    "content",
    [
        b"\xff" * (8 * _MIB),
        b"OggS" * (2 * _MIB),
        media.box(b"ftyp", b"isom") + media.box(b"free") * 500_000,
        b"RIFF\0\0\0\0WAVE" + b"junk\0\0\0\0" * 500_000,
        media.webm(None)[:-60] + b"\xec\x80" * 500_000,
        media.movie(
            *[
                media.box(
                    b"trak",
                    media.box(
                        b"mdia",
                        media.box(
                            b"minf",
                            media.box(
                                b"stbl",
                                media.box(
                                    b"stts",
                                    struct.pack(">II", 0, 0xFFFFFFFF),
                                    bytes(4 * _MIB),
                                ),
                            ),
                        ),
                    ),
                )
            ]
            * 16
        ),
    ],
    ids=[
        "all ones",
        "all page marks",
        "empty boxes",
        "empty chunks",
        "voids",
        "tables",
    ],
)
def test_a_hostile_file_costs_little(content: bytes) -> None:
    stream = _Counting(content)

    assert measure_length(stream, len(content)) is None
    assert stream.total <= 33 * _MIB


# --- From disk ----------------------------------------------------------------


def test_a_file_is_read_from_disk(tmp_path: Path) -> None:
    path = tmp_path / "recording"
    path.write_bytes(media.wav(90))

    assert _seconds_of(path) == pytest.approx(90)


def test_a_file_that_cannot_be_opened_has_no_length(tmp_path: Path) -> None:
    assert read_length(tmp_path / "missing") is None


def test_a_fault_in_the_reader_gives_no_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object) -> None:
        msg = "parser fault"
        raise IndexError(msg)

    monkeypatch.setattr(media_duration, "measure_length", fail)
    path = tmp_path / "recording"
    path.write_bytes(media.wav(90))

    assert read_length(path) is None


# --- Against FFprobe -----------------------------------------------------------

# Name of the output and the FFmpeg options that write it. Each is 20 s long.
_FFMPEG_FILES = {
    "pcm.wav": [],
    "adpcm.wav": ["-c:a", "adpcm_ms"],
    "ima.wav": ["-c:a", "adpcm_ima_wav"],
    "ima-stereo.wav": ["-ac", "2", "-c:a", "adpcm_ima_wav"],
    "yamaha.wav": ["-ar", "8000", "-c:a", "adpcm_yamaha"],
    "g722.wav": ["-ar", "16000", "-c:a", "g722"],
    "cbr.mp3": ["-c:a", "libmp3lame", "-b:a", "64k"],
    "vbr.mp3": ["-c:a", "libmp3lame", "-q:a", "6"],
    "bare.mp3": ["-c:a", "libmp3lame", "-b:a", "32k", "-write_xing", "0"],
    "audio.flac": ["-c:a", "flac"],
    "opus.ogg": ["-c:a", "libopus"],
    "vorbis.ogg": ["-c:a", "libvorbis"],
    "audio.m4a": ["-c:a", "aac"],
    "audio.mov": ["-c:a", "aac"],
    "audio.webm": ["-c:a", "libopus"],
}


def _ffprobe_seconds(path: Path) -> float:
    """Measure a file as Prepare-Audio does."""
    command = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format"]
    result = subprocess.run(  # noqa: S603 - fixed command, no user input
        [*command, str(path)], capture_output=True, check=True, timeout=30
    )
    return float(json.loads(result.stdout)["format"]["duration"])


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg is not installed",
)
@pytest.mark.parametrize("name", _FFMPEG_FILES)
def test_the_reader_agrees_with_ffprobe(name: str, tmp_path: Path) -> None:
    path = tmp_path / name
    source = ["-f", "lavfi", "-i", "sine=frequency=300:duration=20"]
    command = ["ffmpeg", "-loglevel", "error", "-nostdin", *source]
    written = subprocess.run(  # noqa: S603 - fixed command, no user input
        [*command, *_FFMPEG_FILES[name], str(path)],
        capture_output=True,
        check=False,
        timeout=60,
    )
    if written.returncode != 0:
        pytest.skip("this FFmpeg has no encoder for it")

    measured = _seconds_of(path)

    service = _ffprobe_seconds(path)
    assert measured is not None
    # Never longer; shorter by at most the first page of an Ogg stream.
    assert service - 1.5 <= measured <= service + 0.2
