"""Compatibility facade for shared MCP handler helpers."""

from __future__ import annotations

from collections.abc import Callable

from agent_gateway.services.protocol.args import (
    ToolHandler,
    dumps,
    int_arg,
    run_with_timeout,
)

HANDLERS: dict[str, ToolHandler] = {}


def register(name: str) -> Callable[[ToolHandler], ToolHandler]:
    def decorator(func: ToolHandler) -> ToolHandler:
        HANDLERS[name] = func
        return func

    return decorator


__all__ = [
    "HANDLERS",
    "ToolHandler",
    "dumps",
    "int_arg",
    "register",
    "run_with_timeout",
]
