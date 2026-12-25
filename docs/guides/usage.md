---
title: "Usage"
schema_type: common
status: published
owner: core-maintainer
purpose: "Show developers how to install RAG Processor and reach it from code."
tags:
  - guide
  - usage
---

To upload files through the web page, read the [User Guide](user-guide.md), and
[Troubleshooting](troubleshooting.md) if something goes wrong. The rest of this page is for
developers.

## Installation

### From Source

```bash
git clone https://github.com/ByronWilliamsCPA/rag-processor
cd rag-processor
uv sync --all-extras
```

To run the whole stack, see the [README](https://github.com/ByronWilliamsCPA/rag-processor#readme)
and the [Configuration Guide](configuration.md).

## HTTP API

RAG Processor is a service used through its HTTP API, not a published library: `POST /api/v1/ingest`,
the batch and job status endpoints, and `WS /ws/batch/{batch_id}`. See the
[API Reference](../api-reference.md).

## Package internals

The snippets below only exercise the package itself.

### Basic Import

```python
from rag_processor import __version__

print(f"Version: {__version__}")
```

### Logging

```python
from rag_processor.utils.logging import get_logger, setup_logging

# Setup logging
setup_logging(level="DEBUG", json_logs=False)

# Get a logger
logger = get_logger(__name__)
logger.info("Hello from RAG Processor")
```
