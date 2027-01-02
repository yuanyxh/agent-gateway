"""Request-scoped trace id shared by the proxy and MCP layers."""

from __future__ import annotations

import contextvars
from contextvars import Token
from typing import Any

from agent_gateway.core import conventions

_current: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="")
_expand_breakdown: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("expand_breakdown", default=None)
)


def set_expand_breakdown(values: dict[str, Any]) -> None:
    _expand_breakdown.set(values)


def get_expand_breakdown() -> dict[str, Any]:
    return dict(_expand_breakdown.get() or {})


def new_id() -> str:
    return conventions.new_trace_id()


def bind(trace_id: str) -> Token[str]:
    return _current.set(trace_id)


def reset(token: Token[str]) -> None:
    _current.reset(token)


def current() -> str:
    return _current.get()
