"""Tests for the shared MIME detection module, using the installed libmagic."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from rag_processor.core.config import Settings
from rag_processor.routing import mime
from rag_processor.routing.detector import MIME_EXTENSIONS, FileTypeDetector
from rag_processor.routing.mime import detect_mime_from_bytes, detect_mime_from_path
from tests.unit import file_samples as samples


class TestCanonicalType:
    """One file must get one MIME type, whichever way it is read."""

    @pytest.mark.parametrize(
        ("filename", "content", "expected"),
        [
            ("a.wav", samples.wav(), "audio/wav"),
            ("a.m4a", samples.m4a(), "audio/mp4"),
            ("a.mp3", samples.mp3_with_cover_art(), "audio/mpeg"),
            ("d.doc", samples.legacy_doc(), "application/msword"),
            ("d.docx", samples.ooxml("word/document.xml"), samples.DOCX),
            ("d.zip", samples.zip_of("a", "b"), "application/zip"),
            ("d.md", samples.MARKDOWN_WITH_PYTHON, "text/markdown"),
        ],
    )
    def test_path_and_bytes_agree(
        self, tmp_path: Path, filename: str, content: bytes, expected: str
    ) -> None:
        """The upload endpoint reads from disk; other callers pass bytes."""
        stored = tmp_path / "stored.part"
        stored.write_bytes(content)

        assert detect_mime_from_path(stored, filename) == expected
        assert detect_mime_from_bytes(content, filename) == expected

    @pytest.mark.parametrize(
        ("filename", "expected"),
        [
            ("page.md", "text/markdown"),
            ("page.txt", "text/plain"),
            ("page.html", "text/html"),
            (None, "text/html"),
        ],
    )
    def test_extension_picks_the_kind_of_text(
        self, filename: str | None, expected: str
    ) -> None:
        """Only a known text extension overrides what libmagic guessed."""
        content = b"<!DOCTYPE html>\n<html><body><p>Hi</p></body></html>\n"

        assert detect_mime_from_bytes(content, filename) == expected

    @pytest.mark.parametrize("extension", [".txt", ".md", ".markdown", ".csv"])
    @pytest.mark.parametrize(
        "content",
        [
            b"From: a@example.com\nTo: b@example.com\nSubject: Hi\n\nHello\n",
            b'{"a": 1, "b": [1, 2, 3]}\n',
            b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"/>\n',
            b"%!PS-Adobe-3.0\n%%Title: x\n",
            b"{\\rtf1\\ansi hello}",
            "Caf\u00e9 na\u00efve\n".encode(),
            "Caf\u00e9 na\u00efve\n".encode("latin-1"),
            "Meeting notes\n".encode("utf-16"),
        ],
        ids=[
            "email",
            "json",
            "svg",
            "postscript",
            "rtf",
            "utf-8",
            "latin-1",
            "utf-16",
        ],
    )
    def test_text_named_as_text_is_text(self, content: bytes, extension: str) -> None:
        """Whatever libmagic makes of the words, the user called it text."""
        expected = {".txt": "text/plain", ".csv": "text/csv"}

        assert detect_mime_from_bytes(content, f"a{extension}") == expected.get(
            extension, "text/markdown"
        )

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (samples.pdf(), "application/pdf"),
            (samples.wav(), "audio/wav"),
            (samples.zip_of("a", "b"), "application/zip"),
            (b"hello\0world\n", "application/octet-stream"),
            (b"plain text\n" * 200_000 + b"\0\1\2", "application/octet-stream"),
        ],
        ids=["ascii-pdf", "wav", "zip", "nul-byte", "nul-byte-after-2-mb-of-text"],
    )
    def test_text_extension_does_not_relabel_other_content(
        self, tmp_path: Path, content: bytes, expected: str
    ) -> None:
        """A binary file keeps its own type when it is named like a text file."""
        path = tmp_path / "a.txt"
        path.write_bytes(content)

        assert detect_mime_from_path(path) == expected
        assert detect_mime_from_bytes(content, "a.txt") == expected

    def test_documentation_of_this_repository(self) -> None:
        """Real Markdown, much of it with code samples, is all Markdown."""
        root = Path(__file__).parents[2]
        documents = [*root.glob("*.md"), *(root / "docs").rglob("*.md")]
        assert len(documents) > 30

        others = {
            str(path.relative_to(root)): mime_type
            for path in documents
            if (mime_type := detect_mime_from_path(path)) != "text/markdown"
        }
        assert others == {}

    @pytest.mark.parametrize(
        ("reported", "expected"),
        [("audio/vnd.wave", "audio/wav"), ("audio/x-flac", "audio/flac")],
    )
    def test_names_used_by_other_libmagic_releases(
        self, monkeypatch: pytest.MonkeyPatch, reported: str, expected: str
    ) -> None:
        """The installed libmagic never says these, so its answer is replaced."""

        class OtherLibmagic:
            def from_buffer(self, _: bytes) -> str:
                return f"{reported}; charset=binary"

        monkeypatch.setattr("rag_processor.routing.mime._libmagic", OtherLibmagic)

        assert detect_mime_from_bytes(b"any", "a.bin") == expected

    @pytest.mark.parametrize("cut", [1, 10, 30, 200])
    def test_truncated_office_file_is_a_plain_zip(self, cut: int) -> None:
        """Without a complete member list there is no proof it is Office."""
        content = samples.ooxml("word/document.xml")[:-cut]

        assert detect_mime_from_bytes(content, "d.docx") == "application/zip"

    def test_member_list_is_read_up_to_a_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A huge member list is cut off instead of loaded into memory."""
        reads: list[int | None] = []

        class SpyStream(io.BytesIO):
            def read(self, size: int | None = -1, /) -> bytes:
                reads.append(size)
                return super().read(size)

        monkeypatch.setattr("rag_processor.routing.mime._ZIP_MAX_DIRECTORY", 100)
        monkeypatch.setattr("rag_processor.routing.mime.io.BytesIO", SpyStream)

        # The office part is listed last, past the limit, so it is never seen.
        content = samples.ooxml("word/document.xml")
        assert detect_mime_from_bytes(content, "d.docx") == "application/zip"
        assert reads[-1] == 100

    def test_every_allowed_type_has_an_extension(self) -> None:
        """Stored files are named after their type, so each type needs one."""
        allowed = Settings().allowed_mime_types

        assert [mime for mime in allowed if mime not in MIME_EXTENSIONS] == []


class TestPdfBehindWhiteSpace:
    """PDF readers open these, so the upload has to accept them."""

    @pytest.mark.parametrize(
        "space",
        [b"\r\n", b"  ", b"\n\n\n", b"\t\r\n "],
        ids=["crlf", "blanks", "lines", "mixed"],
    )
    def test_is_a_pdf(self, tmp_path: Path, space: bytes) -> None:
        content = space + samples.text_pdf()
        path = tmp_path / "a.pdf"
        path.write_bytes(content)

        assert detect_mime_from_path(path) == "application/pdf"
        assert detect_mime_from_bytes(content, "a.pdf") == "application/pdf"

    @pytest.mark.parametrize(
        "content",
        [
            b"\x00\x00" + samples.text_pdf(),
            b"junk\r\n" + samples.text_pdf(),
            b"\r\n" * 600 + samples.text_pdf(),
        ],
        ids=["nul-bytes", "other-text", "past-the-window"],
    )
    def test_anything_else_in_front_is_not(self, content: bytes) -> None:
        assert detect_mime_from_bytes(content, "a.pdf") != "application/pdf"


# A PDF of ASCII characters only, which is the kind that looks like a note
ASCII_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"xref\n0 3\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
    b"trailer\n<< /Size 3 /Root 1 0 R >>\nstartxref\n110\n%%EOF\n"
)
_TEXT_NAMES = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
}


class TestTextThatMentionsPdf:
    """libmagic calls any text a PDF that says "%PDF-" near its start."""

    @pytest.mark.parametrize("extension", list(_TEXT_NAMES))
    @pytest.mark.parametrize(
        "content",
        [
            b"Notes\n\nEvery PDF file starts with %PDF-1.7 on its first line.\n",
            b"field,value\nheader,%PDF-1.4\n",
            b"%PDF-1.7 is the header of a PDF 1.7 file.\nIt ends with %%EOF\n",
            b"%PDF-1.7\nis the first line, then come the objects and startxref.\n",
            b"# PDF\n\nA minimal file:\n\n```\n%PDF-1.4\n1 0 obj\n<<>>\nendobj\n```\n",
            "\ufeffLe format commence par %PDF-1.7, voil\u00e0.\n".encode(),
            b"x" * 900 + b" %PDF-1.7 quoted late\n",
        ],
        ids=[
            "sentence",
            "table-cell",
            "first-words",
            "first-line",
            "code-sample",
            "bom",
            "far-in",
        ],
    )
    def test_is_text(self, tmp_path: Path, content: bytes, extension: str) -> None:
        path = tmp_path / "stored.part"
        path.write_bytes(content)

        expected = _TEXT_NAMES[extension]
        assert detect_mime_from_path(path, f"note{extension}") == expected
        assert detect_mime_from_bytes(content, f"note{extension}") == expected

    @pytest.mark.parametrize("name", ["a.txt", "a.md", "a.csv", "a.pdf", "a"])
    @pytest.mark.parametrize(
        "content",
        [
            ASCII_PDF,
            ASCII_PDF.replace(b"\n", b"\r\n"),
            ASCII_PDF.replace(b"\n", b"\r"),
            b"\xef\xbb\xbf" + ASCII_PDF,
            b"junk\r\n" + ASCII_PDF,
            b"x" * 500 + b"\n" + ASCII_PDF,
            ASCII_PDF + b"left over\n",
            ASCII_PDF[:80],
            b"xx" + ASCII_PDF[:80],
            samples.text_pdf(),
            samples.encrypted_pdf(),
        ],
        ids=[
            "ascii",
            "crlf",
            "cr",
            "bom",
            "junk",
            "much-junk",
            "junk-at-the-end",
            "cut-off",
            "junk-and-cut-off",
            "binary",
            "encrypted",
        ],
    )
    def test_a_pdf_is_still_a_pdf(
        self, tmp_path: Path, content: bytes, name: str
    ) -> None:
        path = tmp_path / "stored.part"
        path.write_bytes(content)

        assert detect_mime_from_path(path, name) == "application/pdf"
        assert detect_mime_from_bytes(content, name) == "application/pdf"

    def test_a_note_without_a_text_name_is_left_to_libmagic(self) -> None:
        content = b"Every PDF file starts with %PDF-1.7.\n"

        assert detect_mime_from_bytes(content, "note.pdf") == "application/pdf"
        assert detect_mime_from_bytes(content, "note") == "application/pdf"


class TestUnrecognisedByLibmagic:
    """libmagic 5.46 answers "unknown" for many ZIP archives."""

    @pytest.fixture(autouse=True)
    def unknown_to_libmagic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make every libmagic release answer the way 5.46 does."""
        answer = "application/octet-stream; charset=binary"
        magic = SimpleNamespace(from_buffer=lambda _content: answer)
        monkeypatch.setattr(mime, "_libmagic", lambda: magic)

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (samples.ooxml("word/document.xml"), samples.DOCX),
            (samples.zip_of("a.txt", "b.txt"), "application/zip"),
            # Not a ZIP from the first byte, so its member list proves nothing.
            (
                b"\x00\x01" + samples.ooxml("word/document.xml"),
                "application/octet-stream",
            ),
        ],
        ids=["office", "plain-zip", "zip-behind-other-bytes"],
    )
    def test_only_a_file_that_starts_as_a_zip_is_treated_as_one(
        self, content: bytes, expected: str
    ) -> None:
        assert detect_mime_from_bytes(content, "d.docx") == expected


class TestDetectorFromPath:
    """FileTypeDetector must judge the user's filename, not the stored name."""

    def test_uses_the_original_filename(self, tmp_path: Path) -> None:
        """The stored name carries no information about the upload."""
        stored = tmp_path / "0b1c.part"
        stored.write_bytes(samples.wav())

        result = FileTypeDetector().detect_from_path(stored, "memo.wav")

        assert result.mime_type == "audio/wav"
        assert result.extension_match is True
        assert result.confidence == "high"
