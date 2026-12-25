"""Tests for the downstream service configuration."""

from __future__ import annotations

from pathlib import Path

import pytest

from rag_processor.core.config import settings
from rag_processor.core.exceptions import ConfigurationError
from rag_processor.core.pipeline_config import (
    PipelineConfig,
    get_pipeline_config,
    load_pipeline_config,
    substitute_env_vars,
)
from rag_processor.models.job import Pipeline

SHIPPED = Path(__file__).resolve().parents[2] / "config" / "pipelines.yaml"


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "pipelines.yaml"
    path.write_text(text)
    return path


class TestSubstituteEnvVars:
    """`${VAR}` and `${VAR:-default}` behave as in a shell."""

    @pytest.mark.parametrize(
        ("env", "text", "expected"),
        [
            ({"A": "x"}, "${A}/y", "x/y"),
            ({"A": "x", "B": "y"}, "${A}-${B}", "x-y"),
            ({"A": "x"}, "${A:-d}", "x"),
            ({}, "${A:-http://h:1/p}", "http://h:1/p"),
            ({"A": ""}, "${A:-d}", "d"),
            ({}, "${A}", ""),
            ({}, "${A:-}", ""),
            ({}, "plain", "plain"),
        ],
    )
    def test_substitution(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        text: str,
        expected: str,
    ) -> None:
        for name in ("A", "B"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        assert substitute_env_vars(text) == expected


class TestShippedConfig:
    """The file in this repository."""

    def test_nothing_is_set_up_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("PREPARE_DOC_URL", raising=False)
        monkeypatch.delenv("PREPARE_AUDIO_URL", raising=False)

        config = load_pipeline_config(SHIPPED)

        assert {c.url for c in config.pipelines.values()} == {""}

    def test_services_come_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PREPARE_DOC_URL", "http://doc:8000")
        monkeypatch.setenv("PREPARE_DOC_API_KEY", "doc-key")
        monkeypatch.setenv("PREPARE_AUDIO_URL", "http://audio:8000")
        monkeypatch.setenv("PREPARE_AUDIO_LANGUAGE", "es")

        pipelines = load_pipeline_config(SHIPPED).pipelines

        assert pipelines[Pipeline.OCR] == pipelines[Pipeline.DOC_PROCESSING]
        assert pipelines[Pipeline.OCR].url == "http://doc:8000"
        assert pipelines[Pipeline.OCR].api_key == "doc-key"
        assert pipelines[Pipeline.TRANSCRIPTION].url == "http://audio:8000"
        assert pipelines[Pipeline.TRANSCRIPTION].options == {"language": "es"}

    def test_is_the_default(self) -> None:
        get_pipeline_config.cache_clear()

        assert get_pipeline_config() == load_pipeline_config(SHIPPED)
        assert Path(settings.pipeline_config_path).resolve() == SHIPPED


class TestLoadPipelineConfig:
    """A broken file stops the service instead of falling back to a guess."""

    @pytest.mark.parametrize(
        ("text", "problem"),
        [
            ("pipelines: [", "expected"),
            ("", "PipelineConfiguration"),
            ("pipelines: {ocr: {name: x, url: 'doc:8000'}}", "must start with http"),
            ("pipelines: {ocr: {name: x, timeuot: 5}}", "timeuot"),
            ("pipelines: {unknown: {name: x}}", "unknown"),
            ("pipelines: {ocr: {name: x, retries: {max_attempts: 0}}}", "max_attempts"),
        ],
    )
    def test_invalid_file(self, tmp_path: Path, text: str, problem: str) -> None:
        path = _write(tmp_path, text)

        with pytest.raises(ConfigurationError, match=problem):
            load_pipeline_config(path)

    def test_missing_file(self, tmp_path: Path) -> None:
        path = tmp_path / "missing.yaml"

        with pytest.raises(ConfigurationError, match="Cannot load pipeline config"):
            load_pipeline_config(path)

    def test_leftover_vector_stores_block_is_ignored(self, tmp_path: Path) -> None:
        config = load_pipeline_config(
            _write(tmp_path, "vector_stores: {default: {type: x}}\npipelines: {}")
        )

        assert config.pipelines == {}

    def test_api_key_is_optional(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EMPTY_KEY", "")

        assert PipelineConfig(name="x").api_key is None
        assert PipelineConfig(name="x", api_key_env="EMPTY_KEY").api_key is None
