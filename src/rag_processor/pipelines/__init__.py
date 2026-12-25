"""Hand-off of uploaded files to the downstream services."""

from __future__ import annotations

from rag_processor.pipelines.errors import PipelineError
from rag_processor.pipelines.runner import run_pipeline

__all__ = ["PipelineError", "run_pipeline"]
