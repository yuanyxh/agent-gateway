"""Redirect direct `python tests/test_x.py` runs through the test isolation."""

from __future__ import annotations

import sys
from pathlib import Path


def _is_direct_test_entry() -> bool:
    if not sys.argv or not sys.argv[0] or sys.argv[0] == "-c":
        return False
    path = Path(sys.argv[0])
    return path.name.startswith("test_") and "tests" in path.parts


if _is_direct_test_entry():
    _ROOT = Path(__file__).resolve().parents[1]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    import tests  # noqa: F401
