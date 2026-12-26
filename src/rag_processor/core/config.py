"""Configuration settings for RAG Processor.

Settings are loaded from environment variables with the prefix 'RAG_PROCESSOR_'.
Pydantic-settings handles the parsing and validation.
"""

from __future__ import annotations

import os
from typing import Literal

from pydantic import Field, IPvAnyNetwork
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuration settings for the application.

    Loaded from environment variables with RAG_PROCESSOR_ prefix.

    Attributes:
        model_config: Pydantic settings configuration.
        log_level (Literal['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']): The logging level for the application.
        json_logs (bool): Flag to enable or disable JSON formatted logs.
        include_timestamp (bool): Flag to include timestamps in logs.
        cloudflare_team_domain (str): Cloudflare Access team domain.
        cloudflare_audience_tag (str): Cloudflare Access audience tag.
        cloudflare_enabled (bool): Enable/disable Cloudflare authentication.
        environment (Literal['development', 'staging', 'production']): Kind of deployment; production refuses to start without authentication.
        docs_enabled (bool): Serve /docs, /redoc and /openapi.json.
        metrics_enabled (bool): Serve Prometheus metrics at /metrics.
        jwks_stale_seconds (int): How long cached signing keys outlive their TTL while Cloudflare cannot be reached.
        cors_allowed_origins (list[str]): Allowed CORS origins list.
        enqueue_enabled (bool): Enable background processing via Redis/RQ.
        job_retention_days (int): Days to keep batch, job and event data in Redis (0 keeps it forever).
        file_retention_days (int): Days before the files of finished, expired batches are deleted (0 keeps them).
        stale_job_sweep_interval_seconds (int): Seconds between checks for lost jobs.
        rate_limiting_enabled (bool): Enable rate limiting middleware.
        rate_limit_rpm (int): Rate limit requests per minute per IP.
        rate_limit_trusted_proxies (list[IPvAnyNetwork]): Networks whose client IP header the rate limiter believes.
        rate_limit_client_ip_header (str): Header to read the real client IP from when a trusted proxy connects.
        redis_host (str): Redis server hostname.
        redis_port (int): Redis server port.
        redis_password (str): Redis password (empty for no auth).
        redis_db (int): Redis database number.
        upload_dir (str): Directory for uploaded files.
        result_dir (str): Directory for processing results.
        pipeline_config_path (str): YAML file that describes downstream services.
        max_file_size_mb (int): Maximum file size in megabytes.
        max_files_per_upload (int): Maximum number of files in one upload.
        max_upload_total_mb (int): Maximum combined size of the files in one upload.
        allowed_mime_types (list[str]): Allowed MIME types for upload.
        pdf_probe_max_pages (int): Maximum pages read to classify a PDF.
        pdf_probe_timeout_seconds (float): Time limit for classifying one PDF.
        pdf_probe_memory_mb (int): Memory limit for classifying one PDF.
        pdf_probe_concurrency (int): PDFs classified at once; 0 chooses from the CPUs.
        pdf_scanned_chars_threshold (int): Chars per page under which a page may count as scanned.
        pdf_scanned_high_confidence_chars (int): Scanned-PDF high confidence chars per page threshold.
        pdf_digital_high_confidence_chars (int): Born-digital-PDF high confidence chars per page threshold.
        readiness_require_redis (bool): If true, readiness probe returns 503 when Redis is unreachable.
    """

    model_config = SettingsConfigDict(
        env_prefix="rag_processor_",
        # RAG_PROCESSOR_ENV_FILE names another file; empty reads none. It is an
        # environment variable so that child processes follow it too.
        env_file=os.environ.get("RAG_PROCESSOR_ENV_FILE", ".env"),
        case_sensitive=False,
        extra="ignore",
    )

    # Logging
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    json_logs: bool = False
    include_timestamp: bool = True

    # Cloudflare Access Authentication
    cloudflare_team_domain: str = Field(
        default="",
        description="Cloudflare Access team domain (e.g., myteam.cloudflareaccess.com)",
    )
    cloudflare_audience_tag: str = Field(
        default="",
        description="Cloudflare Access audience tag for this application",
    )
    cloudflare_enabled: bool = Field(
        default=True,
        description="Enable Cloudflare authentication (set to false for local dev)",
    )

    # Deployment and authentication safety. The combination of these values with
    # the Cloudflare settings above is checked when the application starts, not
    # here, because importing the app must work without any configuration (tests,
    # OpenAPI export).
    environment: Literal["development", "staging", "production"] = Field(
        default="development",
        description=(
            "Kind of deployment. With 'production' the app refuses to start "
            "while Cloudflare authentication is disabled."
        ),
    )
    docs_enabled: bool = Field(
        default=True,
        description=(
            "Serve the API schema and its viewers at /openapi.json, /docs and "
            "/redoc. These paths are public, so turn them off in production."
        ),
    )
    metrics_enabled: bool = Field(
        default=True,
        description=(
            "Serve Prometheus metrics at /metrics. The path takes no sign-in; "
            "keep it off any public route."
        ),
    )
    jwks_stale_seconds: int = Field(
        default=86400,
        ge=0,
        description=(
            "How long cached Cloudflare signing keys stay usable past their "
            "one-hour lifetime while the certs endpoint cannot be reached. 0 "
            "rejects every token as soon as a due refresh fails."
        ),
    )

    # CORS
    # Empty by default so production deployments must opt in explicitly via
    # RAG_PROCESSOR_CORS_ALLOWED_ORIGINS. The previous version of this setting
    # shipped dev http://localhost origins as defaults, which SonarCloud S5332
    # flagged for the obvious reason that they're plaintext http; more
    # importantly, baked-in defaults make it too easy to ship a production
    # build that accidentally trusts dev origins.
    # Local dev: see .env.example / docs for the recommended dev value.
    cors_allowed_origins: list[str] = Field(
        default_factory=list,
        description=(
            "Allowed CORS origins. Must be an explicit list of origins (no "
            "wildcard) because allow_credentials=True. Set via "
            "RAG_PROCESSOR_CORS_ALLOWED_ORIGINS as a JSON array; empty by "
            "default."
        ),
    )

    # Background processing
    enqueue_enabled: bool = Field(
        default=False,
        description=(
            "Persist uploaded batches/jobs to Redis and enqueue them to RQ for "
            "background processing. Disabled by default so deployments without "
            "a Redis/RQ worker accept uploads without attempting to queue them. "
            "Set to true once a worker is running."
        ),
    )

    job_retention_days: int = Field(
        default=7,
        ge=0,
        description=(
            "Days to keep batch, job and event data in Redis, counted from the "
            "last update. 0 keeps it forever. See file_retention_days for files."
        ),
    )
    file_retention_days: int = Field(
        default=0,
        ge=0,
        description=(
            "Delete uploaded files and results of finished work that are at least "
            "this many days old and whose records have expired (see "
            "job_retention_days). 0, the default, keeps files forever. Only runs "
            "when enqueue_enabled is true."
        ),
    )
    stale_job_sweep_interval_seconds: int = Field(
        default=60,
        ge=5,
        description=(
            "How often the gateway looks for jobs whose worker died mid-run, or "
            "that left the queue without starting, and marks them failed. Only "
            "runs when enqueue_enabled is true."
        ),
    )

    # Rate Limiting
    rate_limiting_enabled: bool = Field(
        default=True,
        description="Enable rate limiting middleware (set to false for testing)",
    )
    rate_limit_rpm: int = Field(
        default=60,
        ge=1,
        description="Rate limit requests per minute per IP",
    )
    rate_limit_trusted_proxies: list[IPvAnyNetwork] = Field(
        default_factory=list,
        description=(
            "Networks (CIDR) of the reverse proxies in front of the app, as a "
            "JSON array. The client IP header is believed only when the "
            "connecting peer is in one of them, because anyone else could forge "
            "it to evade per-IP limits. Empty means the peer address is used."
        ),
    )
    rate_limit_client_ip_header: str = Field(
        default="CF-Connecting-IP",
        description=(
            "Header that a proxy listed in rate_limit_trusted_proxies uses for "
            "the real client IP (e.g. CF-Connecting-IP for Cloudflare, "
            "X-Forwarded-For for generic proxies)."
        ),
    )

    # Redis
    redis_host: str = Field(
        default="localhost",
        description="Redis server hostname",
    )
    redis_port: int = Field(
        default=6379,
        ge=1,
        le=65535,
        description="Redis server port",
    )
    redis_password: str = Field(
        default="",
        description="Redis password (empty for no auth)",
    )
    redis_db: int = Field(
        default=0,
        ge=0,
        le=15,
        description="Redis database number",
    )

    # File Upload
    upload_dir: str = Field(
        default="/data/uploads",
        description="Directory for uploaded files",
    )
    result_dir: str = Field(
        default="/data/results",
        description="Directory for processing results",
    )
    pipeline_config_path: str = Field(
        default="config/pipelines.yaml",
        description=(
            "YAML file that describes the downstream services. A relative path "
            "is resolved against the working directory."
        ),
    )
    max_file_size_mb: int = Field(
        default=100,
        ge=1,
        le=500,
        description="Maximum file size in megabytes",
    )
    max_files_per_upload: int = Field(
        default=100,
        ge=1,
        description="Maximum number of files in one upload",
    )
    max_upload_total_mb: int = Field(
        default=500,
        ge=1,
        description="Maximum combined size of the files in one upload, in megabytes",
    )
    allowed_mime_types: list[str] = Field(
        default=[
            # PDF
            "application/pdf",
            # Images
            "image/png",
            "image/jpeg",
            "image/gif",
            "image/webp",
            "image/tiff",
            # Audio
            "audio/mpeg",
            "audio/wav",
            "audio/mp4",
            "audio/ogg",
            "audio/flac",
            # Video
            "video/mp4",
            "video/webm",
            "video/quicktime",
            # Documents
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            # Text
            "text/plain",
            "text/markdown",
            "text/csv",
        ],
        description="Allowed MIME types for upload",
    )

    # Limits for the child process that reads a PDF to classify it
    pdf_probe_max_pages: int = Field(
        default=10,
        ge=1,
        description=(
            "Maximum number of pages read to classify a PDF, spread evenly over "
            "the document."
        ),
    )
    pdf_probe_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="A PDF that takes longer than this to classify is rejected.",
    )
    pdf_probe_memory_mb: int = Field(
        default=384,
        ge=256,
        description=(
            "A PDF that needs more memory than this to classify is rejected. The "
            "default is enough for 100,000 characters on one page or a 95 MB scan, "
            "and fits a container with 512 MB."
        ),
    )
    pdf_probe_concurrency: int = Field(
        default=0,
        ge=0,
        le=64,
        description=(
            "PDFs classified at the same time by one API process; others wait their "
            "turn. 0, the default, takes the number of CPUs the process may use, at "
            "least 2 and at most 8."
        ),
    )

    # PDF classification thresholds (chars per page)
    pdf_scanned_chars_threshold: int = Field(
        default=50,
        ge=0,
        description=(
            "A PDF with fewer extracted characters per page than this is classified "
            "as scanned if it also has no text, a picture, glyphs without characters "
            "or text drawn as outlines. A picture page with fewer needs OCR."
        ),
    )
    pdf_scanned_high_confidence_chars: int = Field(
        default=10,
        ge=0,
        description=(
            "A scanned-PDF classification is reported 'high' confidence when "
            "chars/page is below this value, otherwise 'medium'."
        ),
    )
    pdf_digital_high_confidence_chars: int = Field(
        default=200,
        ge=0,
        description=(
            "A born-digital-PDF classification is reported 'high' confidence "
            "when chars/page exceeds this value, otherwise 'medium'."
        ),
    )

    # Readiness
    readiness_require_redis: bool = Field(
        default=False,
        description=(
            "If true, the /health/ready probe returns 503 when Redis is "
            "unreachable. Default false so deployments/CI without a Redis "
            "dependency still report ready while the check stays truthful in "
            "the response body."
        ),
    )

    @property
    def job_retention_seconds(self) -> int | None:
        """Get the Redis retention period in seconds.

        Returns:
            int | None: Seconds to keep job data, or None to keep it forever.
        """
        return self.job_retention_days * 86_400 or None

    @property
    def max_file_size_bytes(self) -> int:
        """Get max file size in bytes.

        Returns:
            int: Maximum file size in bytes.
        """
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_upload_total_bytes(self) -> int:
        """Get the maximum combined upload size in bytes.

        Returns:
            int: Maximum combined size of the files in one upload in bytes.
        """
        return self.max_upload_total_mb * 1024 * 1024


# A single, global instance of the settings
settings = Settings()
