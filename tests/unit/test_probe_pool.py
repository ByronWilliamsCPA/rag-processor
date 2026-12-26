"""How many PDFs are classified at once."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from rag_processor.core.config import Settings
from rag_processor.routing import probe_pool

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


@pytest.fixture(autouse=True)
def fresh_executor() -> Generator[None, None, None]:
    """Forget the executor made for another test, and the one made here."""
    probe_pool.pdf_probe_executor.cache_clear()
    yield
    probe_pool.pdf_probe_executor.cache_clear()


@pytest.mark.parametrize(
    ("configured", "cpus", "threads"),
    [
        (0, 1, 2),  # never just one: a slow PDF would hold up every other
        (0, 4, 4),
        (0, 64, 8),
        (1, 16, 1),
        (12, 1, 12),
    ],
)
def test_thread_count(
    monkeypatch: pytest.MonkeyPatch, configured: int, cpus: int, threads: int
) -> None:
    monkeypatch.setattr(probe_pool.settings, "pdf_probe_concurrency", configured)
    monkeypatch.setattr(probe_pool, "usable_cpus", lambda: cpus)

    executor = probe_pool.pdf_probe_executor()

    assert executor._max_workers == threads
    assert probe_pool.pdf_probe_executor() is executor
    executor.shutdown()


@pytest.fixture
def eight_cpus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the process run on eight CPUs, whatever this machine has."""
    monkeypatch.setattr(
        probe_pool.os, "sched_getaffinity", lambda _: set(range(8)), raising=False
    )
    monkeypatch.setattr(probe_pool.sys, "platform", "linux")


@pytest.mark.skipif(sys.platform != "linux", reason="control groups are Linux")
@pytest.mark.usefixtures("eight_cpus")
@pytest.mark.parametrize(
    ("files", "cpus"),
    [
        # cgroup version 2; the first is the production container
        ({"cpu.max": "100000 100000\n"}, 1),
        ({"cpu.max": "250000 100000\n"}, 2),
        ({"cpu.max": "50000 100000\n"}, 1),
        ({"cpu.max": "max 100000\n"}, 8),
        # version 1
        ({"cpu/cpu.cfs_quota_us": "200000\n", "cpu/cpu.cfs_period_us": "100000\n"}, 2),
        ({"cpu/cpu.cfs_quota_us": "-1\n", "cpu/cpu.cfs_period_us": "100000\n"}, 8),
        # nothing to read, or nothing that makes sense
        ({}, 8),
        ({"cpu.max": "nonsense\n"}, 8),
        ({"cpu.max": "100000 0\n"}, 8),
    ],
)
def test_usable_cpus_follows_the_quota(
    tmp_path: Path, files: dict[str, str], cpus: int
) -> None:
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(content)

    assert probe_pool.usable_cpus(tmp_path) == cpus


def test_usable_cpus_follows_the_affinity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        probe_pool.os, "sched_getaffinity", lambda _: {0}, raising=False
    )
    monkeypatch.setattr(probe_pool.sys, "platform", "linux")

    assert probe_pool.usable_cpus(tmp_path) == 1


def test_usable_cpus_without_affinity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(probe_pool.sys, "platform", "darwin")
    monkeypatch.setattr(probe_pool.os, "cpu_count", lambda: None)

    assert probe_pool.usable_cpus(tmp_path) == 1


def test_concurrency_setting() -> None:
    assert Settings.model_fields["pdf_probe_concurrency"].default == 0
    for wrong in (-1, 65):
        with pytest.raises(ValidationError):
            Settings(pdf_probe_concurrency=wrong)
