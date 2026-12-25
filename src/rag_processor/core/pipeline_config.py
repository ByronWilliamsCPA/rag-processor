"""Configuration of the downstream services that process files.

Loaded from the YAML file named by `settings.pipeline_config_path`, with
``${VAR:-default}`` replaced from the environment.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from rag_processor.core.config import settings
from rag_processor.core.exceptions import ConfigurationError
from rag_processor.models.job import (
    Pipeline,  # noqa: TC001 - Pydantic resolves it at runtime
)

# ${VAR_NAME} or ${VAR_NAME:-default_value}
ENV_VAR_PATTERN = re.compile(r"\$\{([^}:-]+)(?::-([^}]*))?\}")


def substitute_env_vars(value: str) -> str:
    """Substitute environment variables in a string.

    An unset or empty variable takes the default, as in a shell.

    Args:
        value (str): String that may contain `${VAR}` or `${VAR:-default}`.

    Returns:
        str: String with the variables substituted.
    """
    return ENV_VAR_PATTERN.sub(
        lambda match: os.environ.get(match.group(1)) or match.group(2) or "", value
    )


class RetryConfig(BaseModel):
    """How to retry a request that failed for a temporary reason.

    Attributes:
        model_config: Pydantic model settings.
        max_attempts (int): Attempts per request, including the first.
        initial_delay (float): Seconds before the second attempt.
        backoff_multiplier (float): Factor applied to the delay after each attempt.
        max_delay (float): Longest delay in seconds.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_attempts: int = Field(default=3, ge=1)
    initial_delay: float = Field(default=2.0, ge=0)
    backoff_multiplier: float = Field(default=2.0, ge=1)
    max_delay: float = Field(default=60.0, ge=0)


class PipelineConfig(BaseModel):
    """One downstream service.

    Attributes:
        model_config: Pydantic model settings.
        name (str): Name used in logs.
        url (str): Base URL. Empty if the service is not set up.
        api_key_env (str): Environment variable that holds the API key.
        timeout (int): Seconds one job may take in total.
        attempt_timeout (int | None): Seconds one upload of the file may wait
            for the answer before it counts as timed out. None gives it all the
            time the job has left, so that it cannot be tried again.
        poll_timeout (int): The same for a status or result request.
        max_file_size_mb (int | None): Largest file the service accepts, as set
            in the service itself. None if it has no limit of its own.
        max_duration_hours (float | None): Longest recording the service
            accepts, as set in the service itself. None if it has no such limit.
        retries (RetryConfig): Retry behaviour.
        options (dict[str, str]): Extra request parameters for the service.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    url: str = ""
    api_key_env: str = ""
    timeout: int = Field(default=900, ge=1)
    attempt_timeout: int | None = Field(default=None, ge=1)
    poll_timeout: int = Field(default=60, ge=1)
    max_file_size_mb: int | None = Field(default=None, ge=1)
    # The service takes no smaller value either.
    max_duration_hours: float | None = Field(default=None, ge=0.1, allow_inf_nan=False)
    retries: RetryConfig = RetryConfig()
    options: dict[str, str] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def _check_url(cls, url: str) -> str:
        """Reject a URL that no request could be sent to.

        Args:
            url (str): Configured URL.

        Returns:
            str: The URL, unchanged.

        Raises:
            ValueError: If the URL is set but does not start with http(s)://.
        """
        if url and not url.startswith(("http://", "https://")):
            msg = "must start with http:// or https://"
            raise ValueError(msg)
        return url

    @property
    def api_key(self) -> str | None:
        """Read the API key from the environment.

        Returns:
            str | None: The key, or None if the service needs none.
        """
        return os.environ.get(self.api_key_env) or None


class PipelineConfiguration(BaseModel):
    """All downstream services.

    Unknown top-level blocks are ignored, such as `vector_stores` in older files.

    Attributes:
        model_config: Pydantic model settings.
        pipelines (dict[Pipeline, PipelineConfig]): Service for each pipeline.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    pipelines: dict[Pipeline, PipelineConfig]


def _substitute(node: Any) -> Any:
    """Substitute environment variables in every string of a parsed YAML file.

    Args:
        node (Any): Parsed YAML value.

    Returns:
        Any: The same structure with variables substituted.
    """
    if isinstance(node, dict):
        return {key: _substitute(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_substitute(item) for item in node]
    return substitute_env_vars(node) if isinstance(node, str) else node


def load_pipeline_config(path: str | Path) -> PipelineConfiguration:
    """Load the pipeline configuration.

    Args:
        path (str | Path): YAML file to read.

    Returns:
        PipelineConfiguration: The validated configuration.

    Raises:
        ConfigurationError: If the file is missing or invalid.
    """
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return PipelineConfiguration.model_validate(_substitute(raw))
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        msg = f"Cannot load pipeline config {path}: {exc}"
        raise ConfigurationError(msg, details={"path": str(path)}) from exc


@lru_cache(maxsize=1)
def get_pipeline_config() -> PipelineConfiguration:
    """Load the configured pipelines once per process.

    Returns:
        PipelineConfiguration: The pipeline configuration.
    """
    return load_pipeline_config(settings.pipeline_config_path)
