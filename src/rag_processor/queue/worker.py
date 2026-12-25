"""Worker process: `python -m rag_processor.queue.worker`.

Use this instead of `rq worker`. It applies the application's logging settings,
refuses to start with a broken pipeline configuration, and reports a job at once
when its process is killed.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from rq import Worker

from rag_processor.core.config import settings
from rag_processor.core.pipeline_config import get_pipeline_config
from rag_processor.core.redis import get_redis_client
from rag_processor.queue.client import QUEUE_DEFAULT, QUEUE_HIGH, QUEUE_LOW
from rag_processor.queue.jobs import fail_lost_job
from rag_processor.utils.logging import get_logger, setup_logging

if TYPE_CHECKING:
    from resource import struct_rusage

    from rq.job import Job as RQJob

logger = get_logger(__name__)


def on_work_horse_killed(
    rq_job: RQJob, _pid: int, _status: int, _usage: struct_rusage | None
) -> None:
    """Mark a job failed when the process that ran it was killed.

    RQ calls this in the surviving parent process, for example after the kernel
    killed the child for using too much memory. RQ's own failure callbacks do not
    run in that case.

    Args:
        rq_job (RQJob): The RQ job. Its first argument is our job ID.
        _pid (int): Process ID of the child, unused.
        _status (int): Exit status of the child, unused.
        _usage (struct_rusage | None): Resource usage of the child, unused.
    """
    fail_lost_job(str(rq_job.args[0]))


def main(argv: list[str] | None = None) -> None:
    """Run the worker until it is stopped.

    Args:
        argv (list[str] | None): Command line arguments. Defaults to `sys.argv`.
    """
    parser = argparse.ArgumentParser(description="Process uploaded files.")
    parser.add_argument(
        "--burst", action="store_true", help="exit once the queues are empty"
    )
    args = parser.parse_args(argv)

    setup_logging(
        level=settings.log_level,
        json_logs=settings.json_logs,
        include_timestamp=settings.include_timestamp,
    )
    for pipeline, config in get_pipeline_config().pipelines.items():
        if not config.url:
            logger.warning(
                "Pipeline has no URL; its jobs will fail",
                pipeline=pipeline.value,
                service=config.name,
            )

    worker = Worker(
        [QUEUE_HIGH, QUEUE_DEFAULT, QUEUE_LOW],
        # RQ stores pickled bytes, so responses must not be decoded.
        connection=get_redis_client(decode_responses=False),
        work_horse_killed_handler=on_work_horse_killed,
    )
    worker.work(burst=args.burst, with_scheduler=True)


if __name__ == "__main__":
    main()
