"""Small shared argument helpers and MCP handler typing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeAlias, TypeVar

from mcp.types import TextContent

ToolHandler: TypeAlias = Callable[[dict[str, Any]], Awaitable[list[TextContent]]]
_T = TypeVar("_T")


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def int_arg(arguments: Mapping[str, Any], key: str, default: int) -> int:
    try:
        return int(arguments.get(key, default))
    except (TypeError, ValueError):
        return default


async def run_with_timeout(
    fn: Callable[..., _T], *args: Any, timeout: float, **kwargs: Any
) -> tuple[_T | None, bool]:
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(fn, *args, **kwargs), timeout=timeout
        )
        return result, False
    except asyncio.TimeoutError:
        return None, True
