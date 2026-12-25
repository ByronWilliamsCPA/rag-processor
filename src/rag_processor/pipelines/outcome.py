"""What running a pipeline produced."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rag_processor.models.job_warnings import JobWarning


@dataclass(frozen=True)
class AdapterResult:
    """What an adapter received from its service.

    Attributes:
        files (dict[str, bytes]): Result files by name.
        warnings (tuple[JobWarning, ...]): What the files are missing.
    """

    files: dict[str, bytes]
    warnings: tuple[JobWarning, ...] = field(default=())


@dataclass(frozen=True)
class PipelineResult:
    """A stored result.

    Attributes:
        result_path (str): Folder that holds the files, relative to
            `settings.result_dir`.
        warnings (tuple[JobWarning, ...]): What the files are missing.
    """

    result_path: str
    warnings: tuple[JobWarning, ...] = field(default=())
