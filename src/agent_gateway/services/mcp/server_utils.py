"""Small helpers shared by server.py and server_memory.py."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeAlias, TypeVar

from mcp.types import TextContent

ToolHandler: TypeAlias = Callable[[dict[str, Any]], Awaitable[list[TextContent]]]
_T = TypeVar("_T")


HANDLERS: dict[str, ToolHandler] = {}


def register(name: str) -> Callable[[ToolHandler], ToolHandler]:
    def decorator(func: ToolHandler) -> ToolHandler:
        HANDLERS[name] = func
        return func

    return decorator


def dumps(obj: Any) -> str:
    """Unified outlet for tool output: keep CJK as UTF-8 instead of \\uXXXX escapes."""
    return json.dumps(obj, ensure_ascii=False)


def int_arg(arguments: Mapping[str, Any], key: str, default: int) -> int:
    """Read an integer argument; missing/None/non-integer all fall back to default.

    An explicit `null` must not reach slicing (`found[:None]` means no truncation).
    """
    try:
        return int(arguments.get(key, default))
    except (TypeError, ValueError):
        return default


async def run_with_timeout(
    fn: Callable[..., _T], *args: Any, timeout: float, **kwargs: Any
) -> tuple[_T | None, bool]:
    """Run a blocking call off the loop; return `(result, timed_out)`.

    The worker thread cannot be cancelled: the deadline only stops the wait, so
    a long rebuild keeps running and its late result is discarded.
    """
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(fn, *args, **kwargs), timeout=timeout
        )
        return result, False
    except asyncio.TimeoutError:
        return None, True
