"""Request-scoped trace id shared by the proxy and MCP layers."""

from __future__ import annotations

import contextvars
from contextvars import Token

from agent_gateway.core import conventions

_current: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="")


def new_id() -> str:
    return conventions.new_trace_id()


def bind(trace_id: str) -> Token[str]:
    return _current.set(trace_id)


def reset(token: Token[str]) -> None:
    _current.reset(token)


def current() -> str:
    return _current.get()
