"""What the service's dependency extras may contain."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]


def test_the_api_extra_installs_no_database_libraries() -> None:
    # The service has no database. These would only add to the image and to the
    # advisories that have to be followed.
    with (ROOT / "pyproject.toml").open("rb") as handle:
        api = tomllib.load(handle)["project"]["optional-dependencies"]["api"]

    names = {canonicalize_name(Requirement(entry).name) for entry in api}

    assert names.isdisjoint({"sqlalchemy", "alembic"})
