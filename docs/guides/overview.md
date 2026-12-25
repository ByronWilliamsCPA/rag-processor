---
title: "Overview"
schema_type: common
status: published
owner: core-maintainer
purpose: "Point each reader of RAG Processor to the right guide."
tags:
  - guide
  - overview
---

RAG Processor is the ingest gateway and router for the Foundry RAG pipeline: a FastAPI backend
with a React web page for uploading files and following their processing.

## Uploading files

If you use the web page, you only need these two:

- [User Guide](user-guide.md): sign in, upload, follow the status and download results, and
  what the service does not do.
- [Troubleshooting](troubleshooting.md): what each message means and what to do.

## Running and developing the service

1. **Configuration**: the [Configuration Guide](configuration.md) covers settings, the
   processing services, size limits and how long data is kept.
2. **Installation and use**: see [Usage](usage.md).
3. **API**: see the [API Reference](../api-reference.md).
4. **Architecture**: see [Architecture](../development/architecture.md).

The project uses:

- **Python** 3.11 to 3.14, with type annotations
- **UV** for dependency management
- **Ruff** for linting and formatting
- **BasedPyright** for strict type checking
- **pytest**, with at least 80% coverage required in CI
- **Pre-commit hooks** and **GitHub Actions** for automated checks
