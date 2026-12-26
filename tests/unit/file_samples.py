"""Builders for small but structurally real files, used to test MIME detection.

Every builder produces the bytes a real encoder or office suite writes at the
places libmagic looks, so tests exercise the installed libmagic instead of a
mock. The expected libmagic answers were cross-checked against files produced by
ffmpeg and LibreOffice.
"""

from __future__ import annotations

import io
import struct
import wave
import zipfile
import zlib

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

# OPC does not fix the member order. libmagic only looks at the first few
# members, so when the document properties come before the part that identifies
# the application it reports plain application/zip.
_PROPERTIES_FIRST = [
    "[Content_Types].xml",
    "docProps/app.xml",
    "docProps/core.xml",
    "_rels/.rels",
]

_MP3_FRAMES = (b"\xff\xfb\x90\x00" + b"\0" * 413) * 3


def wav(seconds: float = 0.1) -> bytes:
    """Return a PCM WAV file written by the standard library."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b"\x01\x02" * int(8000 * seconds))
    return buffer.getvalue()


def _iso_media(brand: bytes) -> bytes:
    ftyp = brand + struct.pack(">I", 0) + brand + b"isom"
    return (
        struct.pack(">I", 8 + len(ftyp))
        + b"ftyp"
        + ftyp
        + struct.pack(">I", 8)
        + b"free"
        + struct.pack(">I", 208)
        + b"mdat"
        + b"\0" * 200
    )


def m4a() -> bytes:
    """Return an MPEG-4 audio file with the brand iTunes and ffmpeg write."""
    return _iso_media(b"M4A ")


def m4v() -> bytes:
    """Return an MPEG-4 video file with the Apple M4V brand."""
    return _iso_media(b"M4V ")


def mp4() -> bytes:
    """Return an MPEG-4 video file with the generic ISO brand."""
    return _iso_media(b"isom")


def mov() -> bytes:
    """Return a QuickTime movie."""
    return _iso_media(b"qt  ")


def mp3() -> bytes:
    """Return bare MPEG-1 Layer III frames."""
    return _MP3_FRAMES


def mp3_with_cover_art(art_bytes: int = 200_000) -> bytes:
    """Return an MP3 whose ID3 cover art pushes the audio past ``art_bytes``."""
    picture = b"\0image/jpeg\0\x03\0" + b"\xff\xd8\xff\xe0" + b"\x5a" * art_bytes
    frame = b"APIC" + struct.pack(">I", len(picture)) + b"\0\0" + picture
    size = len(frame)
    syncsafe = bytes(
        [(size >> 21) & 127, (size >> 14) & 127, (size >> 7) & 127, size & 127]
    )
    return b"ID3\x03\0\0" + syncsafe + frame + _MP3_FRAMES


def ogg() -> bytes:
    """Return the first page of an Ogg Opus stream."""
    return b"OggS\0\x02" + b"\0" * 20 + b"\x01\x13OpusHead\x01" + b"\0" * 20


def flac() -> bytes:
    """Return a FLAC stream with a STREAMINFO block."""
    return b"fLaC\0\0\0\x22" + b"\0" * 50


def webm() -> bytes:
    """Return the EBML header of a WebM file."""
    return (
        b"\x1aE\xdf\xa3\x9fB\x86\x81\x01B\xf7\x81\x01B\xf2\x81\x04B\xf3\x81\x08"
        b"B\x82\x84webmB\x87\x81\x04B\x85\x81\x02"
    )


def zip_of(*members: str) -> bytes:
    """Return a ZIP archive that contains the named members in order."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for member in members:
            # A fixed date: tests use these bytes as parameter ids, and ids
            # that change with the clock stop `pytest -n auto`.
            info = zipfile.ZipInfo(member, date_time=(2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o600 << 16  # what writestr() sets for a name
            archive.writestr(info, "<xml/>" * 50, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def ooxml(main_part: str) -> bytes:
    """Return an Office Open XML package that libmagic calls application/zip."""
    return zip_of(*_PROPERTIES_FIRST, main_part)


def legacy_doc() -> bytes:
    """Return a legacy Word file whose directory sits 100 KB into the file.

    OLE2 allows the directory anywhere, and Word and LibreOffice write it after
    the text stream, so nothing near the start of the file says "Word".
    """
    return legacy_office("WordDocument")


def legacy_office(stream_name: str, application: str | None = None) -> bytes:
    """Return a legacy (OLE2) Office file with one main stream.

    Args:
        stream_name: Name of the main stream, which tells the applications apart.
        application: Creating application to record in a SummaryInformation
            stream, as Office and LibreOffice do. libmagic needs it to recognise
            PowerPoint.
    """
    end_of_chain, free, fat_sector = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD
    stream_start, stream_sectors = 2, 200
    directory_sector = stream_start + stream_sectors
    # A stream under 4096 bytes would have to go into the mini stream.
    summary_sectors = 8 if application else 0
    main_sectors = stream_sectors - summary_sectors
    summary_start = stream_start + main_sectors

    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII",
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
        b"\0" * 16,
        0x3E,
        3,
        0xFFFE,
        9,
        6,
        b"\0" * 6,
        0,
        2,
        directory_sector,
        0,
        4096,
        end_of_chain,
        0,
        end_of_chain,
        0,
    )
    header += struct.pack("<109I", 0, 1, *([free] * 107))

    fat = [fat_sector, fat_sector]
    fat += list(range(stream_start + 1, directory_sector))
    fat += [end_of_chain, end_of_chain]
    fat += [free] * (256 - len(fat))
    if application:
        fat[summary_start - 1] = end_of_chain

    def entry(
        name: str, kind: int, child: int, start: int, size: int, right: int = free
    ) -> bytes:
        encoded = name.encode("utf-16-le")
        return struct.pack(
            "<64sHBBIII16sIQQIQ",
            encoded,
            len(encoded) + 2,
            kind,
            1,
            free,
            right,
            child,
            b"\0" * 16,
            0,
            0,
            0,
            start,
            size,
        )

    directory = entry("Root Entry", 5, 1, end_of_chain, 0)
    directory += entry(
        stream_name,
        2,
        free,
        stream_start,
        main_sectors * 512,
        right=2 if application else free,
    )
    body = b"\0" * (main_sectors * 512)
    if application:
        directory += entry(
            "\x05SummaryInformation", 2, free, summary_start, summary_sectors * 512
        )
        body += _summary_information(application).ljust(summary_sectors * 512, b"\0")
        directory += b"\0" * 128
    else:
        directory += b"\0" * 256
    return header + struct.pack("<256I", *fat) + body + directory


def _summary_information(application: str) -> bytes:
    """Return a property set stream that names the creating application."""
    name = application.encode("ascii") + b"\0"
    value = struct.pack("<II", 0x1E, len(name)) + name.ljust(
        (len(name) + 3) & ~3, b"\0"
    )
    # One property (18, the application name) right after the set's own header.
    properties = struct.pack("<IIII", 16 + len(value), 1, 18, 16) + value
    format_id = bytes.fromhex("e0859ff2f94f6810ab9108002b27b3d9")
    return (
        struct.pack("<HHI16sI", 0xFFFE, 0, 0x00020006, b"\0" * 16, 1)
        + format_id
        + struct.pack("<I", 48)
        + properties
    )


def pdf(*contents: bytes, trailer: bytes = b"") -> bytes:
    """Return a PDF with one page per decoded content stream."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    page_refs: list[bytes] = []
    for content in contents:
        packed = zlib.compress(content, 9)
        objects.append(
            b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream"
            % (len(packed), packed)
        )
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1200 792]"
            b" /Contents %d 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
            % len(objects)
        )
        page_refs.append(b"%d 0 R" % len(objects))
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(page_refs),
        len(page_refs),
    )

    body = b"%PDF-1.4\n"
    offsets: list[int] = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    body += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    body += b"trailer\n<< /Size %d /Root 1 0 R %s >>\nstartxref\n%d\n%%%%EOF" % (
        len(objects) + 1,
        trailer,
        xref,
    )
    return body


def pdf_text(text: str) -> bytes:
    """Return a content stream that shows one line of text."""
    return f"BT /F1 8 Tf 20 700 Td ({text}) Tj ET".encode()


def text_pdf() -> bytes:
    """Return a one-page PDF with an extractable text layer."""
    return pdf(pdf_text("The quick brown fox jumps over the lazy dog. " * 3))


# Far more than can be parsed in the few seconds that a test of a time limit
# allows, on any machine: the parser has been made faster before.
OUTLASTS_A_TIME_LIMIT = 400_000


def slow_pdf(operators: int = 40_000) -> bytes:
    """Return a tiny PDF that takes many seconds and much memory to parse."""
    return pdf(b"BT /F1 8 Tf 20 700 Td " + b"(abcdefghij) Tj " * operators + b"ET")


def encrypted_pdf() -> bytes:
    """Return a PDF that no reader can open without the right password."""
    key = b"<" + b"5a" * 32 + b">"
    encryption = b"/Encrypt << /Filter /Standard /V 1 /R 2 /O %s /U %s /P -4 >>"
    return pdf(
        pdf_text("secret"),
        trailer=encryption % (key, key) + b" /ID [<01> <01>]",
    )


MARKDOWN = b"# Title\n\nSome *markdown* text with [a link](http://x.y).\n\n- item\n"
MARKDOWN_WITH_PYTHON = (
    b"# Setup\n\n```python\nimport os\n\n\ndef main():\n    return os.getcwd()\n```\n"
)
MARKDOWN_WITH_SCRIPT = (
    b"# Usage\n\n```js\nconst x = require('x');\nfunction go() { return x; }\n```\n"
)
CSV = b"name,qty\nbolt,1\nnut,2\n"
