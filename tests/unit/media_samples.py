"""Builders for recordings of a stated length, for the duration tests.

Each follows the layout that FFmpeg writes, as far as the headers that give the
length go. The audio itself is filler: nothing here is decoded.
"""

from __future__ import annotations

import struct

# --- WAV ----------------------------------------------------------------------


def wav_chunk(name: bytes, body: bytes, *, declared: int | None = None) -> bytes:
    """Return a RIFF chunk, padded to an even length."""
    length = len(body) if declared is None else declared
    return name + struct.pack("<I", length) + body + b"\0" * (len(body) % 2)


def wav(
    seconds: float,
    *,
    rate: int = 100,
    channels: int = 1,
    bits: int = 8,
    tag: int = 1,
    byte_rate: int | None = None,
    fact: int | None = None,
    declared: int | None = None,
    after: bytes = b"",
) -> bytes:
    """Return a WAV file.

    The default rate is very low, so that hours of audio are a few hundred KB.

    Args:
        seconds: Length of the audio that is present.
        rate: Samples per second.
        channels: Number of channels.
        bits: Bits per sample.
        tag: Format tag: 1 is PCM, 2 is ADPCM.
        byte_rate: Bytes per second; by default what PCM needs.
        fact: Sample count of a `fact` chunk, if there is to be one.
        declared: Data size the header claims; by default the true one.
        after: Chunks behind the data.
    """
    frame = channels * max(1, bits // 8)
    byte_rate = rate * frame if byte_rate is None else byte_rate
    data = bytes(int(seconds * byte_rate))
    chunks = wav_chunk(
        b"fmt ", struct.pack("<HHIIHH", tag, channels, rate, byte_rate, frame, bits)
    )
    if fact is not None:
        chunks += wav_chunk(b"fact", struct.pack("<I", fact))
    chunks += wav_chunk(b"data", data, declared=declared) + after
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


def wav_extensible(seconds: float, *, valid_bits: int, bits: int) -> bytes:
    """Return a WAVE_FORMAT_EXTENSIBLE file of PCM samples."""
    rate, frame = 100, bits // 8
    guid = struct.pack("<H", 1) + b"\0\0\0\0\x10\0\x80\0\0\xaa\0\x38\x9b\x71"
    fmt = struct.pack("<HHIIHH", 0xFFFE, 1, rate, rate * frame, frame, bits)
    fmt += struct.pack("<HHI", 22, valid_bits, 4) + guid
    chunks = wav_chunk(b"fmt ", fmt)
    chunks += wav_chunk(b"data", bytes(int(seconds * rate * frame)))
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


def rf64(seconds: float) -> bytes:
    """Return an RF64 file, whose sizes are in the `ds64` chunk."""
    rate = 100
    data = bytes(int(seconds * rate))
    ds64 = struct.pack("<QQQI", 0, len(data), len(data), 0)
    chunks = wav_chunk(b"ds64", ds64)
    chunks += wav_chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, rate, rate, 1, 8))
    chunks += wav_chunk(b"data", data, declared=0xFFFFFFFF)
    return b"RF64\xff\xff\xff\xffWAVE" + chunks


# --- FLAC ---------------------------------------------------------------------


def streaminfo(total_samples: int, rate: int = 8000) -> bytes:
    """Return a STREAMINFO block for one channel of 16 bits."""
    packed = rate << 44 | 0 << 41 | 15 << 36 | total_samples
    return struct.pack(">HH", 4096, 4096) + bytes(6) + packed.to_bytes(8) + bytes(16)


def flac(seconds: float, rate: int = 8000) -> bytes:
    """Return a FLAC file of the given length (0 writes no sample count)."""
    info = streaminfo(int(seconds * rate), rate)
    return b"fLaC\x80\0\0\x22" + info + b"\xff\xf8" + bytes(200)


# --- Ogg ----------------------------------------------------------------------

_CRC_TABLE: list[int] = []
for _byte in range(256):
    _crc = _byte << 24
    for _ in range(8):
        _crc = (_crc << 1) ^ (0x04C11DB7 if _crc & 0x80000000 else 0)
    _CRC_TABLE.append(_crc & 0xFFFFFFFF)


def ogg_page(
    packet: bytes, *, granule: int, serial: int = 1, sequence: int = 0, flags: int = 0
) -> bytes:
    """Return an Ogg page that holds one packet, with its checksum."""
    lacing = [255] * (len(packet) // 255) + [len(packet) % 255]
    page = bytearray(
        b"OggS\0"
        + struct.pack("<BqIII", flags, granule, serial, sequence, 0)
        + bytes([len(lacing), *lacing])
        + packet
    )
    crc = 0
    for byte in page:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[(crc >> 24) ^ byte]
    page[22:26] = struct.pack("<I", crc)
    return bytes(page)


_OGG_CODECS = {
    "opus": (b"OpusHead\x01\x01\x38\x01\x80\xbb\0\0\0\0\0", 48_000),
    "vorbis": (b"\x01vorbis\0\0\0\0\x01" + struct.pack("<I", 8000) + bytes(14), 8000),
    "speex": (b"Speex   " + bytes(28) + struct.pack("<I", 16_000) + bytes(40), 16_000),
    "flac": (b"\x7fFLAC\x01\0\0\x01fLaC\0\0\0\x22" + streaminfo(0), 8000),
}


def ogg(
    seconds: float,
    codec: str = "opus",
    *,
    begins_at: float = 0.0,
    serial: int = 1,
) -> bytes:
    """Return an Ogg file whose pages say it lasts `seconds`.

    Args:
        seconds: Time from the end of the first audio page to the last.
        codec: `opus`, `vorbis`, `speex` or `flac`.
        begins_at: Time of the first audio page, for a stream cut from another.
        serial: Serial number of the logical stream.
    """
    head, rate = _OGG_CODECS[codec]
    first = int(begins_at * rate) + rate  # one second of audio on the first page
    return (
        ogg_page(head, granule=0, serial=serial, flags=0x02)
        + ogg_page(b"comments", granule=0, serial=serial, sequence=1)
        + ogg_page(bytes(100), granule=first, serial=serial, sequence=2)
        + ogg_page(
            bytes(100),
            granule=first + int(seconds * rate),
            serial=serial,
            sequence=3,
            flags=0x04,
        )
    )


# --- MP4, M4A and QuickTime ---------------------------------------------------


def box(kind: bytes, *children: bytes) -> bytes:
    """Return an ISO media box."""
    body = b"".join(children)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _timed_header(kind: bytes, scale: int, duration: int, version: int) -> bytes:
    if version == 1:
        fields = struct.pack(">BxxxQQIQ", 1, 0, 0, scale, duration)
    else:
        fields = struct.pack(">BxxxIIII", 0, 0, 0, scale, duration)
    return box(kind, fields, bytes(16))


def track(
    seconds: float,
    *,
    handler: bytes = b"soun",
    scale: int = 1000,
    declared: float | None = None,
    sampled: float | None = None,
    edits: tuple[tuple[float, int], ...] = (),
    movie_scale: int = 1000,
    version: int = 0,
) -> bytes:
    """Return a `trak` box.

    Args:
        seconds: Length of the track.
        handler: `soun`, `vide` or another kind.
        scale: Ticks per second of the media.
        declared: Length in the media header, if it differs.
        sampled: Length of the samples in the table, if it differs. 0 leaves the
            table empty, as in a fragmented file.
        edits: Edit list entries, each as seconds and media time (-1: a gap).
        movie_scale: Ticks per second of the movie, used by the edit list.
        version: Version of the media header: 1 has 64-bit fields.
    """
    declared = seconds if declared is None else declared
    sampled = seconds if sampled is None else sampled
    entries = b""
    if sampled:
        entries = struct.pack(">II", int(sampled * scale) // 100, 100)
    stts = box(b"stts", struct.pack(">II", 0, len(entries) // 8), entries)
    hdlr = box(b"hdlr", bytes(8), handler, bytes(13))
    media = box(
        b"mdia",
        _timed_header(b"mdhd", scale, int(declared * scale), version),
        hdlr,
        box(b"minf", box(b"stbl", stts)),
    )
    elst = b""
    if edits:
        rows = b"".join(
            struct.pack(">IiI", int(length * movie_scale), media_time, 0x10000)
            for length, media_time in edits
        )
        elst = box(b"edts", box(b"elst", struct.pack(">II", 0, len(edits)), rows))
    return box(b"trak", box(b"tkhd", bytes(84)), elst, media)


def movie(
    *tracks: bytes,
    brand: bytes = b"isom",
    movie_seconds: float = 0.0,
    moov_last: bool = False,
) -> bytes:
    """Return an MP4 file of the given tracks.

    Args:
        *tracks: `trak` boxes.
        brand: Major brand: `M4A ` and `qt  ` change what the file is taken for.
        movie_seconds: Duration in the movie header, which is not believed.
        moov_last: Whether the media comes before the headers.
    """
    ftyp = box(b"ftyp", brand, bytes(4), brand, b"isom")
    mvhd = _timed_header(b"mvhd", 1000, int(movie_seconds * 1000), 0)
    moov = box(b"moov", mvhd, *tracks)
    mdat = box(b"mdat", bytes(500))
    return ftyp + (mdat + moov if moov_last else moov + mdat)


def mp4(seconds: float, brand: bytes = b"isom") -> bytes:
    """Return an MP4, M4A or QuickTime file with one sound track."""
    return movie(track(seconds), brand=brand)


# --- WebM ---------------------------------------------------------------------


def element(ident: int, body: bytes, *, size: int | None = None) -> bytes:
    """Return an EBML element with an eight-byte size."""
    length = len(body) if size is None else size
    return (
        ident.to_bytes((ident.bit_length() + 7) // 8)
        + (1 << 56 | length).to_bytes(8)
        + body
    )


def webm(
    seconds: float | None, *, scale: int = 1_000_000, ticks: float | None = None
) -> bytes:
    """Return a WebM file.

    Args:
        seconds: Duration in the segment info; None writes none, as a browser
            that records straight to a file does.
        scale: Nanoseconds per tick.
        ticks: Duration field as it is, instead of `seconds`.
    """
    # libmagic reads the document type only behind a size of one byte.
    header = element(0x1A45DFA3, b"\x42\x82\x84webm")
    info = element(0x2AD7B1, scale.to_bytes(4))
    if ticks is None and seconds is not None:
        ticks = seconds * 1e9 / scale
    if ticks is not None:
        info += element(0x4489, struct.pack(">d", ticks))
    seek = element(0x114D9B74, bytes(30))
    cluster = element(0x1F43B675, bytes(50))
    body = seek + element(0x1549A966, info) + cluster
    # As written to a pipe: the size of the segment is not stated.
    return header + b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff" + body


# --- MPEG audio ---------------------------------------------------------------

# MPEG-2.5 Layer III, 8000 Hz, mono: 576 samples, 72 ms a frame.
MP3_FRAME_SECONDS = 576 / 8000
_MP3_BITRATES = {8: 1, 16: 2, 32: 4, 64: 8, 160: 14}


def mp3_frame(kbps: int = 8) -> bytes:
    """Return one MPEG-2.5 Layer III frame of the given bit rate."""
    header = bytes([0xFF, 0xE3, _MP3_BITRATES[kbps] << 4 | 0b1000, 0xC4])
    return header + bytes(72 * kbps // 8 - len(header))


def xing_frame(frames: int, size: int | None = None, *, kind: bytes = b"Xing") -> bytes:
    """Return the first frame of a stream that says how many frames follow."""
    frame = bytearray(mp3_frame(8))
    flags = 1 if size is None else 3
    tag = kind + struct.pack(">II", flags, frames) + struct.pack(">I", size or 0)
    frame[13 : 13 + len(tag)] = tag  # behind the header and 9 bytes of side info
    return bytes(frame)


def mp3(seconds: float, kbps: int = 8) -> bytes:
    """Return constant bit rate MPEG audio without any tag."""
    return mp3_frame(kbps) * round(seconds / MP3_FRAME_SECONDS)


def id3(size: int = 100) -> bytes:
    """Return an ID3v2 tag with `size` bytes of content."""
    syncsafe = bytes((size >> shift) & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x04\0\0" + syncsafe + bytes(size)
