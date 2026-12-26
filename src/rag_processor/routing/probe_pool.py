"""The threads on which PDFs are classified, and how many there are.

Classifying a PDF starts a child process, and a thread waits for it. On the event
loop's default threads, ``min(32, os.cpu_count() + 4)`` of them, that many
children run at once whatever CPUs the container has, and every other call that
needs a thread waits behind them.
"""

from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from rag_processor.core.config import settings
from rag_processor.utils.logging import get_logger

logger = get_logger(__name__)

# At least two, so that one slow PDF does not hold up every other one.
_FEWEST = 2
# Each probe is a process of its own, and memory does not grow with the CPUs.
_MOST = 8
# Where a container finds its own control group.
_CGROUP_ROOT = Path("/sys/fs/cgroup")


@lru_cache(maxsize=1)
def pdf_probe_executor() -> ThreadPoolExecutor:
    """Return the executor that PDFs are classified on, made on first use.

    As many PDFs are classified at once as it has threads. The others wait in its
    queue, first come first served, without holding a thread. A probe's time limit
    starts with the probe, so the wait does not count against it.

    Returns:
        ThreadPoolExecutor: The one executor of this process.
    """
    size = settings.pdf_probe_concurrency or min(max(usable_cpus(), _FEWEST), _MOST)
    logger.info("PDF probe threads", count=size)
    return ThreadPoolExecutor(max_workers=size, thread_name_prefix="pdf-probe")


def usable_cpus(cgroup_root: Path = _CGROUP_ROOT) -> int:
    """Count the CPUs this process may use at once.

    ``os.cpu_count()`` reports every CPU of the machine. A process can be held to
    fewer by its affinity (``taskset``, ``--cpuset-cpus``), and by the time quota
    of its control group (``cpus: '1.0'`` in Compose, a CPU limit in Kubernetes),
    which leaves the affinity as it was.

    Args:
        cgroup_root (Path): Where the control group files are.

    Returns:
        int: At least 1. A fraction of a CPU is rounded down.
    """
    if sys.platform == "linux":
        cpus = len(os.sched_getaffinity(0))
    else:
        cpus = os.cpu_count() or 1
    quota = _cpu_quota(cgroup_root)
    if quota is not None:
        cpus = min(cpus, int(quota))
    return max(cpus, 1)


def _cpu_quota(cgroup_root: Path) -> float | None:
    """Read the CPU time quota of the control group.

    Args:
        cgroup_root (Path): Where the control group files are.

    Returns:
        float | None: In CPUs, for example 1.5, or None if no quota can be read.
    """
    # #ASSUME: External Resources: the process is in the root of its own cgroup
    # namespace, as in Docker and Kubernetes. A quota set deeper in the host's
    # tree (a systemd service) is not seen.
    # #VERIFY: RAG_PROCESSOR_PDF_PROBE_CONCURRENCY overrides the count.
    try:
        try:
            quota, period = (cgroup_root / "cpu.max").read_text().split()
        except FileNotFoundError:
            quota = (cgroup_root / "cpu" / "cpu.cfs_quota_us").read_text()
            period = (cgroup_root / "cpu" / "cpu.cfs_period_us").read_text()
        # "max" (version 2) does not parse and -1 (version 1) is below zero.
        cpus = int(quota) / int(period)
    except (OSError, ValueError, ZeroDivisionError):
        return None
    return cpus if cpus > 0 else None
