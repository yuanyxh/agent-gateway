"""Process-local runtime handles shared across service layers.

Hot memory is initialized lazily and the cold Qdrant client may be disabled on a
dimension mismatch. `bind_runtime_slots` scopes both handles to one runtime so a
multi-tenant worker never shares clients across tenants; unbound callers keep
the process-local slots used by single-tenant tests and CLI helpers.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any


@dataclass
class RuntimeSlots:
    hot: Any = None
    qdrant: Any = None


_BOUND: contextvars.ContextVar[RuntimeSlots | None] = contextvars.ContextVar(
    "agent_gateway_runtime_slots", default=None
)
_hot_memory: Any = None
_qdrant: Any = None


def _active() -> RuntimeSlots | None:
    return _BOUND.get()


@contextmanager
def bind_runtime_slots(slots: RuntimeSlots) -> Iterator[RuntimeSlots]:
    token = _BOUND.set(slots)
    try:
        yield slots
    finally:
        _BOUND.reset(token)


def get_hot_memory() -> Any:
    slots = _active()
    return slots.hot if slots is not None else _hot_memory


def set_hot_memory(value: Any) -> None:
    global _hot_memory
    slots = _active()
    if slots is not None:
        slots.hot = value
        return
    _hot_memory = value


def get_qdrant() -> Any:
    slots = _active()
    return slots.qdrant if slots is not None else _qdrant


def set_qdrant(value: Any) -> None:
    global _qdrant
    slots = _active()
    if slots is not None:
        slots.qdrant = value
        return
    _qdrant = value
