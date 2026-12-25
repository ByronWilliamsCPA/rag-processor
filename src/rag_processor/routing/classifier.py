"""PDF and file classification.

Classifies PDFs as scanned (image-based) or born-digital (text-based).
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from rag_processor.core.config import settings
from rag_processor.models.job import FileClassification
from rag_processor.routing.detector import FileTypeDetector
from rag_processor.routing.pdf_probe import (
    SCAN_COVERAGE,
    PdfText,
    PicturePage,
    UnreadablePdfError,
    measure_text,
    probe_pdf,
)
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)


@dataclass
class ClassificationResult:
    """Result of file classification.

    Attributes:
        classification (FileClassification): The file classification enum value.
        confidence (str): Confidence level (high, medium, low).
        details (dict[str, str | int | float]): Additional classification details.
        rejection_reason (str | None): Why the file cannot be processed at all, in
            words meant for the user. None if it can.
    """

    classification: FileClassification
    confidence: str
    details: dict[str, str | int | float]
    rejection_reason: str | None = None


class FileClassifier:
    """Classifies files for pipeline routing.

    Determines the appropriate processing pipeline based on file type
    and content analysis. For PDFs, distinguishes between scanned
    (image-based) and born-digital (text-based) documents. A document is
    scanned as soon as one of its pages would be lost by extracting text.

    Args:
        scanned_chars_threshold (int | None): Characters below which a page holds
            next to no text. Defaults to the configured
            ``pdf_scanned_chars_threshold``.
        scanned_high_confidence_chars (int | None): Chars/page below which a scanned
            classification is 'high' confidence. Defaults to settings.
        digital_high_confidence_chars (int | None): Chars/page above which a born-digital
            classification is 'high' confidence. Defaults to settings.
        pdf_max_pages (int | None): Maximum pages read per PDF. Defaults to settings.
        pdf_timeout_seconds (float | None): Time limit per PDF on disk. Defaults to
            settings.

    Example:
        classifier = FileClassifier()
        result = classifier.classify_from_bytes(pdf_content, "document.pdf")
        print(f"Classification: {result.classification}")
    """

    def __init__(
        self,
        *,
        scanned_chars_threshold: int | None = None,
        scanned_high_confidence_chars: int | None = None,
        digital_high_confidence_chars: int | None = None,
        pdf_max_pages: int | None = None,
        pdf_timeout_seconds: float | None = None,
    ) -> None:
        self._detector = FileTypeDetector()
        self._scanned_chars_threshold = (
            scanned_chars_threshold
            if scanned_chars_threshold is not None
            else settings.pdf_scanned_chars_threshold
        )
        self._scanned_high_confidence_chars = (
            scanned_high_confidence_chars
            if scanned_high_confidence_chars is not None
            else settings.pdf_scanned_high_confidence_chars
        )
        self._digital_high_confidence_chars = (
            digital_high_confidence_chars
            if digital_high_confidence_chars is not None
            else settings.pdf_digital_high_confidence_chars
        )
        self._pdf_max_pages = (
            pdf_max_pages if pdf_max_pages is not None else settings.pdf_probe_max_pages
        )
        self._pdf_timeout_seconds = (
            pdf_timeout_seconds
            if pdf_timeout_seconds is not None
            else settings.pdf_probe_timeout_seconds
        )

    def classify_from_bytes(
        self,
        content: bytes,
        filename: str | None = None,
    ) -> ClassificationResult:
        """Classify a file from its content bytes.

        A PDF is parsed in the calling thread without a time limit. Use
        :meth:`classify_from_path` for files from users.

        Args:
            content (bytes): File content as bytes.
            filename (str | None): Optional filename for type detection.

        Returns:
            ClassificationResult: ClassificationResult with classification and confidence.
        """
        detection = self._detector.detect_from_bytes(content, filename)
        return self._classify(
            detection.mime_type,
            partial(measure_text, io.BytesIO(content), self._pdf_max_pages),
        )

    def classify_from_path(
        self,
        file_path: str | Path,
        filename: str | None = None,
        *,
        mime_type: str | None = None,
    ) -> ClassificationResult:
        """Classify a file from its path without loading the whole file.

        Blocks while a PDF is analyzed in a child process, at most for the
        configured timeout.

        Args:
            file_path (str | Path): Path to the file.
            filename (str | None): Name the user gave the file. Defaults to the
                name on disk.
            mime_type (str | None): Canonical MIME type, if the caller has already
                detected it.

        Returns:
            ClassificationResult: ClassificationResult with classification and confidence.
        """
        path = Path(file_path)
        if mime_type is None:
            mime_type = self._detector.detect_from_path(path, filename).mime_type
        return self._classify(
            mime_type,
            partial(
                probe_pdf,
                path,
                max_pages=self._pdf_max_pages,
                timeout_seconds=self._pdf_timeout_seconds,
                memory_mb=settings.pdf_probe_memory_mb,
            ),
        )

    def _classify(
        self,
        mime_type: str,
        measure_pdf: Callable[[], PdfText],
    ) -> ClassificationResult:
        """Map a detected MIME type to a classification.

        Args:
            mime_type (str): Canonical MIME type of the file.
            measure_pdf (Callable[[], PdfText]): Reads the text density. Called for
                PDFs only; every other type is classified by MIME type alone.

        Returns:
            ClassificationResult: ClassificationResult with classification and confidence.
        """
        if mime_type == "application/pdf":
            return self._classify_pdf(measure_pdf)
        if mime_type.startswith("image/"):
            return ClassificationResult(
                classification=FileClassification.IMAGE,
                confidence="high",
                details={"mime_type": mime_type},
            )
        if mime_type.startswith("audio/"):
            return ClassificationResult(
                classification=FileClassification.AUDIO,
                confidence="high",
                details={"mime_type": mime_type},
            )
        if mime_type.startswith("video/"):
            return ClassificationResult(
                classification=FileClassification.VIDEO,
                confidence="high",
                details={"mime_type": mime_type},
            )
        if self._is_document_mime(mime_type):
            return ClassificationResult(
                classification=FileClassification.DOCUMENT,
                confidence="high",
                details={"mime_type": mime_type},
            )
        return ClassificationResult(
            classification=FileClassification.UNKNOWN,
            confidence="low",
            details={"mime_type": mime_type},
        )

    def _classify_pdf(
        self,
        measure_pdf: Callable[[], PdfText],
    ) -> ClassificationResult:
        """Classify a PDF as scanned or born-digital.

        It is scanned if a page is a picture whose text cannot be extracted, or a
        page of glyphs whose characters the file does not say, or if the text is
        scarce and there is something else the text could be in: no text at all,
        a picture, glyphs of that kind, or a page drawn in curves. Scarce text
        alone, as on slides and short letters, is still born-digital.

        Args:
            measure_pdf (Callable[[], PdfText]): Reads the text density.

        Returns:
            ClassificationResult: ClassificationResult for the PDF. A PDF that
            cannot be read has a ``rejection_reason``.
        """
        try:
            text = measure_pdf()
        except UnreadablePdfError as exc:
            logger.warning("PDF rejected", reason=exc.message)
            return ClassificationResult(
                classification=FileClassification.UNKNOWN,
                confidence="low",
                details={"error": exc.message},
                rejection_reason=exc.message,
            )

        chars_per_page = text.sampled_chars / text.sampled_pages
        needs_ocr = self._pages_needing_ocr(text)
        scarce = chars_per_page < self._scanned_chars_threshold
        # A page of glyphs without characters is lost like a scan. Fewer glyphs
        # than the threshold may be decoration set in a symbol font.
        unmapped = any(
            count >= self._scanned_chars_threshold for count in text.unmapped_pages
        )
        # #ASSUME: Data Integrity: sending a text document to OCR costs time, while
        # extracting text from a scan silently loses it, so doubt goes to OCR.
        # #VERIFY: tests/unit/test_routing_accuracy.py counts both kinds of error.
        if (
            needs_ocr
            or unmapped
            or (
                scarce
                and (
                    not text.sampled_chars
                    or text.picture_pages
                    or text.drawn_pages
                    or text.unmapped_pages
                )
            )
        ):
            classification = FileClassification.SCANNED_PDF
            is_clear_cut = chars_per_page < self._scanned_high_confidence_chars
        else:
            classification = FileClassification.BORN_DIGITAL_PDF
            is_clear_cut = chars_per_page > self._digital_high_confidence_chars

        details: dict[str, str | int | float] = {
            "total_pages": text.total_pages,
            "sampled_pages": text.sampled_pages,
            "sampled_chars": text.sampled_chars,
            "chars_per_page": round(chars_per_page, 2),
            "threshold": self._scanned_chars_threshold,
            "pages_needing_ocr": len(needs_ocr),
        }
        logger.debug("PDF classified", classification=classification.value, **details)
        return ClassificationResult(
            classification=classification,
            confidence="high" if is_clear_cut else "medium",
            details=details,
        )

    def _pages_needing_ocr(self, text: PdfText) -> list[PicturePage]:
        """Pick the pages that extracting text would lose.

        Args:
            text (PdfText): What was found on the pages.

        Returns:
            list[PicturePage]: Pages that are one picture, with no text to speak
            of or only invisible text.
        """
        pages = [
            page
            for page in text.picture_pages
            if page.coverage >= SCAN_COVERAGE
            and (page.hidden_text or page.chars < self._scanned_chars_threshold)
        ]
        # #EDGE: Data Integrity: a picture alone on the first page of a longer
        # document is taken for its cover. A scanned first page in front of typed
        # pages looks the same and is missed.
        # #VERIFY: the accuracy set holds both and records the second as failing.
        only_first = [page.number for page in pages] == [1]
        if only_first and text.total_pages > 1 and not pages[0].hidden_text:
            return []
        return pages

    def _is_document_mime(self, mime_type: str) -> bool:
        """Check if MIME type is an office document.

        Args:
            mime_type (str): MIME type string.

        Returns:
            bool: True if MIME type is a document.
        """
        document_types = {
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "text/plain",
            "text/markdown",
            "text/csv",
        }
        return mime_type in document_types
