"""RAG Processor.

React-based frontend for RAG pipeline with FastAPI backend integration
"""

import os
from importlib.metadata import PackageNotFoundError, version


def _resolve_version() -> str:
    """Return the version this code was released as.

    Releases are tagged without committing anything back, so the number in the
    repository's ``pyproject.toml`` is a placeholder. The release build writes
    the real one into the package metadata. A container image built from a
    checkout has to be told it, through ``RAG_PROCESSOR_VERSION``.

    Returns:
        str: The environment override, else the installed package's version,
        else ``0.0.0+unknown`` when the package is not installed.
    """
    # Accept the tag name as well as the bare number.
    override = os.environ.get("RAG_PROCESSOR_VERSION", "").strip().removeprefix("v")
    if override:
        return override
    try:
        return version("rag-processor")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _resolve_version()
__author__ = "Byron Williams"
__email__ = "byron@williamscpa.dev"

__all__ = [
    "__author__",
    "__email__",
    "__version__",
]
