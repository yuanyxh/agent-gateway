"""Pytest entry: reuse the same unconditional isolation as unittest discovery."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tests  # noqa: E402,F401
