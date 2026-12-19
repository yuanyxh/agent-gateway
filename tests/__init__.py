"""Isolate test state from the developer's live cache, graph and vector store.

`GATEWAY_HOME` and `QDRANT_PATH` are always redirected to throwaway roots;
only the dedicated `AGENT_GATEWAY_TEST_*` switches may point them elsewhere.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Import the working tree, not the wheel installed in .venv.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

_CACHE = os.environ.get("AGENT_GATEWAY_TEST_CACHE")
if _CACHE:
    os.environ["GATEWAY_CACHE"] = _CACHE
else:
    _CACHE = tempfile.mkdtemp(prefix="agent-gateway-tests-")
    os.environ["GATEWAY_CACHE"] = _CACHE
    atexit.register(shutil.rmtree, _CACHE, True)

_DEDICATED_HOME = os.environ.get("AGENT_GATEWAY_TEST_HOME")
if _DEDICATED_HOME:
    _DATA_ROOT = str(Path(_DEDICATED_HOME).expanduser())
else:
    _DATA_ROOT = tempfile.mkdtemp(prefix="agent-gateway-tests-home-")
    atexit.register(shutil.rmtree, _DATA_ROOT, True)
os.environ["GATEWAY_HOME"] = _DATA_ROOT
os.environ["QDRANT_PATH"] = os.environ.get("AGENT_GATEWAY_TEST_QDRANT_PATH") or str(
    Path(_DATA_ROOT) / "qdrant"
)
