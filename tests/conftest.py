"""Pytest configuration and shared fixtures for RAG Processor tests.

This module provides:
- Test fixture paths and directories
- Pytest markers for test categorization, applied by test directory
- Isolation from a developer's local .env file
- Shared fixtures for common test resources
- Temporary directory management
"""

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pytest

# Disable rate limiting for tests to prevent 429 errors
# This must be set before importing the app/settings
os.environ.setdefault("RAG_PROCESSOR_RATE_LIMITING_ENABLED", "false")

# Disable Cloudflare authentication for integration tests (bypass mode)
# Auth middleware tests explicitly enable it when needed
os.environ.setdefault("RAG_PROCESSOR_CLOUDFLARE_ENABLED", "false")

# CORS origins are now empty-by-default in production (see config.py /
# SECURITY-FINDINGS.md §2.2). Tests need explicit dev origins so the CORS
# integration test can verify the middleware actually emits
# Access-Control-Allow-Origin. Must be set before the app is imported.
os.environ.setdefault(
    "RAG_PROCESSOR_CORS_ALLOWED_ORIGINS",
    '["http://localhost:3000","http://localhost:5173",'
    '"http://127.0.0.1:3000","http://frontend:3000"]',
)

# #CRITICAL: Data Integrity: Settings reads `.env` from the working directory, and
# importing the module builds the global `settings`. A developer's .env must not
# change what the tests see, or break the import with an invalid value.
# #VERIFY: import from an empty directory, then switch the file off for every
# Settings() a test builds. Must run before anything else imports the app.
with tempfile.TemporaryDirectory() as _empty_dir, contextlib.chdir(_empty_dir):
    from rag_processor.core.config import Settings
Settings.model_config["env_file"] = None

# ============================================================================
# Test Fixture Paths
# ============================================================================

# Root paths
PROJECT_ROOT = Path(__file__).parent.parent
TESTS_DIR = Path(__file__).parent
FIXTURES_DIR = PROJECT_ROOT / "data" / "test_fixtures"
BENCHMARKS_DIR = PROJECT_ROOT / "data" / "benchmarks"


# ============================================================================
# Pytest Markers
# ============================================================================


def pytest_configure(config: pytest.Config) -> None:
    """Register custom pytest markers for test pyramid.

    Test Pyramid Markers:
        unit: Fast, isolated tests (no external dependencies)
        integration: Tests verifying component interaction
        security: Security-focused assertion tests
        perf: Performance and load tests
        slow: Tests that take significant time

    Args:
        config: Pytest configuration object.
    """
    # Test type markers (for test pyramid)
    config.addinivalue_line(
        "markers",
        "unit: Unit tests (fast, isolated, no external dependencies)",
    )
    config.addinivalue_line(
        "markers",
        "integration: Integration tests (moderate speed, may use fixtures)",
    )
    config.addinivalue_line(
        "markers",
        "security: Security-focused tests (auth, input validation, etc.)",
    )
    config.addinivalue_line(
        "markers",
        "perf: Performance and load tests (benchmarking, stress testing)",
    )
    config.addinivalue_line(
        "markers",
        "performance: Alias for perf marker",
    )

    # Execution modifier markers
    config.addinivalue_line(
        "markers",
        "slow: Slow tests (can be excluded with -m 'not slow')",
    )
    config.addinivalue_line(
        "markers",
        "smoke: Smoke tests for quick sanity checks",
    )
    config.addinivalue_line(
        "markers",
        "regression: Regression tests for previously fixed bugs",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test with the name of its tier: `unit` or `integration`.

    Runs before pytest applies `-m`, so `-m unit` selects all of tests/unit and not
    only the tests that carry the marker by hand.

    Args:
        items (list[pytest.Item]): The collected tests, changed in place.
    """
    for item in items:
        for tier in ("unit", "integration"):
            if item.path.is_relative_to(TESTS_DIR / tier):
                item.add_marker(tier)


# ============================================================================
# Fixture Directory Fixtures
# ============================================================================


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    """Return path to test fixtures directory.

    Returns:
        Path object pointing to the test fixtures directory.
    """
    return FIXTURES_DIR


@pytest.fixture(scope="session")
def benchmarks_dir() -> Path:
    """Return path to benchmarks directory.

    Returns:
        Path object pointing to the benchmarks directory.
    """
    return BENCHMARKS_DIR


# ============================================================================
# Temporary Directory Fixtures
# ============================================================================


@pytest.fixture
def tmp_output_dir(tmp_path: Path) -> Path:
    """Return temporary directory for test outputs.

    Creates and returns a clean temporary directory for each test to write
    output files.

    Args:
        tmp_path: Pytest's built-in tmp_path fixture.

    Returns:
        Path object pointing to the temporary output directory.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir(exist_ok=True)
    return output_dir


@pytest.fixture
def tmp_cache_dir(tmp_path: Path) -> Path:
    """Return temporary directory for caching.

    Creates and returns a clean temporary cache directory for each test.

    Args:
        tmp_path: Pytest's built-in tmp_path fixture.

    Returns:
        Path object pointing to the temporary cache directory.
    """
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    return cache_dir


# ============================================================================
# Logging Fixtures
# ============================================================================


@pytest.fixture(autouse=True)
def setup_logging() -> None:
    """Setup test logging configuration.

    Automatically applied to all tests to ensure consistent logging setup.
    """
    from rag_processor.utils.logging import setup_logging

    setup_logging(level="DEBUG", json_logs=False, include_timestamp=False)


# ============================================================================
# Redis isolation
# ============================================================================


@pytest.fixture(autouse=True)
def event_redis() -> Iterator[fakeredis.FakeRedis]:
    """Send published events to an in-memory Redis.

    Without this, any test that touches the queue would write to whatever Redis
    is listening on the developer's machine.

    Yields:
        The Redis that events are published to during the test.
    """
    fake = fakeredis.FakeRedis(decode_responses=True)
    with patch(
        "rag_processor.websocket.events._get_shared_redis_client", return_value=fake
    ):
        yield fake
