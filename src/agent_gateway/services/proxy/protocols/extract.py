"""Protocol-aware extraction helpers (SSE usage/output/tool names)."""

from __future__ import annotations

from typing import Any

from agent_gateway.services.proxy.protocols.base import get_protocol


def extract_usage_from_sse(
    sse_data: bytes, api_format: str = "anthropic"
) -> dict[str, Any] | None:
    return get_protocol(api_format).extract_sse_usage(sse_data)


def extract_output_from_sse(sse_data: bytes, api_format: str = "anthropic") -> str:
    return get_protocol(api_format).extract_output(sse_data)


def extract_tool_names_from_sse(
    sse_data: bytes, api_format: str = "anthropic"
) -> list[str]:
    return get_protocol(api_format).extract_sse_tool_names(sse_data)


def extract_tool_name_from_sse(sse_data: bytes, api_format: str = "anthropic") -> str:
    names = extract_tool_names_from_sse(sse_data, api_format=api_format)
    return names[0] if names else ""
