"""Request/response context and tool-output extraction."""

from __future__ import annotations

from agent_gateway.core.observability import Event
import hashlib
import json
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.proxy.proxy_normalize import _result_text as result_text
from agent_gateway.services.proxy.protocols import FINISH_REASON_MAP, get_protocol
from agent_gateway.services.proxy.proxy_rule_injection import strip_injected_rules


from agent_gateway.services.proxy.usage_constants import (
    ACTUAL_USER_INPUT_MAX_CHARS,
    ACTUAL_USER_INPUT_MESSAGE_CHARS,
    INPUT_PREVIEW_MAX_CHARS,
    INPUT_PREVIEW_MESSAGE_CHARS,
    PREVIEW_TRUNCATION_ELLIPSIS,
    client_text,
    logger,
)
from agent_gateway.services.proxy.usage_resolver import strip_client_tags


def _extract_user_text(content: object, context: TenantContext | None = None) -> str:
    """Extract plain text from message content, skipping registered tags."""
    if content is None:
        return ""
    if isinstance(content, list):
        text_parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict)
            and b.get("type") in ("text", "input_text", "output_text")
        ]
        content = " ".join(text_parts) if text_parts else ""
    content_str = strip_injected_rules(str(content))
    return strip_client_tags(content_str, context).strip()


#: The threshold (chars) for a "large user message" that misses the registered text. A user
#: message exceeding this length that is neither a continuation prompt nor a summary prefix
#: most likely comes from **unregistered** client-injected content. Register a sample so the
#: new client's text can be added to the gateway YAML `server.proxy.clientText` — otherwise it only
#: silently pollutes actual_user_input and the session identifier anchor (both are inputs to
#: downstream statistics and routing decisions).
UNREGISTERED_BLOB_MIN_CHARS = 2000


_OBSERVED_BLOBS: set[str] = set()
_OBSERVED_BLOB_LOG_LIMIT = 20


def _observe_unregistered_blob(content_str: str) -> None:
    if len(content_str) < UNREGISTERED_BLOB_MIN_CHARS:
        return
    # The same unregistered text repeats every turn: log each distinct head once, cap the total.
    sample = content_str[:80]
    if sample in _OBSERVED_BLOBS or len(_OBSERVED_BLOBS) >= _OBSERVED_BLOB_LOG_LIMIT:
        return
    _OBSERVED_BLOBS.add(sample)
    logger.info(
        json.dumps(
            {
                "msg": Event.CLIENT_TEXT_MISS,
                "length": len(content_str),
                "sample": sample,
            }
        )
    )


#: Truncation cap for the session identifier's system prefix (same order of magnitude as
#: proxy_normalize.SYSTEM_PREFIX_LIMIT). The cost of recomputing SHA256 per request for a
#: long system grows with the session; truncation does not affect the discriminating power
#: of "grouping the same kind of agent".
SESSION_SYSTEM_LIMIT = 4096

#: Truncation cap for the session identifier's first user instruction. The first instruction
#: is the task anchor; later feedback/confirmation turns do not affect it.
SESSION_FIRST_USER_LIMIT = 2048


def _responses_content_blocks(content: object) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, str):
            blocks.append({"type": "text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in ("input_text", "output_text", "text"):
            blocks.append({"type": "text", "text": str(block.get("text") or "")})
        elif btype == "refusal":
            blocks.append({"type": "text", "text": str(block.get("refusal") or "")})
    return blocks


def _responses_output_text(output: object) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        output = [output]
    if isinstance(output, list):
        return "\n".join(
            block["text"]
            for block in _responses_content_blocks(output)
            if isinstance(block.get("text"), str)
        )
    return ""


def _responses_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    raw = body.get("input")
    if isinstance(raw, str):
        return [{"role": "user", "content": [{"type": "text", "text": raw}]}]
    if not isinstance(raw, list):
        return []
    messages: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            messages.append(
                {"role": "user", "content": [{"type": "text", "text": item}]}
            )
            continue
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "")
        if itype == "function_call":
            block = {
                "type": "tool_use",
                "id": str(item.get("call_id") or item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "input": {},
            }
            if messages and messages[-1]["role"] == "assistant":
                messages[-1]["content"].append(block)
            else:
                messages.append({"role": "assistant", "content": [block]})
            continue
        if itype == "function_call_output":
            block = {
                "type": "tool_result",
                "tool_use_id": str(item.get("call_id") or ""),
                "content": _responses_output_text(item.get("output")),
            }
            last = messages[-1] if messages else None
            if (
                last is not None
                and last.get("role") == "user"
                and isinstance(last.get("content"), list)
                and last["content"]
                and all(
                    isinstance(b, dict) and b.get("type") == "tool_result"
                    for b in last["content"]
                )
            ):
                last["content"].append(block)
            else:
                messages.append({"role": "user", "content": [block]})
            continue
        if itype == "reasoning":
            continue
        role = str(item.get("role") or "user")
        blocks = _responses_content_blocks(item.get("content"))
        if role in ("system", "developer"):
            messages.append({"role": "system", "content": blocks})
        elif role == "assistant":
            messages.append({"role": "assistant", "content": blocks})
        else:
            messages.append({"role": "user", "content": blocks})
    return messages


def _request_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    messages = body.get("messages")
    if isinstance(messages, list):
        return messages
    if "input" in body:
        return _responses_messages(body)
    return []


def compute_session_key(
    body: dict[str, Any], *, context: TenantContext | None = None
) -> str:
    """Request body → session identifier (first 12 hex chars of SHA256)."""
    client = client_text(context)
    parts: list[str] = []

    # system: **both protocols must be read**, not just the top-level field.
    # Anthropic's system is a top-level field (string or an array of text blocks);
    # OpenAI has no such field, its system is a message with role="system" in
    # messages[0]. Reading only the top level makes the system of an OpenAI request
    # always empty — session keys of different agents (the main/sub agent's system
    # differs) degenerate into the same one, and aggregate analysis is directly distorted.
    messages = _request_messages(body)
    system = body.get("system", "") or body.get("instructions", "")
    if not system:
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
                system = msg.get("content", "")
                break
    if isinstance(system, list):
        system = "\n".join(
            b.get("text", "")
            for b in system
            if isinstance(b, dict)
            and b.get("type") in ("text", "input_text", "output_text")
        )
    if system:
        parts.append(str(system)[:SESSION_SYSTEM_LIMIT])

    # tools: sort by name to eliminate client sort differences
    tool_names = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function")
        if isinstance(fn, dict):
            tool_names.append(fn.get("name", ""))
        else:
            tool_names.append(t.get("name", ""))
    parts.append("\x01".join(sorted(n for n in tool_names if n)))

    # first_user: skip the continuation prompt (its body is the previous turn's summary, not a user instruction)
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        text = _extract_user_text(msg.get("content", ""), context)
        if text.startswith(client.continuation_prefixes):
            continue
        if text:
            parts.append(text[:SESSION_FIRST_USER_LIMIT])
            break

    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8", errors="replace"))
        h.update(b"\x00")
    return h.hexdigest()[:12]


def _join_bounded(parts: list[str], max_chars: int) -> str:
    """Join per-message previews and cap the total, appending an ellipsis."""
    joined = " | ".join(parts)
    if len(joined) <= max_chars:
        return joined
    keep = max(0, max_chars - len(PREVIEW_TRUNCATION_ELLIPSIS))
    return joined[:keep] + PREVIEW_TRUNCATION_ELLIPSIS


def extract_request_context(
    body: dict[str, Any], *, context: TenantContext | None = None
) -> dict[str, Any]:
    """Extract context information from the Claude Code request body."""
    client = client_text(context)
    ctx: dict[str, Any] = {
        "request_type": "conversation",
        "context_summary": "",
        "input_preview": "",
        "actual_user_input": "",
        "input_message_count": 0,
        "has_tool_result": 0,
    }

    messages = _request_messages(body)
    ctx["input_message_count"] = len(messages)

    last_msg = messages[-1] if messages else {}
    has_tool_result = False
    if isinstance(last_msg, dict):
        if last_msg.get("role") == "tool":
            has_tool_result = True
        elif isinstance(last_msg.get("content"), list):
            has_tool_result = any(
                isinstance(block, dict) and block.get("type") == "tool_result"
                for block in last_msg["content"]
            )
    if has_tool_result:
        ctx["has_tool_result"] = 1
        ctx["request_type"] = "tool_result"
    elif body.get("tools"):
        ctx["request_type"] = "tool_use"

    # Extract the last user message as context_summary
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content_str = _extract_user_text(msg.get("content", ""), context)
            ctx["context_summary"] = content_str[:100]
            break

    # input_preview: concatenate the first 200 chars of all user messages.
    user_texts = []
    for msg in messages:
        if msg.get("role") == "user":
            content_str = _extract_user_text(msg.get("content", ""), context)
            if content_str.startswith(client.continuation_prefixes):
                continue
            if content_str.strip().startswith(client.summary_prefixes):
                continue
            _observe_unregistered_blob(content_str)
            if content_str.strip():
                user_texts.append(content_str[:INPUT_PREVIEW_MESSAGE_CHARS])
    ctx["input_preview"] = _join_bounded(user_texts, INPUT_PREVIEW_MAX_CHARS)

    actual_parts = []
    for msg in messages:
        if msg.get("role") == "user":
            content_str = _extract_user_text(msg.get("content", ""), context)
            if content_str.startswith(client.continuation_prefixes):
                continue
            if content_str.strip().startswith(client.summary_prefixes):
                continue
            _observe_unregistered_blob(content_str)
            if content_str.strip():
                actual_parts.append(content_str[:ACTUAL_USER_INPUT_MESSAGE_CHARS])
    ctx["actual_user_input"] = (
        _join_bounded(actual_parts, ACTUAL_USER_INPUT_MAX_CHARS) if actual_parts else ""
    )

    return ctx


def extract_response_context(usage_data: dict[str, Any]) -> dict[str, Any]:
    """Extract response context from the usage data."""
    stop_reason = (
        usage_data.get("stop_reason")
        or (usage_data.get("delta") or {}).get("stop_reason")
        or ""
    )
    if not stop_reason:
        choices = usage_data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            finish = choices[0].get("finish_reason")
            if isinstance(finish, str) and finish:
                stop_reason = FINISH_REASON_MAP.get(finish, finish)
    if not stop_reason and usage_data.get("object") == "response":
        status = str(usage_data.get("status") or "")
        if status in ("failed", "cancelled"):
            stop_reason = "error"
        elif status == "incomplete":
            details = usage_data.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else ""
            stop_reason = (
                "max_tokens"
                if reason == "max_output_tokens"
                else "content_filter"
                if reason == "content_filter"
                else "end_turn"
            )
        else:
            output = usage_data.get("output")
            has_tool = isinstance(output, list) and any(
                isinstance(item, dict) and item.get("type") == "function_call"
                for item in output
            )
            stop_reason = "tool_use" if has_tool else "end_turn"
    # Only error and empty responses count as invalid; max_tokens/end_turn/stop_sequence are all normal
    response_valid = 0 if stop_reason == "error" else 1

    # Extract error information
    error_message = ""
    if stop_reason == "error":
        error_data = usage_data.get("error", {})
        if isinstance(error_data, dict):
            error_message = error_data.get("message", str(error_data))
        elif isinstance(error_data, str):
            error_message = error_data
    elif usage_data.get("error"):
        error_data = usage_data.get("error", {})
        if isinstance(error_data, dict):
            error_message = error_data.get("message", str(error_data))
        elif isinstance(error_data, str):
            error_message = error_data

    return {
        "output_type": "text",
        "stop_reason": stop_reason,
        "response_valid": response_valid,
        "error_message": error_message,
    }


def extract_response_tool_names(
    body: dict[str, Any], api_format: str = "anthropic"
) -> list[str]:
    """Return every tool name invoked by one non-streaming response, in order."""
    return get_protocol(api_format).response_tool_names(body)


def extract_tool_outputs(
    body: dict[str, Any], api_format: str = "anthropic"
) -> list[dict[str, Any]]:
    """Extract all tool outputs of the latest round of tool_result from the request body.

    Only the most recent round of tool_result is extracted — historical tool_result were
    already recorded in earlier requests; each request carries the full message history but
    old tool_result are not recorded again.

    The output text is extracted with `proxy_normalize._result_text` (the authoritative
    implementation for tool return content) and is **not cleaned at all** — this is the data
    source for shape analysis, and stripping injected rules or removing client tags would
    distort content like "the file happens to contain `<system-reminder>`". Rule injection
    only affects the last real user message and never lands on tool_result blocks, so no
    stripping is needed here anyway. ``output_text_raw`` is therefore empty; it is reserved
    for a filtering path that would change ``output_text``.

    Returns a list; each item contains: tool_name, tool_call_id, output_text,
    output_text_raw, output_size, output_lines, is_error.
    """
    messages = _request_messages(body)
    if not messages:
        return []

    tool_results: list[dict[str, Any]] = []

    if api_format == "openai":
        # OpenAI: role="tool" is a standalone message; search backwards for consecutive tool messages
        for msg in reversed(messages):
            if msg.get("role") != "tool":
                break
            text = result_text(msg.get("content", ""))
            tool_results.append(
                {
                    "tool_name": _resolve_openai_tool_name(messages, msg),
                    "tool_call_id": msg.get("tool_call_id", ""),
                    "output_text": text,
                    "output_text_raw": "",
                    "output_size": len(text.encode("utf-8")),
                    "output_lines": text.count("\n") + 1 if text else 0,
                    "is_error": None,  # OpenAI has no is_error field
                }
            )
        tool_results.reverse()  # restore chronological order
    else:
        # Anthropic: a role=user message contains content blocks with type=="tool_result"
        # search backwards for the last user message containing tool_result
        for msg in reversed(messages):
            if msg.get("role") != "user":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            blocks = [
                b
                for b in content
                if isinstance(b, dict) and b.get("type") == "tool_result"
            ]
            if not blocks:
                continue
            # look up the paired tool_use to get the tool name
            tool_names = _resolve_tool_names(messages, blocks)
            for b in blocks:
                text = result_text(b.get("content", ""))
                is_err = b.get("is_error")
                tool_results.append(
                    {
                        "tool_name": tool_names.get(b.get("tool_use_id", ""), ""),
                        "tool_call_id": b.get("tool_use_id", ""),
                        "output_text": text,
                        "output_text_raw": "",
                        "output_size": len(text.encode("utf-8")),
                        "output_lines": text.count("\n") + 1 if text else 0,
                        # Anthropic protocol omits is_error for successful tool results.
                        "is_error": 1 if is_err is True else 0,
                    }
                )
            break  # only process the last user message containing tool_result

    return tool_results


def _resolve_openai_tool_name(
    messages: list[dict[str, Any]], tool_msg: dict[str, Any]
) -> str:
    """OpenAI tool message → paired tool_call function name.

    OpenAI role="tool" messages carry no tool name and require looking up the tool_calls
    in the assistant message by tool_call_id.
    """
    call_id = tool_msg.get("tool_call_id", "")
    if not call_id:
        return ""
    for msg in reversed(messages):
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id") == call_id:
                fn = tc.get("function") or {}
                return fn.get("name", "") if isinstance(fn, dict) else ""
    return ""


def _resolve_tool_names(
    messages: list[dict[str, Any]], tool_result_blocks: list[dict[str, Any]]
) -> dict[str, str]:
    """Look up the tool_use tool names paired with tool_result from the message history.

    Returns a {tool_use_id: tool_name} mapping.
    """
    needed_ids = {
        b.get("tool_use_id", "") for b in tool_result_blocks if b.get("tool_use_id")
    }
    if not needed_ids:
        return {}

    names: dict[str, str] = {}
    for msg in reversed(messages):
        if len(names) == len(needed_ids):
            break
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_use":
                continue
            bid = block.get("id", "")
            if bid in needed_ids and bid not in names:
                names[bid] = block.get("name", "")
    return names
