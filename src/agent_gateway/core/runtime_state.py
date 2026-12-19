"""Process-local runtime handles shared across service layers.

Hot memory is initialized lazily and the cold Qdrant client may be disabled on a
dimension mismatch; both live here so domain modules never import the MCP server.
"""

from __future__ import annotations

_hot_memory = None
_qdrant = None


def get_hot_memory():
    return _hot_memory


def set_hot_memory(value) -> None:
    global _hot_memory
    _hot_memory = value


def get_qdrant():
    return _qdrant


def set_qdrant(value) -> None:
    global _qdrant
    _qdrant = value
