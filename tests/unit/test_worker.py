"""Tests for the worker entrypoint."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rag_processor.core.exceptions import ConfigurationError
from rag_processor.queue import worker


def test_runs_all_queues_by_priority() -> None:
    with (
        patch.object(worker, "Worker") as worker_class,
        patch.object(worker, "setup_logging") as setup,
    ):
        worker.main(["--burst"])

    assert worker_class.call_args.args[0] == ["high", "default", "low"]
    worker_class.return_value.work.assert_called_once_with(
        burst=True, with_scheduler=True
    )
    setup.assert_called_once()


def test_does_not_start_with_a_broken_config() -> None:
    with (
        patch.object(worker, "Worker") as worker_class,
        patch.object(worker, "setup_logging"),
        patch.object(
            worker, "get_pipeline_config", side_effect=ConfigurationError("broken")
        ),
        pytest.raises(ConfigurationError),
    ):
        worker.main([])

    worker_class.assert_not_called()


def test_killed_job_is_failed_at_once() -> None:
    with patch.object(worker, "fail_lost_job") as fail:
        worker.on_work_horse_killed(SimpleNamespace(args=("job-1",)), 1, 9, None)

    fail.assert_called_once_with("job-1")
