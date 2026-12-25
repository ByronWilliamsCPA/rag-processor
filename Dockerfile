# Multi-stage Dockerfile for RAG Processor
# Optimized for production with security best practices and minimal image size

# =============================================================================
# Stage 1: Builder - Install dependencies
# =============================================================================
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder

# Set working directory
WORKDIR /app

# Install system dependencies for building Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    git \
    && rm -rf /var/lib/apt/lists/*

# Install UV for fast dependency management
COPY --from=ghcr.io/astral-sh/uv:0.11.16@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d /uv /usr/local/bin/uv

# Copy dependency files
COPY pyproject.toml uv.lock ./

# Install dependencies to a virtual environment
# This creates .venv/ which we'll copy to the final stage.
# The `api` extra carries FastAPI, uvicorn, python-multipart and the Prometheus
# client; without it the image builds but cannot start. The `monitoring` extra
# carries sentry-sdk, which does nothing unless SENTRY_DSN is set. Keep both
# `uv sync` calls in step.
RUN uv sync --frozen --no-dev --extra api --extra monitoring --no-install-project

# Copy application code
COPY . .

# Install the project itself (non-editable, so the runtime stage needs only .venv)
RUN uv sync --frozen --no-dev --extra api --extra monitoring --no-editable

# =============================================================================
# Stage 2: Runtime - Minimal production image
# =============================================================================
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

# Metadata labels (OCI standard)
LABEL org.opencontainers.image.title="RAG Processor"
LABEL org.opencontainers.image.description="Ingest gateway and router for the Foundry RAG pipeline"
LABEL org.opencontainers.image.authors="Byron Williams <byron@williamscpa.dev>"
LABEL org.opencontainers.image.url="https://github.com/ByronWilliamsCPA/rag-processor"
LABEL org.opencontainers.image.source="https://github.com/ByronWilliamsCPA/rag-processor"
LABEL org.opencontainers.image.licenses="MIT"

# Install runtime dependencies only, plus Debian security updates published since
# the base image was built. libmagic1 is the C library python-magic loads when the
# app is imported; it is not part of the slim base image.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
    ca-certificates \
    libmagic1 \
    && rm -rf /var/lib/apt/lists/*

# Security: Create non-root user
RUN groupadd -r appuser && useradd -r -g appuser -u 1000 appuser

# Create data directories for file storage (used by volume mounts)
RUN mkdir -p /data/uploads /data/results && \
    chown -R appuser:appuser /data

# Set working directory
WORKDIR /app

# Copy virtual environment from builder
COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv

# Copy runtime configuration. The application itself is installed in .venv.
COPY --chown=appuser:appuser config ./config

# Set environment variables. PYTHONPATH lets docker-compose mount ./src over the
# installed package for local development; the directory is absent otherwise.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app/src

# Releases are tagged without a commit, so an image built from a checkout has to
# be told its version: --build-arg APP_VERSION=1.2.3. Left empty, the application
# reports the placeholder from pyproject.toml. Declared this late so that a new
# version does not rebuild the layers above.
ARG APP_VERSION=""
ENV RAG_PROCESSOR_VERSION="${APP_VERSION}"
LABEL org.opencontainers.image.version="${APP_VERSION:-unreleased}"

# Switch to non-root user
USER appuser

# Expose port (default for FastAPI/web apps)
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health/live')" || exit 1

# Default command - run web server
CMD ["uvicorn", "rag_processor.main:app", "--host", "0.0.0.0", "--port", "8000"]
# =============================================================================
# Build Arguments (optional, for build-time configuration)
# =============================================================================
# Example:
# ARG BUILD_ENV=production
# ENV ENVIRONMENT=${BUILD_ENV}

# =============================================================================
# Multi-architecture support
# =============================================================================
# Build for multiple platforms:
# docker buildx build --platform linux/amd64,linux/arm64 -t myimage:latest .
