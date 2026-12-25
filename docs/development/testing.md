---
title: "Testing"
schema_type: common
status: published
owner: core-maintainer
purpose: "Testing guide for RAG Processor."
tags:
  - development
  - testing
---

This guide covers the testing strategy and patterns for RAG Processor.

## Running Tests

Install everything first: `uv sync --all-extras`. The application's framework is an optional extra, so a smaller
install cannot run the tests.

### Full Test Suite

```bash
# All tests with the 80% coverage floor, as CI runs them
uv run pytest --cov-fail-under=80

# The same across the supported Python versions, or on one of them
uv run nox -s test
uv run nox -s test-3.12
```

The floor is not applied by default, so that a part of the suite can be run without failing on coverage.

### Parts of the Suite

```bash
uv run pytest -m unit
uv run pytest -m integration

# One file (--no-cov skips the coverage table)
uv run pytest tests/unit/test_routing.py --no-cov
```

A `.env` file in the project root does not affect the tests.

### End-to-End Tests

`tests/e2e` starts the real gateway and worker against a real Redis, with stand-ins for Prepare-Doc,
Prepare-Audio and Cloudflare Access. The stand-ins copy the services' HTTP behaviour, so check them when a
service changes its API.

```bash
uv run pytest tests/e2e --no-cov

# Against a Redis of its own instead of a throwaway redis-server
E2E_REDIS_URL=redis://127.0.0.1:6390/0 uv run pytest tests/e2e --no-cov
```

Without either, the tests are skipped. CI runs them in the "Pipeline End-to-End Test" job, where
`E2E_REQUIRE_REDIS=1` makes a missing Redis a failure. Run them without `-n` when `E2E_REDIS_URL` is set.

## Test Structure

```text
tests/
├── conftest.py          # Shared fixtures and markers
├── unit/                # Unit tests
├── integration/         # Integration tests
└── e2e/                 # Whole flow across processes, needs Redis
```

## Coverage Requirements

- **Full suite**: at least 80%, enforced by the "Full Test Suite" job in CI
- **Unit tests alone**: `uv run nox -s unit` requires 85%

## Writing Tests

### Test Markers

`unit` and `integration` come from the directory a test is in, so do not add them by hand. The exception is
`tests/e2e`, which marks itself `integration`. Mark a test that takes long as `slow`; `uv run nox -s fast` leaves
those out.

```python
import pytest


@pytest.mark.slow
def test_slow_example():
    """A test that the fast loop skips."""
```

## Continuous Integration

The tests run on pull requests, on pushes to `main`, `master` and `develop`, and in the merge queue.
