"""Process-local runtime handles shared across service layers.

Hot memory is initialized lazily and the cold Qdrant client may be disabled on a
dimension mismatch; both live here so domain modules never import the MCP server.
"""

from __future__ import annotations

from typing import Any

_hot_memory: Any = None
_qdrant: Any = None


def get_hot_memory() -> Any:
    return _hot_memory


def set_hot_memory(value: Any) -> None:
    global _hot_memory
    _hot_memory = value


def get_qdrant() -> Any:
    return _qdrant


def set_qdrant(value: Any) -> None:
    global _qdrant
    _qdrant = value
