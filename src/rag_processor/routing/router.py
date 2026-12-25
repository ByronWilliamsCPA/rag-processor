"""File routing to processing pipelines.

Routes classified files to appropriate processing pipelines.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from rag_processor.models.job import FileClassification, Pipeline
from rag_processor.routing.classifier import ClassificationResult, FileClassifier
from rag_processor.utils.logging import get_logger

logger = get_logger(__name__)


# Default mapping from classification to pipeline
DEFAULT_ROUTING: dict[FileClassification, Pipeline] = {
    FileClassification.SCANNED_PDF: Pipeline.OCR,
    FileClassification.BORN_DIGITAL_PDF: Pipeline.DOC_PROCESSING,
    FileClassification.IMAGE: Pipeline.OCR,
    FileClassification.AUDIO: Pipeline.TRANSCRIPTION,
    FileClassification.VIDEO: Pipeline.TRANSCRIPTION,
    FileClassification.DOCUMENT: Pipeline.DOC_PROCESSING,
    FileClassification.UNKNOWN: Pipeline.NONE,
}


@dataclass
class RoutingResult:
    """Result of file routing decision.

    Attributes:
        classification (FileClassification): The file classification.
        pipeline (Pipeline): The target processing pipeline.
        confidence (str): Confidence level of the routing decision.
        details (dict[str, str | int | float]): Additional routing details.
        rejection_reason (str | None): Why the file cannot be processed at all, in
            words meant for the user. None if it can.
    """

    classification: FileClassification
    pipeline: Pipeline
    confidence: str
    details: dict[str, str | int | float]
    rejection_reason: str | None = None


class FileRouter:
    """Routes files to appropriate processing pipelines.

    Combines file classification with routing logic to determine
    which pipeline should process each file.

    Args:
        routing_config (dict[FileClassification, Pipeline] | None): Optional custom routing
            configuration. If not provided, uses DEFAULT_ROUTING.

    Example:
        router = FileRouter()
        result = router.route_from_bytes(file_content, "document.pdf")
        print(f"Route to: {result.pipeline}")
    """

    def __init__(
        self,
        routing_config: dict[FileClassification, Pipeline] | None = None,
    ) -> None:
        self._classifier = FileClassifier()
        self._routing = routing_config or DEFAULT_ROUTING

    def route_from_bytes(
        self,
        content: bytes,
        filename: str | None = None,
    ) -> RoutingResult:
        """Route a file based on its content bytes.

        Args:
            content (bytes): File content as bytes.
            filename (str | None): Optional filename for type detection.

        Returns:
            RoutingResult: RoutingResult with routing decision.
        """
        return self._route(
            self._classifier.classify_from_bytes(content, filename),
            filename,
        )

    def route_from_path(
        self,
        file_path: str | Path,
        filename: str | None = None,
        *,
        mime_type: str | None = None,
    ) -> RoutingResult:
        """Route a file based on its path without loading the whole file.

        Args:
            file_path (str | Path): Path to the file.
            filename (str | None): Name the user gave the file. Defaults to the
                name on disk.
            mime_type (str | None): Canonical MIME type, if the caller has already
                detected it.

        Returns:
            RoutingResult: RoutingResult with routing decision.
        """
        path = Path(file_path)
        name = filename or path.name
        return self._route(
            self._classifier.classify_from_path(path, name, mime_type=mime_type),
            name,
        )

    def _route(
        self,
        classification_result: ClassificationResult,
        filename: str | None,
    ) -> RoutingResult:
        """Look up the pipeline for a classified file.

        Args:
            classification_result (ClassificationResult): How the file was classified.
            filename (str | None): Filename for the log entry.

        Returns:
            RoutingResult: RoutingResult with routing decision.
        """
        pipeline = self._routing.get(
            classification_result.classification,
            Pipeline.NONE,
        )

        logger.info(
            "File routed",
            classification=classification_result.classification.value,
            pipeline=pipeline.value,
            confidence=classification_result.confidence,
            filename=filename,
        )

        return RoutingResult(
            classification=classification_result.classification,
            pipeline=pipeline,
            confidence=classification_result.confidence,
            details=classification_result.details,
            rejection_reason=classification_result.rejection_reason,
        )

    def get_pipeline_for_classification(
        self,
        classification: FileClassification,
    ) -> Pipeline:
        """Get the pipeline for a given classification.

        Args:
            classification (FileClassification): File classification.

        Returns:
            Pipeline: Target pipeline for the classification.
        """
        return self._routing.get(classification, Pipeline.NONE)

    def is_supported(self, classification: FileClassification) -> bool:
        """Check if a classification has a supported pipeline.

        Args:
            classification (FileClassification): File classification.

        Returns:
            bool: True if classification has a non-NONE pipeline.
        """
        pipeline = self._routing.get(classification, Pipeline.NONE)
        return pipeline != Pipeline.NONE
