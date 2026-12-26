"""How long a recording lasts, read from the headers of its container.

Prepare-Audio refuses recordings over its length limit. It measures them with
FFprobe: the duration of the container, or of the audio stream if the container
gives none. This module reads the same headers, so that the gateway can refuse
such a recording at upload.

The figure aims never to be longer than FFprobe's. Where FFprobe estimates, or
where headers disagree, the shorter reading is taken; where that cannot be done,
the answer is None. A caller that refuses only recordings measured well over the
limit therefore does not refuse one that Prepare-Audio takes.

Such a shorter reading is not the length of the recording, only a floor under it.
`Length.whole` says which of the two a figure is, for a caller that needs the
length itself (the time estimate does).

Read are WAV, FLAC, MPEG audio (MP3), Ogg (Vorbis, Opus, Speex, FLAC), MP4,
M4A and QuickTime, and WebM or Matroska. Nothing is decoded.

# #CRITICAL: Security: the files are untrusted. A header may be cut short or
# lie about any length, count or offset.
# #VERIFY: every read goes through `_Source`, which limits their number and size,
# and every loop has its own bound. test_media_duration.py damages real layouts;
# fuzz/fuzz_media_duration.py.
"""

from __future__ import annotations

import operator
import os
import struct
import zlib
from typing import TYPE_CHECKING, BinaryIO, NamedTuple, cast

from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

logger = get_logger(__name__)

# All reads of one file together. A real recording needs a small part of this:
# the most is a long video with one table entry for every frame.
_MAX_READS = 30_000
_MAX_BYTES_READ = 32 * 1024 * 1024
# Entries of MP4 time-to-sample tables added up in one file, which is what costs
# the most time. Eight hours of video at 30 frames a second have 864,000.
_MAX_STTS_ENTRIES = 1_000_000
# No upload holds a longer recording: such a figure comes from a broken header.
_IMPLAUSIBLE_SECONDS = 1000 * 3600


class _GiveUpError(Exception):
    """The length cannot be told from this file."""


class _Source:
    """Bounded reads from a file that may say anything about itself.

    Args:
        stream (BinaryIO): The file, seekable.
        size (int): Its size in bytes.
    """

    def __init__(self, stream: BinaryIO, size: int) -> None:
        self._stream = stream
        self.size = size
        self._reads = 0
        self._bytes = 0
        self.table_entries = _MAX_STTS_ENTRIES  # still allowed to be added up
        self.floor_only = False  # set where the reading may be well short

    def at(self, offset: int, length: int) -> bytes:
        """Read at an offset.

        Args:
            offset (int): Where to read. Outside the file, nothing is read.
            length (int): How many bytes to read.

        Returns:
            bytes: The bytes, fewer than asked for if the file ends.

        Raises:
            _GiveUpError: If reading this file has cost too much.
        """
        self._reads += 1
        self._bytes += max(length, 0)
        if self._reads > _MAX_READS or self._bytes > _MAX_BYTES_READ:
            raise _GiveUpError
        if length <= 0 or not 0 <= offset < self.size:
            return b""
        self._stream.seek(offset)
        return self._stream.read(length)

    def exactly(self, offset: int, length: int) -> bytes:
        """Read bytes that have to be there.

        Args:
            offset (int): Where to read.
            length (int): How many bytes to read.

        Returns:
            bytes: Exactly `length` bytes.

        Raises:
            _GiveUpError: If the file ends before them.
        """
        data = self.at(offset, length)
        if len(data) < length:
            raise _GiveUpError
        return data


class Length(NamedTuple):
    """What the headers say about how long a recording lasts.

    Attributes:
        seconds (float): The reading, never meant to be above FFprobe's.
        whole (bool): False if it is only a floor: the recording may well last
            longer (an MP3 of varying bit rate that states no frame count, or a
            fragmented MP4 that lists its first fragment in front).
    """

    seconds: float
    whole: bool


def read_length(path: Path) -> Length | None:
    """Read how long a recording lasts.

    Blocks on file access, so it must not run on the event loop.

    Args:
        path (Path): The recording.

    Returns:
        Length | None: The reading, or None if nothing can be told.
    """
    try:
        with path.open("rb") as stream:
            return measure_length(stream, os.fstat(stream.fileno()).st_size)
    except Exception:
        # Whatever went wrong in here, it must not get the file refused.
        logger.warning("Cannot read the length of a recording", exc_info=True)
        return None


def read_duration(path: Path) -> float | None:
    """Read how many seconds a recording lasts, at the least.

    Blocks on file access, so it must not run on the event loop.

    Args:
        path (Path): The recording.

    Returns:
        float | None: Seconds, or None if that cannot be told.
    """
    length = read_length(path)
    return None if length is None else length.seconds


def measure_length(stream: BinaryIO, size: int) -> Length | None:
    """Read how long an open recording lasts.

    The format is told from the content, as FFprobe does, not from the name.

    Args:
        stream (BinaryIO): The recording, seekable.
        size (int): Its size in bytes.

    Returns:
        Length | None: The reading, or None if nothing can be told.
    """
    source = _Source(stream, size)
    try:
        start = _after_id3_tags(source)
        head = source.at(start, 12)
        if head[:4] in {b"RIFF", b"RF64"} and head[8:12] == b"WAVE":
            seconds = _wav(source, start, rf64=head[:4] == b"RF64")
        elif head[:4] == b"fLaC":
            seconds = _flac(source, start)
        elif head[:4] == b"OggS":
            seconds = _ogg(source, start)
        elif head[:4] == _EBML_SIGNATURE:
            seconds = _matroska(source, start)
        elif head[4:8] in _MP4_FIRST_BOXES:
            seconds = _mp4(source, start)
        else:
            seconds = _mpeg_audio(source, start)
    except _GiveUpError:
        return None
    # Not-a-number fails both comparisons.
    if seconds is None or not 0 < seconds <= _IMPLAUSIBLE_SECONDS:
        return None
    return Length(seconds, not source.floor_only)


def measure_duration(stream: BinaryIO, size: int) -> float | None:
    """Read how many seconds an open recording lasts, at the least.

    Args:
        stream (BinaryIO): The recording, seekable.
        size (int): Its size in bytes.

    Returns:
        float | None: Seconds, or None if that cannot be told.
    """
    length = measure_length(stream, size)
    return None if length is None else length.seconds


# --- ID3 ----------------------------------------------------------------------

_MAX_ID3_TAGS = 16
_ID3_HEADER = 10


def _after_id3_tags(source: _Source) -> int:
    """Find where the audio starts, behind any ID3v2 tags.

    Args:
        source (_Source): The file.

    Returns:
        int: Offset of the first byte after the tags.
    """
    offset = 0
    for _ in range(_MAX_ID3_TAGS):
        header = source.at(offset, _ID3_HEADER)
        if (
            len(header) < _ID3_HEADER
            or header[:3] != b"ID3"
            or any(byte & 0x80 for byte in header[6:10])
        ):
            break
        size = header[6] << 21 | header[7] << 14 | header[8] << 7 | header[9]
        footer = _ID3_HEADER if header[5] & 0x10 else 0
        offset += _ID3_HEADER + size + footer
    return offset


# --- WAV ----------------------------------------------------------------------

_MAX_CHUNKS = 1000
_UNSET_SIZES = frozenset({0, 0xFFFFFFFF})
# Format tags whose samples all have the same size: PCM, IEEE float, A-law and
# mu-law. For them the length follows from the amount of data.
_PCM_TAGS = frozenset({1, 3, 6, 7})
# Microsoft, IMA and Yamaha ADPCM and G.722, which at four bits hold two samples
# a byte.
_ADPCM_TAGS = frozenset({0x0002, 0x0011, 0x0020, 0x028F})
_ADPCM_BITS = 4
_EXTENSIBLE_TAG = 0xFFFE


class _WavChunks(NamedTuple):
    """The parts of a WAV file that say how long it is.

    Attributes:
        format (bytes): Start of the `fmt ` chunk.
        audio_bytes (int): Bytes of audio that are both declared and present.
        samples (int | None): Sample count of the `fact` chunk.
    """

    format: bytes
    audio_bytes: int
    samples: int | None


def _wav(source: _Source, start: int, *, rf64: bool) -> float | None:
    """Measure a WAV file.

    Args:
        source (_Source): The file.
        start (int): Where the RIFF header is.
        rf64 (bool): Whether 64-bit sizes are in a `ds64` chunk.

    Returns:
        float | None: Seconds, or None.
    """
    chunks = _wav_chunks(source, start, rf64=rf64)
    if chunks is None or len(chunks.format) < 16:
        return None
    tag, channels, rate, byte_rate, block_align, bits = struct.unpack_from(
        "<HHIIHH", chunks.format
    )
    if tag == _EXTENSIBLE_TAG and len(chunks.format) >= 26:
        valid_bits, _mask, tag = struct.unpack_from("<HIH", chunks.format, 18)
        bits = max(bits, valid_bits)
    if not rate or not channels:
        return None
    if tag in _PCM_TAGS:
        # The larger of the two sizes of a sample frame: the shorter reading.
        frame = max(block_align, channels * ((bits + 7) // 8))
        return chunks.audio_bytes / frame / rate if bits else None
    return _compressed_wav(
        source,
        chunks,
        tag=tag,
        bits=bits,
        channels=channels,
        rate=rate,
        byte_rate=byte_rate,
    )


def _compressed_wav(
    source: _Source,
    chunks: _WavChunks,
    *,
    tag: int,
    bits: int,
    channels: int,
    rate: int,
    byte_rate: int,
) -> float | None:
    """Measure the compressed audio of a WAV file.

    Args:
        source (_Source): The file.
        chunks (_WavChunks): The parts of the file.
        tag (int): Codec tag of the format chunk.
        bits (int): Bits per sample.
        channels (int): Channel count, not 0.
        rate (int): Samples a second, not 0.
        byte_rate (int): Bytes a second, or 0.

    Returns:
        float | None: Seconds, or None.
    """
    # #ASSUME: Data Integrity: FFprobe takes the length of compressed audio from
    # the sample count in `fact`, or from the byte rate. Either may be wrong.
    # #VERIFY: the count is capped by what the data can hold, and nothing is
    # said without it.
    if chunks.samples is None:
        return None
    if tag in _ADPCM_TAGS and bits == _ADPCM_BITS:
        # FFmpeg writes a wrong byte rate for IMA ADPCM, Yamaha ADPCM and G.722,
        # up to four times the true one.
        held = chunks.audio_bytes * 2 / channels
    else:
        held = chunks.audio_bytes / byte_rate * rate if byte_rate else 0
    if not held:
        return None
    # #EDGE: Data Integrity: the two differ by the padding of the last block and
    # by the block headers. Far apart, one is wrong, and which cannot be told.
    # #VERIFY: the shorter is then only a floor; test_media_duration.py.
    apart = abs(chunks.samples - held)
    source.floor_only = apart > max(chunks.samples, held) / 16 + rate
    return min(chunks.samples, held) / rate


def _wav_chunks(source: _Source, start: int, *, rf64: bool) -> _WavChunks | None:
    """Walk the chunks of a WAV file.

    Args:
        source (_Source): The file.
        start (int): Where the RIFF header is.
        rf64 (bool): Whether 64-bit sizes are in a `ds64` chunk.

    Returns:
        _WavChunks | None: The parts found, or None without format or data.
    """
    position = start + 12
    format_chunk: bytes | None = None
    samples: int | None = None
    large_size: int | None = None
    audio: list[int] = []
    for _ in range(_MAX_CHUNKS):
        header = source.at(position, 8)
        if len(header) < 8:
            break
        name, length = header[:4], int.from_bytes(header[4:], "little")
        body = position + 8
        if name == b"fmt " and format_chunk is None:
            format_chunk = source.at(body, min(length, 40))
        elif name == b"fact" and length >= 4:
            samples = int.from_bytes(source.exactly(body, 4), "little")
        elif name == b"ds64" and rf64 and length >= 16:
            large_size = int.from_bytes(source.exactly(body + 8, 8), "little")
        elif name == b"data":
            # A size never set becomes the rest of the file, which ends the walk.
            length = _data_length(length, large_size, source.size - body)
            audio.append(length)
        position = body + length + (length & 1)
    if format_chunk is None or not audio:
        return None
    return _WavChunks(format_chunk, min(audio), samples)


def _data_length(declared: int, large_size: int | None, left: int) -> int:
    """Work out how much audio a WAV `data` chunk holds.

    Args:
        declared (int): The size in the chunk header.
        large_size (int | None): The 64-bit size of an RF64 file.
        left (int): Bytes of the file after the header.

    Returns:
        int: Bytes of audio that are in the file.
    """
    if declared == 0xFFFFFFFF and large_size is not None:
        declared = large_size
    present = max(0, left)
    # A recorder that could not go back leaves the size unset: it runs to the end.
    return present if declared in _UNSET_SIZES else min(declared, present)


# --- FLAC ---------------------------------------------------------------------

_STREAMINFO_SIZE = 34


def _streaminfo(info: bytes) -> tuple[int, int]:
    """Decode the FLAC STREAMINFO block.

    Args:
        info (bytes): The block, at least 18 bytes of it.

    Returns:
        tuple[int, int]: Sample rate and number of samples; 0 where unknown.
    """
    rate = int.from_bytes(info[10:13], "big") >> 4
    total = int.from_bytes(info[13:18], "big") & 0xF_FFFF_FFFF
    return rate, total


def _flac(source: _Source, start: int) -> float | None:
    """Measure a FLAC file.

    Args:
        source (_Source): The file.
        start (int): Where the `fLaC` marker is.

    Returns:
        float | None: Seconds, or None.
    """
    block = source.exactly(start + 4, 4 + _STREAMINFO_SIZE)
    if block[0] & 0x7F != 0:  # STREAMINFO has to come first
        return None
    rate, total = _streaminfo(block[4:])
    return total / rate if rate and total else None


# --- Ogg ----------------------------------------------------------------------

_OGG_HEADER = 27
# FFprobe looks for the last page no further from the end than this.
_OGG_TAIL = 65307
_MAX_OGG_PAGES = 1024
_OGG_LAST_PAGES_TRIED = 8
_BEGINS_A_STREAM = 0x02
# Ogg checksums are CRC-32 with the bits the other way round from zlib's.
_REVERSED_BITS = bytes(int(f"{byte:08b}"[::-1], 2) for byte in range(256))


class _OggPage(NamedTuple):
    """Header of one Ogg page.

    Attributes:
        flags (int): Header type flags.
        granule (int): Position after the last packet ending here, or -1.
        serial (int): Which logical stream the page belongs to.
        header_length (int): Bytes before the data.
        length (int): Bytes of the whole page.
        checksum (int): CRC of the page.
    """

    flags: int
    granule: int
    serial: int
    header_length: int
    length: int
    checksum: int


def _ogg_page(source: _Source, offset: int) -> _OggPage | None:
    """Read the header of the page at an offset.

    Args:
        source (_Source): The file.
        offset (int): Where the page should be.

    Returns:
        _OggPage | None: The header, or None if there is no whole page there.
    """
    head = source.at(offset, _OGG_HEADER)
    if len(head) < _OGG_HEADER or head[:4] != b"OggS" or head[4] != 0:
        return None
    segments = source.at(offset + _OGG_HEADER, head[26])
    header_length = _OGG_HEADER + head[26]
    length = header_length + sum(segments)
    if len(segments) < head[26] or offset + length > source.size:
        return None
    return _OggPage(
        flags=head[5],
        granule=int.from_bytes(head[6:14], "little", signed=True),
        serial=int.from_bytes(head[14:18], "little"),
        header_length=header_length,
        length=length,
        checksum=int.from_bytes(head[22:26], "little"),
    )


def _ogg_intact(source: _Source, offset: int, page: _OggPage) -> bool:
    """Check the checksum of a page. FFprobe passes over a damaged one.

    Args:
        source (_Source): The file.
        offset (int): Where the page is.
        page (_OggPage): Its header.

    Returns:
        bool: True if the content matches the checksum.
    """
    data = bytearray(source.exactly(offset, page.length))
    data[22:26] = bytes(4)
    raw = zlib.crc32(data.translate(_REVERSED_BITS), 0xFFFFFFFF) ^ 0xFFFFFFFF
    return int(f"{raw:032b}"[::-1], 2) == page.checksum


def _ogg_rate(packet: bytes) -> int:
    """Read from a stream's first packet how many granules make a second.

    Args:
        packet (bytes): Start of the identification packet.

    Returns:
        int: Granules per second, or 0 for a codec that is not handled.
    """
    if packet.startswith(b"\x01vorbis"):
        return int.from_bytes(packet[12:16], "little")
    if packet.startswith(b"OpusHead"):
        return 48_000  # whatever the input was
    if packet.startswith(b"Speex   "):
        return int.from_bytes(packet[36:40], "little")
    if packet.startswith(b"\x7fFLAC"):
        return _streaminfo(packet[17 : 17 + _STREAMINFO_SIZE])[0]
    return 0


def _ogg_start(source: _Source, start: int) -> tuple[int, int, int] | None:
    """Read the stream's rate and where its first audio page ends.

    Args:
        source (_Source): The file.
        start (int): Where the first page is.

    Returns:
        tuple[int, int, int] | None: Serial number, granules per second and
            granule of the first audio page; None for more than one stream.
    """
    position = start
    serial: int | None = None
    rate = 0
    for _ in range(_MAX_OGG_PAGES):
        page = _ogg_page(source, position)
        if page is None:
            break
        if page.flags & _BEGINS_A_STREAM:
            if serial is not None:
                return None  # several streams: which one counts is FFprobe's choice
            serial = page.serial
            body = position + page.header_length
            rate = _ogg_rate(source.at(body, min(page.length, 80)))
        elif serial is None or page.serial != serial:
            break
        elif page.granule > 0:  # header pages have 0
            return (serial, rate, page.granule) if rate else None
        position += page.length
    return None


def _ogg(source: _Source, start: int) -> float | None:
    """Measure an Ogg file from the positions on its first and last pages.

    A stream cut out of a longer one does not start at zero, so the position of
    the first audio page is taken off. That leaves out up to one page of audio.

    Args:
        source (_Source): The file.
        start (int): Where the first page is.

    Returns:
        float | None: Seconds, or None.
    """
    first = _ogg_start(source, start)
    if first is None:
        return None
    serial, rate, first_granule = first
    tail_start = max(start, source.size - _OGG_TAIL)
    tail = source.at(tail_start, _OGG_TAIL)
    found = len(tail)
    for _ in range(_OGG_LAST_PAGES_TRIED):
        found = tail.rfind(b"OggS", 0, found)
        if found < 0:
            break
        page = _ogg_page(source, tail_start + found)
        if page is None or not _ogg_intact(source, tail_start + found, page):
            continue
        if page.serial != serial:
            break  # chained streams
        if page.granule > 0:
            return (page.granule - first_granule) / rate
    return None


# --- Matroska and WebM --------------------------------------------------------

_EBML_SIGNATURE = b"\x1a\x45\xdf\xa3"
_EBML_ID = 0x1A45DFA3
_SEGMENT_ID = 0x18538067
_INFO_ID = 0x1549A966
_CLUSTER_ID = 0x1F43B675
_TIMESTAMP_SCALE_ID = 0x2AD7B1
_DURATION_ID = 0x4489
_MAX_ELEMENTS = 1000
_UNKNOWN_SIZE = -1


class _Element(NamedTuple):
    """One EBML element.

    Attributes:
        ident (int): Element ID, marker bit included.
        body (int): Offset of the content.
        size (int): Bytes of content, or -1 if not stated.
    """

    ident: int
    body: int
    size: int


def _vint(source: _Source, offset: int, longest: int) -> tuple[int, int] | None:
    """Read an EBML variable-length integer with its marker bit.

    Args:
        source (_Source): The file.
        offset (int): Where it starts.
        longest (int): Most bytes it may take.

    Returns:
        tuple[int, int] | None: Value and length, or None if there is none.
    """
    first = source.at(offset, 1)
    if not first or not first[0]:
        return None
    length = 9 - first[0].bit_length()
    if length > longest:
        return None
    return int.from_bytes(source.exactly(offset, length), "big"), length


def _element(source: _Source, offset: int) -> _Element | None:
    """Read the header of the element at an offset.

    Args:
        source (_Source): The file.
        offset (int): Where the element starts.

    Returns:
        _Element | None: The element, or None if there is none.
    """
    ident = _vint(source, offset, 4)
    if ident is None:
        return None
    size = _vint(source, offset + ident[1], 8)
    if size is None:
        return None
    marker = 1 << (7 * size[1])
    value = size[0] - marker
    if value == marker - 1:  # all ones: not stated
        value = _UNKNOWN_SIZE
    return _Element(ident[0], offset + ident[1] + size[1], value)


def _matroska(source: _Source, start: int) -> float | None:
    """Measure a WebM or Matroska file from the duration in its segment info.

    A browser that records straight to a file writes none; then the length is
    unknown, to FFprobe too.

    Args:
        source (_Source): The file.
        start (int): Where the EBML header is.

    Returns:
        float | None: Seconds, or None.
    """
    header = _element(source, start)
    if header is None or header.ident != _EBML_ID or header.size < 0:
        return None
    segment = _element(source, header.body + header.size)
    if segment is None or segment.ident != _SEGMENT_ID:
        return None
    position = segment.body
    for _ in range(_MAX_ELEMENTS):
        element = _element(source, position)
        if element is None or element.ident == _CLUSTER_ID or element.size < 0:
            break
        if element.ident == _INFO_ID:
            return _matroska_info(source, element)
        position = element.body + element.size
    return None


def _matroska_info(source: _Source, info: _Element) -> float | None:
    """Read the duration from the segment info.

    Args:
        source (_Source): The file.
        info (_Element): The Info element.

    Returns:
        float | None: Seconds, or None.
    """
    scale = 1_000_000  # nanoseconds per tick
    ticks: float | None = None
    position = info.body
    for _ in range(_MAX_ELEMENTS):
        if position >= info.body + info.size:
            break
        child = _element(source, position)
        if child is None or child.size < 0:
            break
        if child.ident == _TIMESTAMP_SCALE_ID and 1 <= child.size <= 8:
            scale = int.from_bytes(source.exactly(child.body, child.size), "big")
        elif child.ident == _DURATION_ID and child.size in {4, 8}:
            kind = ">f" if child.size == 4 else ">d"
            data = source.exactly(child.body, child.size)
            ticks = cast("float", struct.unpack(kind, data)[0])
        position = child.body + child.size
    return None if ticks is None else ticks * scale / 1e9


# --- MP4, M4A and QuickTime ---------------------------------------------------

_MP4_FIRST_BOXES = frozenset(
    {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot"}
)
_MAX_BOXES = 2000
_MAX_TRACKS = 16
_MAX_EDITS = 1024
# Entries of a time-to-sample table read at a time.
_STTS_BATCH = 8192
_PLAYED_TRACKS = frozenset({b"soun", b"vide"})


class _Box(NamedTuple):
    """One ISO media box.

    Attributes:
        kind (bytes): Four-character type.
        body (int): Offset of the content.
        end (int): Offset just past it, never beyond the enclosing box.
    """

    kind: bytes
    body: int
    end: int


def _boxes(source: _Source, start: int, end: int) -> Iterator[_Box]:
    """Walk the boxes that lie between two offsets.

    Args:
        source (_Source): The file.
        start (int): Where the first box is.
        end (int): Where they end.

    Yields:
        _Box: Each box. The walk stops at one that cannot be right.
    """
    position = start
    for _ in range(_MAX_BOXES):
        if position + 8 > end:
            return
        header = source.at(position, 16)
        if len(header) < 8:
            return
        size, head = int.from_bytes(header[:4], "big"), 8
        if size == 1:
            if len(header) < 16:
                return
            size, head = int.from_bytes(header[8:16], "big"), 16
        elif size == 0:
            size = end - position
        if size < head:
            return
        yield _Box(header[4:8], position + head, min(position + size, end))
        position += size


def _timing(source: _Source, box: _Box) -> tuple[int, int]:
    """Read the time scale and duration of an `mvhd` or `mdhd` box.

    Args:
        source (_Source): The file.
        box (_Box): The box.

    Returns:
        tuple[int, int]: Ticks per second and ticks.
    """
    if source.exactly(box.body, 1) == b"\x01":
        return struct.unpack(">IQ", source.exactly(box.body + 20, 12))
    return struct.unpack(">II", source.exactly(box.body + 12, 8))


def _edited_ticks(source: _Source, box: _Box) -> int:
    """Add up how much of a track its edit list plays.

    A gap in front of the media is left out: it delays the track, and FFprobe
    does not count that as length of the track.

    Args:
        source (_Source): The file.
        box (_Box): The `elst` box.

    Returns:
        int: Ticks of the movie's time scale, or 0 if the list does not say.
    """
    head = source.exactly(box.body, 8)
    layout = ">Qq4x" if head[0] == 1 else ">Ii4x"
    entry = struct.calcsize(layout)
    count = min(int.from_bytes(head[4:], "big"), _MAX_EDITS)
    table = source.at(box.body + 8, min(count * entry, box.end - box.body - 8))
    whole = len(table) - len(table) % entry
    edits = cast("Iterator[tuple[int, int]]", struct.iter_unpack(layout, table[:whole]))
    return sum(length for length, media_time in edits if media_time != -1)


def _sample_ticks(source: _Source, box: _Box) -> int:
    """Add up the durations of the samples in an `stts` box.

    Args:
        source (_Source): The file.
        box (_Box): The box.

    Returns:
        int: Ticks of the track's time scale. 0 in a fragmented file, whose
            samples are listed with its fragments.
    """
    declared = int.from_bytes(source.exactly(box.body + 4, 4), "big")
    # A table that is cut off here gives a shorter length, which is safe.
    left = min(declared, source.table_entries, max(0, box.end - box.body - 8) // 8)
    position = box.body + 8
    total = 0
    while left:
        batch = source.at(position, min(left, _STTS_BATCH) * 8)
        entries = len(batch) // 8
        if not entries:
            break
        values = cast("tuple[int, ...]", struct.unpack_from(f">{entries * 2}I", batch))
        counts, deltas = values[0::2], values[1::2]
        if max(deltas) >= 1 << 31:
            # Negative, to FFprobe, which does not believe it either.
            deltas = tuple(delta if delta < 1 << 31 else 0 for delta in deltas)
        total += sum(map(operator.mul, counts, deltas))
        position += entries * 8
        left -= entries
        source.table_entries -= entries
    return total


class _Track(NamedTuple):
    """What the headers of one track say about its length.

    Attributes:
        handler (bytes): `soun`, `vide` or another kind.
        scale (int): Ticks per second.
        declared (int): Duration in the media header.
        sampled (int): Durations of the samples, added up.
        edited (int): Ticks of the movie that the edit list plays, or 0.
    """

    handler: bytes = b""
    scale: int = 0
    declared: int = 0
    sampled: int = 0
    edited: int = 0


def _track(source: _Source, trak: _Box) -> _Track:
    """Read the headers of one track.

    Args:
        source (_Source): The file.
        trak (_Box): The `trak` box.

    Returns:
        _Track: What was found.
    """
    track = _Track()
    for box in _boxes(source, trak.body, trak.end):
        if box.kind == b"edts":
            for child in _boxes(source, box.body, box.end):
                if child.kind == b"elst":
                    track = track._replace(edited=_edited_ticks(source, child))
        elif box.kind == b"mdia":
            track = _media(source, box, track)
    return track


def _media(source: _Source, mdia: _Box, track: _Track) -> _Track:
    """Read the media headers of a track.

    Args:
        source (_Source): The file.
        mdia (_Box): The `mdia` box.
        track (_Track): What is known of the track so far.

    Returns:
        _Track: The track with its time scale, kind and sample time added.
    """
    for child in _boxes(source, mdia.body, mdia.end):
        if child.kind == b"mdhd":
            scale, declared = _timing(source, child)
            track = track._replace(scale=scale, declared=declared)
        elif child.kind == b"hdlr":
            track = track._replace(handler=source.at(child.body + 8, 4))
        elif child.kind == b"minf":
            track = track._replace(sampled=_minf_ticks(source, child))
    return track


def _minf_ticks(source: _Source, minf: _Box) -> int:
    """Find the sample table of a track and add up its durations.

    Args:
        source (_Source): The file.
        minf (_Box): The `minf` box.

    Returns:
        int: Ticks, or 0 without a table.
    """
    for box in _boxes(source, minf.body, minf.end):
        if box.kind == b"stbl":
            for child in _boxes(source, box.body, box.end):
                if child.kind == b"stts":
                    return _sample_ticks(source, child)
    return 0


def _mp4(source: _Source, start: int) -> float | None:
    """Measure an MP4, M4A or QuickTime file: its longest sound or video track.

    FFprobe takes a track's length from its samples, not above what the media
    header declares and not beyond what the edit list plays. The duration in the
    movie header is not used by it, nor here.

    A fragmented file lists its samples piece by piece, and only those in front
    are added up here: none, which leaves the length unknown, or the first
    fragment, which makes the reading a floor. It is a floor too where the media
    header and the samples of a track disagree.

    Args:
        source (_Source): The file.
        start (int): Where the first box is.

    Returns:
        float | None: Seconds, or None.
    """
    moov = next(
        (box for box in _boxes(source, start, source.size) if box.kind == b"moov"),
        None,
    )
    if moov is None:
        return None
    movie_scale = 0
    traks: list[_Box] = []
    # #CRITICAL: Data Integrity: `frag_keyframe` without `empty_moov` leaves the
    # first fragment's samples in `moov`: seconds of a recording of hours.
    # #VERIFY: `mvex`, which a fragmented file has to carry, marks the reading
    # as a floor; test_media_duration.py.
    for box in _boxes(source, moov.body, moov.end):
        if box.kind == b"mvhd":
            movie_scale = _timing(source, box)[0]
        elif box.kind == b"trak" and len(traks) < _MAX_TRACKS:
            traks.append(box)
        elif box.kind == b"mvex":
            source.floor_only = True
    longest: float | None = None
    for trak in traks:
        track = _track(source, trak)
        if track.handler not in _PLAYED_TRACKS or not track.scale:
            continue
        # A table cut off, or a header that says less than the samples do
        apart = abs(track.declared - track.sampled)
        if apart > max(track.declared, track.sampled) // 16:
            source.floor_only = True
        seconds = min(track.declared, track.sampled) / track.scale
        if track.edited and movie_scale:
            seconds = min(seconds, track.edited / movie_scale)
        longest = max(seconds, longest or 0.0)
    return longest


# --- MPEG audio (MP3) ---------------------------------------------------------

# kbit/s by (MPEG-1, layer); index 0 ("free format") is not handled.
_BITRATES: dict[tuple[bool, int], tuple[int, ...]] = {
    (True, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (True, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (True, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (False, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (False, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (False, 3): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
# Sample rates by the version bits: MPEG-2.5, (reserved), MPEG-2, MPEG-1.
_SAMPLE_RATES: dict[int, tuple[int, int, int]] = {
    0: (11025, 12000, 8000),
    2: (22050, 24000, 16000),
    3: (44100, 48000, 32000),
}
_LOWEST_BITRATE = 8000
# Where the first frame is looked for, and how much is read to look at bit rates:
# at the start, several times what FFprobe reads, and pieces further on.
_SYNC_WINDOW = 64 * 1024
_HEAD_WINDOW = 256 * 1024
_HEAD_FRAMES = 200
_SAMPLE_WINDOW = 8 * 1024
_SAMPLE_FRAMES = 16
_SAMPLE_PLACES = (0.25, 0.5, 0.75, 0.95)
# Frames in a row that make a sync word more than chance.
_FRAMES_TO_BELIEVE = 4


class _Frame(NamedTuple):
    """Header of one MPEG audio frame.

    Attributes:
        stream (tuple[int, int, int]): Version, layer and rate, which stay the
            same within a file.
        layer (int): 1, 2 or 3.
        rate (int): Samples per second.
        samples (int): Samples in the frame.
        bitrate (int): Bits per second.
        length (int): Bytes, header included.
        mono (bool): Whether there is one channel.
    """

    stream: tuple[int, int, int]
    layer: int
    rate: int
    samples: int
    bitrate: int
    length: int
    mono: bool


def _frame(data: bytes, offset: int) -> _Frame | None:
    """Decode the frame header at an offset.

    Args:
        data (bytes): Part of the file.
        offset (int): Where the header should be.

    Returns:
        _Frame | None: The frame, or None if no header is there.
    """
    header = data[offset : offset + 4]
    if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
        return None
    version = header[1] >> 3 & 3
    layer = 4 - (header[1] >> 1 & 3)
    bitrate_index = header[2] >> 4
    rate_index = header[2] >> 2 & 3
    if version == 1 or layer == 4 or bitrate_index in {0, 15} or rate_index == 3:
        return None
    mpeg1 = version == 3
    rate = _SAMPLE_RATES[version][rate_index]
    bitrate = _BITRATES[mpeg1, layer][bitrate_index - 1] * 1000
    padding = header[2] >> 1 & 1
    if layer == 1:
        samples, length = 384, (12 * bitrate // rate + padding) * 4
    else:
        samples = 1152 if layer == 2 or mpeg1 else 576
        length = samples // 8 * bitrate // rate + padding
    mono = header[3] >> 6 == 3
    return _Frame(
        (version, layer, rate_index), layer, rate, samples, bitrate, length, mono
    )


def _frames(data: bytes, offset: int, limit: int) -> Iterator[_Frame]:
    """Follow frames of one stream from an offset.

    Args:
        data (bytes): Part of the file.
        offset (int): Where the first header is.
        limit (int): Most frames to follow.

    Yields:
        _Frame: Each frame.
    """
    stream: tuple[int, int, int] | None = None
    for _ in range(limit):
        frame = _frame(data, offset)
        if frame is None or (stream is not None and frame.stream != stream):
            return
        yield frame
        stream = frame.stream
        offset += frame.length


def _find_sync(data: bytes) -> int | None:
    """Find the first place where several frames follow one another.

    Args:
        data (bytes): Part of the file.

    Returns:
        int | None: Its offset, or None.
    """
    offset = data.find(b"\xff")
    while offset >= 0:
        run = sum(1 for _ in _frames(data, offset, _FRAMES_TO_BELIEVE))
        if run == _FRAMES_TO_BELIEVE:
            return offset
        offset = data.find(b"\xff", offset + 1)
    return None


def _audio_end(source: _Source) -> int:
    """Find where the audio ends, in front of an ID3v1 or APE tag.

    Args:
        source (_Source): The file.

    Returns:
        int: Offset just past the audio.
    """
    end = source.size
    if source.at(end - 128, 3) == b"TAG":
        end -= 128
    footer = source.at(end - 32, 32)
    if len(footer) == 32 and footer[:8] == b"APETAGEX":
        size, _items, flags = struct.unpack_from("<III", footer, 12)
        end -= size + (32 if flags & 0x8000_0000 else 0)
    return end


def _info_tag(data: bytes, first: _Frame) -> tuple[int, int]:
    """Read the frame and byte counts that an encoder put in the first frame.

    Args:
        data (bytes): The file from the first frame.
        first (_Frame): That frame.

    Returns:
        tuple[int, int]: Frames and bytes of the stream (Xing, Info or VBRI
            tag); 0 where not given.
    """
    if first.layer != 3:
        return 0, 0
    # Size of the side information, which the tag follows: (stereo, mono).
    sides = (32, 17) if first.stream[0] == 3 else (17, 9)
    side = sides[first.mono]
    tag = data[4 + side : 4 + side + 16].ljust(16, b"\0")
    if tag[:4] in {b"Xing", b"Info"}:
        flags = int.from_bytes(tag[4:8], "big")
        fields = [tag[8:12], tag[12:16]]
        count = int.from_bytes(fields.pop(0), "big") if flags & 1 else 0
        length = int.from_bytes(fields.pop(0), "big") if flags & 2 else 0
        return count, length
    if data[36:40] == b"VBRI":
        return int.from_bytes(data[50:54], "big"), int.from_bytes(data[46:50], "big")
    return 0, 0


def _bitrates(source: _Source, start: int, end: int, head: bytes) -> set[int]:
    """Return the bit rates of frames at the start and further on.

    Args:
        source (_Source): The file.
        start (int): Where the first frame is.
        end (int): Where the audio ends.
        head (bytes): The file from the first frame.

    Returns:
        set[int]: Bits per second, at least one.
    """
    first = list(_frames(head, 0, _HEAD_FRAMES))
    found = {frame.bitrate for frame in first}
    for place in _SAMPLE_PLACES:
        piece = source.at(start + int((end - start) * place), _SAMPLE_WINDOW)
        offset = _find_sync(piece)
        if offset is None:
            continue
        for frame in _frames(piece, offset, _SAMPLE_FRAMES):
            if frame.stream == first[0].stream:
                found.add(frame.bitrate)
    return found


def _mpeg_audio(source: _Source, start: int) -> float | None:
    """Measure MPEG audio, as MP3 files are.

    With a Xing, Info or VBRI tag the number of frames is known. Without one,
    FFprobe divides the size by the bit rate of the first frames, which can be
    far from the true length, and so is it done here: with the highest bit rate
    seen, so that the result is not above FFprobe's.

    Args:
        source (_Source): The file.
        start (int): Where to look for the first frame.

    Returns:
        float | None: Seconds, or None.
    """
    window = source.at(start, _SYNC_WINDOW)
    # #CRITICAL: Data Integrity: whatever is not recognised comes here, and another
    # container (AVI, MPEG-PS) holds MPEG audio frames among far more bytes of
    # picture: size over bit rate would then say many times the true length.
    # #VERIFY: without an ID3 tag, the first byte that is not zero padding has to
    # begin a frame, as it does in what libmagic calls audio/mpeg.
    if not start and not _frame(window, len(window) - len(window.lstrip(b"\0"))):
        return None
    offset = _find_sync(window)
    if offset is None:
        return None
    start += offset
    end = _audio_end(source)
    head = source.at(start, _HEAD_WINDOW)
    first = _frame(head, 0)
    if first is None or end <= start:
        return None
    count, length = _info_tag(head, first)
    audio = end - start
    bitrates = _bitrates(source, start, end, head)
    from_bitrate = audio * 8 / max(bitrates)
    # #EDGE: Data Integrity: where the rate varies and no frame count is given,
    # size over the highest rate is short of the length, by half or more.
    # #VERIFY: marked as a floor, so that no time is estimated from it.
    if not count:
        source.floor_only = len(bitrates) > 1
        return from_bitrate
    # A header can claim any number of frames: not more than the lowest bit rate
    # would allow.
    counted = count * first.samples / first.rate
    seconds = min(counted, audio * 8 / _LOWEST_BITRATE)
    # A count that the file cannot hold, or a file of another size than the header
    # states, leaves the length open.
    source.floor_only = seconds < counted or bool(
        length and abs(audio - length) > length // 16
    )
    if length and audio > length + length // 16:
        # Longer than its header says, as joined files are. FFprobe then goes by
        # the bit rate.
        seconds = min(seconds, from_bitrate)
    return seconds
