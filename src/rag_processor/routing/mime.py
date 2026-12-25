"""MIME type detection shared by upload validation and file routing.

libmagic reports what the bytes look like, which is not always the name the rest
of the service uses. This module is the only place that turns libmagic's answer
into one canonical MIME type, so the upload allowlist and the router always see
the same value for the same file.
"""

from __future__ import annotations

import io
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

import magic

if TYPE_CHECKING:
    from collections.abc import Iterator

# Different names libmagic releases use for a type the service already knows.
_ALIASES: dict[str, str] = {
    "audio/x-wav": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/x-flac": "audio/flac",
    "audio/x-m4a": "audio/mp4",
    "video/x-m4v": "video/mp4",
}

_ZIP = "application/zip"
_PDF = "application/pdf"
_UNKNOWN = "application/octet-stream"
_PDF_HEADER = b"%PDF-"
# How far into a file PDF readers look for the header.
_PDF_HEADER_WINDOW = 1024
# How a PDF opens: the header line, comment lines, then the first object. White
# space, a byte order mark or a few bytes of junk may stand in front.
_PDF_OPENING = re.compile(
    rb"""
    (?:\xef\xbb\xbf)? \s* (?s:.{0,8}?)    # byte order mark, white space, junk
    %PDF-\d\.\d [^\r\n]* [\r\n] \s*        # header line
    (?: %[^\r\n]* [\r\n] \s* )*             # comment lines
    \d+ \s+ \d+ \s+ obj\b                    # first object
    """,
    re.VERBOSE,
)
# How every complete PDF ends.
_PDF_ENDING = re.compile(rb"startxref\s+\d+\s+%%EOF\s*\Z")

# Folder that holds the main part of each Office Open XML package type.
_OFFICE_TYPES: dict[bytes, str] = {
    b"word/": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    b"xl/": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    b"ppt/": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    ),
}

_TEXT_TYPES_BY_EXTENSION: dict[str, str] = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
}

_CHUNK = 1024 * 1024

# ZIP layout (PKWARE APPNOTE 4.3.7, 4.3.12 and 4.3.16).
_ZIP_FILE_SIGNATURE = b"PK\x03\x04"
_ZIP_END_SIGNATURE = b"PK\x05\x06"
_ZIP_END_SIZE = 22
_ZIP_MAX_COMMENT = 0xFFFF
_ZIP_ENTRY_SIGNATURE = b"PK\x01\x02"
_ZIP_ENTRY_SIZE = 46
_ZIP_MAX_DIRECTORY = 4 * 1024 * 1024


@lru_cache(maxsize=1)
def _libmagic() -> magic.Magic:
    """Return the process-wide libmagic handle.

    python-magic guards each handle with its own lock, so sharing it between
    worker threads is safe.

    Returns:
        magic.Magic: Handle that reports both the MIME type and the charset.
    """
    return magic.Magic(mime=True, mime_encoding=True)


def detect_mime_from_path(path: Path, filename: str | None = None) -> str:
    """Detect the canonical MIME type of a file on disk.

    Args:
        path (Path): File to inspect.
        filename (str | None): Name the user gave the file, when it differs from
            the name on disk. Only used to choose between text types.

    Returns:
        str: Canonical MIME type.
    """
    # libmagic reads a bounded prefix of the file (7 MiB in current releases) and
    # seeks for the few structures that lie further in. Handing it a short prefix
    # buffer instead would break two common uploads: MP3 files whose cover art
    # comes before the audio, and legacy Office files whose directory is near the
    # end. Both come back as a generic type when the buffer is cut short.
    answer = _libmagic().from_file(str(path))
    with path.open("rb") as stream:
        return _canonical_type(answer, stream, filename or path.name)


def detect_mime_from_bytes(content: bytes, filename: str | None = None) -> str:
    """Detect the canonical MIME type of a complete file held in memory.

    Args:
        content (bytes): The whole file. A truncated ZIP or legacy Office file is
            reported as its generic container type.
        filename (str | None): Name the user gave the file. Only used to choose
            between text types.

    Returns:
        str: Canonical MIME type.
    """
    answer = _libmagic().from_buffer(content)
    return _canonical_type(answer, io.BytesIO(content), filename)


def _canonical_type(answer: str, stream: BinaryIO, filename: str | None) -> str:
    """Turn a libmagic answer into the MIME type the service uses.

    Args:
        answer (str): libmagic output, for example ``text/plain; charset=utf-8``.
        stream (BinaryIO): The file content, seekable.
        filename (str | None): Name the user gave the file.

    Returns:
        str: Canonical MIME type.
    """
    reported, _, charset = answer.partition("; charset=")
    mime_type = _ALIASES.get(reported, reported)

    # libmagic 5.46 answers "unknown" for many ZIP archives, Office files among
    # them, where earlier releases said ZIP. The file's first bytes settle it.
    if mime_type == _UNKNOWN and _starts_like_zip(stream):
        mime_type = _ZIP

    # For a PDF with binary content, libmagic wants the header at the start, or
    # after one line feed. PDF readers also open one with other white space in
    # front, as some web applications write it.
    if mime_type == _UNKNOWN and _starts_like_pdf(stream):
        mime_type = _PDF

    # #CRITICAL: Security: a ZIP archive is only an Office document if its own
    # member list says so. The filename is never evidence, and neither is
    # libmagic, which accepts any archive that starts with a "word/" member.
    # #VERIFY: test_filename_does_not_buy_acceptance uploads look-alike archives.
    if mime_type == _ZIP or mime_type in _OFFICE_TYPES.values():
        return _office_type(stream) or _ZIP

    # #ASSUME: Data Integrity: libmagic guesses what a text file is from keywords. It
    # calls Markdown with a code sample Python or HTML, notes that start with
    # "From:" an email, and a small JSON or SVG example by that name. The user's
    # extension is better evidence, as long as the content really is text. PDF is
    # the one other format we accept that can consist of ASCII characters only,
    # and libmagic calls any text a PDF that mentions "%PDF-" in its first 1024
    # bytes. So such a file stays a PDF only if it is built like one.
    # #VERIFY: test_text_extension_does_not_relabel_other_content and
    # TestTextThatMentionsPdf.
    declared = _TEXT_TYPES_BY_EXTENSION.get(Path(filename or "").suffix.lower())
    if not declared or charset == "binary":
        return mime_type
    if mime_type != _PDF:
        return declared if _is_text(stream, charset) else _UNKNOWN
    if _is_text(stream, charset) and not _is_built_like_a_pdf(stream):
        return declared
    return mime_type


def _is_built_like_a_pdf(stream: BinaryIO) -> bool:
    """Tell a PDF from text that mentions the PDF header.

    A PDF has its header line and first object at the start, or, if more than a
    few bytes stand in front of the header, at least ends as PDFs do.

    Args:
        stream (BinaryIO): The file content, seekable.

    Returns:
        bool: True if the file opens or ends like a PDF.
    """
    stream.seek(0)
    if _PDF_OPENING.match(stream.read(_PDF_HEADER_WINDOW)):
        return True
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - _PDF_HEADER_WINDOW))
    return _PDF_ENDING.search(stream.read()) is not None


def _starts_like_zip(stream: BinaryIO) -> bool:
    """Check for the signature that opens a ZIP archive.

    Args:
        stream (BinaryIO): The file content, seekable.

    Returns:
        bool: True if the file starts with a ZIP member header.
    """
    stream.seek(0)
    return stream.read(len(_ZIP_FILE_SIGNATURE)) == _ZIP_FILE_SIGNATURE


def _starts_like_pdf(stream: BinaryIO) -> bool:
    """Check for a PDF header with nothing but white space before it.

    Args:
        stream (BinaryIO): The file content, seekable.

    Returns:
        bool: True if the first other bytes of the file are a PDF header.
    """
    stream.seek(0)
    return stream.read(_PDF_HEADER_WINDOW).lstrip().startswith(_PDF_HEADER)


def _is_text(stream: BinaryIO, charset: str) -> bool:
    """Check the whole file for NUL bytes, which text does not contain.

    libmagic settles the charset from the start of the file, so binary data behind
    a long run of text would go unnoticed.

    Args:
        stream (BinaryIO): The file content, seekable.
        charset (str): Character encoding reported by libmagic.

    Returns:
        bool: True if the content is text all the way through.
    """
    if charset.startswith(("utf-16", "utf-32")):
        return True  # NUL is an ordinary part of these encodings.
    stream.seek(0)
    return all(b"\0" not in chunk for chunk in iter(lambda: stream.read(_CHUNK), b""))


def _office_type(stream: BinaryIO) -> str | None:
    """Identify an Office Open XML package by its member list.

    Args:
        stream (BinaryIO): Seekable ZIP archive.

    Returns:
        str | None: The Office MIME type, or None if the archive does not have
        the content-types part plus the main folder of exactly one Office type.
    """
    names = set(_zip_member_names(stream))
    if b"[Content_Types].xml" not in names:
        return None
    matches = [
        mime_type
        for folder, mime_type in _OFFICE_TYPES.items()
        if any(name.startswith(folder) for name in names)
    ]
    return matches[0] if len(matches) == 1 else None


def _zip_member_names(stream: BinaryIO) -> Iterator[bytes]:
    """Yield member names from a ZIP central directory without decompressing.

    # #CRITICAL: Security: the archive is untrusted. ``zipfile`` would load the
    # whole central directory and build an object per entry, so a 100 MB upload
    # made only of directory entries costs close to 900 MB of memory (measured).
    # #VERIFY: at most ``_ZIP_MAX_DIRECTORY`` bytes are read, enough for tens of
    # thousands of members, and no member data is read at all.

    ZIP64 archives are not followed. An Office document needs ZIP64 only above
    4 GB or 65,535 members, far past the upload limit.

    Args:
        stream (BinaryIO): Seekable ZIP archive.

    Yields:
        bytes: Raw member name. Nothing is yielded for a malformed archive.
    """
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - _ZIP_END_SIZE - _ZIP_MAX_COMMENT))
    tail = stream.read()
    end = tail.rfind(_ZIP_END_SIGNATURE)
    if end < 0 or len(tail) - end < _ZIP_END_SIZE:
        return

    stream.seek(_little_endian(tail, end + 16, 4))
    directory = stream.read(
        min(_little_endian(tail, end + 12, 4), _ZIP_MAX_DIRECTORY),
    )
    position = 0
    while directory.startswith(
        _ZIP_ENTRY_SIGNATURE, position
    ) and position + _ZIP_ENTRY_SIZE <= len(directory):
        name_start = position + _ZIP_ENTRY_SIZE
        name_end = name_start + _little_endian(directory, position + 28, 2)
        yield directory[name_start:name_end]
        extra_length = _little_endian(directory, position + 30, 2)
        comment_length = _little_endian(directory, position + 32, 2)
        position = name_end + extra_length + comment_length


def _little_endian(data: bytes, offset: int, length: int) -> int:
    """Read an unsigned little-endian integer.

    Args:
        data (bytes): Buffer to read from.
        offset (int): Position of the first byte.
        length (int): Number of bytes.

    Returns:
        int: The decoded value.
    """
    return int.from_bytes(data[offset : offset + length], "little")
