"""The routing measurement script, loaded for the tests that use it.

``scripts/`` is not a package, and the script's PDF builders are also what the
tests of the page decisions need.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "measure_routing.py"

_spec = importlib.util.spec_from_file_location("measure_routing_script", SCRIPT)
assert _spec is not None
assert _spec.loader is not None
measure = importlib.util.module_from_spec(_spec)
# dataclass looks the module up while the class is being created.
sys.modules[_spec.name] = measure
_spec.loader.exec_module(measure)
