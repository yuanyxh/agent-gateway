"""Protocol text extraction utilities for token_proxy.

Reads the `system` field and message `content` as plain text under both the
Anthropic and OpenAI protocols. Rule injection (proxy_rule_injection.py) and tool
output extraction (proxy_usage.py) both reuse this module, avoiding deriving
"how to read these two fields" at each of the two call sites.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

API_ANTHROPIC = "anthropic"
API_OPENAI = "openai"
API_RESPONSES = "responses"


def system_to_text(system: object) -> str:
    """Anthropic system (string or array of text blocks) → plain text.

    This function is the **single authoritative implementation** of "how to read
    the system field" — the rule injection in `proxy_rule_injection.py` must reuse it,
    avoiding deriving the same fact twice.
    """
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n".join(
            b.get("text", "")
            for b in system
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def content_text(content: object, *, separator: str = "\n") -> str | None:
    """tool_result / tool message content → plain text; None when no text blocks exist."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict)
            and b.get("type") in ("text", "input_text", "output_text")
        ]
        return separator.join(parts) if parts else None
    return None


def set_content_text(container: dict[str, Any], text: str) -> None:
    """Replace the text in place while preserving the container shell and pairing fields."""
    if isinstance(container.get("content"), str):
        container["content"] = text
    else:
        container["content"] = [{"type": "text", "text": text}]


def tool_output_text(container: dict[str, Any], *, separator: str = "\n") -> str | None:
    """Tool result text: `content` (anthropic/openai) or `output` (responses)."""
    if "output" in container and "content" not in container:
        return content_text(container.get("output"), separator=separator)
    return content_text(container.get("content"), separator=separator)


def has_non_text_tool_output(container: dict[str, Any]) -> bool:
    """True when a tool result carries parts that are not plain text (image, document, ...)."""
    value = (
        container.get("output")
        if "output" in container and "content" not in container
        else container.get("content")
    )
    if isinstance(value, list):
        return any(
            isinstance(b, dict)
            and b.get("type") not in ("text", "input_text", "output_text")
            for b in value
        )
    return False


def set_tool_output_text(container: dict[str, Any], text: str) -> None:
    """Replace tool result text in place, preserving pairing fields and output shape."""
    if "output" in container and "content" not in container:
        if isinstance(container.get("output"), str):
            container["output"] = text
        else:
            container["output"] = [{"type": "input_text", "text": text}]
        return
    set_content_text(container, text)


def parse_client_json(
    raw: str,
    *,
    invalid_event: str,
    warn: Callable[[str], None],
) -> tuple[bool, object]:
    try:
        return True, json.loads(raw)
    except json.JSONDecodeError:
        warn(
            json.dumps(
                {
                    "msg": invalid_event,
                    "effect": "fall back to built-in defaults",
                }
            )
        )
        return False, None


def _result_text(content: object) -> str:
    """tool_result / tool message content → plain text (str or array of blocks)."""
    return content_text(content, separator=" ") or ""
