"""The generated sample files are the same bytes every time."""

from __future__ import annotations

import time

import pytest

from tests.unit import file_samples as samples


def test_zip_samples_do_not_depend_on_the_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bytes end up in test ids.

    pytest-xdist refuses to run when its workers collect different ids, which a
    time stamp inside the archive causes.
    """
    monkeypatch.setattr(time, "time", lambda: 1_700_000_000.0)
    first = samples.zip_of("a", "b")
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)

    assert samples.zip_of("a", "b") == first
