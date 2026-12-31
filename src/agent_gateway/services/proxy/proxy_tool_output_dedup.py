"""De-duplication of repeated tool_result content in inbound requests.

When identical output is returned repeatedly within one session, this module
replaces the second copy onward with a short note, keeping the first (the model
can still read the full content above).

The criterion is **byte-identical content**, not the tool name. A skill reload
and two identical `ls` calls are both collapsed; the proxy cannot see which tool
produced the text.

Placed at the proxy layer rather than the MCP server layer: the server has no
view of session history and can only track "already returned" via in-process
state; with multiple sessions sharing it, session A's load state leaks to B (B
receives "already loaded" while the content above is missing → silent failure,
among the hardest to troubleshoot).
"""

from __future__ import annotations

from typing import Any

from agent_gateway.core.l10n import t
from agent_gateway.services.proxy.proxy_normalize import (
    has_non_text_tool_output,
    set_tool_output_text,
    tool_output_text,
)

API_OPENAI = "openai"
API_RESPONSES = "responses"

#: Placeholder when the first occurrence carries no id, avoiding a dangling "tool result"
UNKNOWN_REF = "?"


def note_for(ref: str, lang: str) -> str:
    """Render the short note, pointing at the first occurrence's tool output id."""
    return t("proxy.dedup.note", lang=lang, tool_id=ref or UNKNOWN_REF)


def _dedup_anthropic(messages: list[dict[str, Any]], lang: str) -> int:
    first_id: dict[str, str] = {}
    replaced = 0
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            text = tool_output_text(block, separator="\n")
            if text is None or not text.strip():
                continue
            if text in first_id:
                set_tool_output_text(block, note_for(first_id[text], lang))
                replaced += 1
            else:
                first_id[text] = block.get("tool_use_id", "")
    return replaced


def _dedup_openai(messages: list[dict[str, Any]], lang: str) -> int:
    first_id: dict[str, str] = {}
    replaced = 0
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if content in first_id:
            msg["content"] = note_for(first_id[content], lang)
            replaced += 1
        else:
            first_id[content] = msg.get("tool_call_id", "")
    return replaced


def _dedup_responses(items: list[object], lang: str) -> int:
    first_id: dict[str, str] = {}
    replaced = 0
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            continue
        if has_non_text_tool_output(item):
            continue
        text = tool_output_text(item, separator="\n")
        if text is None or not text.strip():
            continue
        if text in first_id:
            set_tool_output_text(item, note_for(first_id[text], lang))
            replaced += 1
        else:
            first_id[text] = str(item.get("call_id") or "")
    return replaced


def dedup_tool_results(body: dict[str, Any], api_format: str, lang: str) -> int:
    """De-duplicate repeated tool_result text in place, returning the number of
    entries replaced.

    Only the **first** occurrence of each text is kept — the model can still read
    the full content above.
    """
    if api_format == API_RESPONSES:
        items = body.get("input")
        return _dedup_responses(items, lang) if isinstance(items, list) else 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    if api_format == API_OPENAI:
        return _dedup_openai(messages, lang)
    return _dedup_anthropic(messages, lang)
