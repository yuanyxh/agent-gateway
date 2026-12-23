"""Shared JSON-RPC client helpers for gateway maintenance scripts."""

from __future__ import annotations

import json
import time
import urllib.request
from itertools import count
from typing import Any

_COUNTER = count(1)


def jsonrpc_payload(raw: str) -> dict[str, Any]:
    """The JSON-RPC response, from a plain body or from an SSE event stream."""
    if not raw.lstrip().startswith("event:") and "\ndata:" not in raw:
        parsed: dict[str, Any] = json.loads(raw)
        return parsed
    for event in reversed(raw.split("\n\n")):
        lines = [line[5:] for line in event.splitlines() if line.startswith("data:")]
        if not lines:
            continue
        try:
            candidate = json.loads("\n".join(lines))
        except ValueError:
            continue
        if isinstance(candidate, dict) and (
            "result" in candidate or "error" in candidate
        ):
            return candidate
    raise ValueError(f"No JSON-RPC response in: {raw[:200]!r}")


def _request(
    endpoint: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    timeout: float,
    request_id: int,
) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return jsonrpc_payload(response.read().decode())


def call_tool(
    endpoint: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    timeout: float = 60,
    retries: int = 0,
    retry_delay: float = 2.0,
    raise_on_error: bool = True,
    error_chars: int = 200,
    request_id: int | None = None,
) -> dict[str, Any]:
    rid = request_id if request_id is not None else next(_COUNTER)
    for attempt in range(retries + 1):
        try:
            payload = _request(
                endpoint, tool, arguments, timeout=timeout, request_id=rid
            )
            result = payload.get("result") or {}
            content = result.get("content") or [{}]
            text: str = content[0].get("text", "")
            if raise_on_error and result.get("isError"):
                raise RuntimeError(text[:error_chars])
            parsed: dict[str, Any] = json.loads(text)
            return parsed
        except Exception:
            if attempt >= retries:
                raise
            time.sleep(retry_delay)
    return {}
