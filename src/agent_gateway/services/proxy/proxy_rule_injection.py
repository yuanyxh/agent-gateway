"""Rule-block injection into user messages and its reverse stripping."""

from __future__ import annotations

import json
import os
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.tenant import TenantContext

SYSTEM_PROMPTS_FILE: str | None = None

logger = setup_logging("token_proxy", json_format=True)

#: Rule-injection block markers. Shared with the stripper (proxy_usage) so the
#: injector and stripper never diverge.
RULE_START_MARK = "--rule_start"
RULE_END_MARK = "--rule_end"

#: Retired progressive-strategy markers, stripped only for legacy history.
LEGACY_SHORT_RULE_START_MARK = "--short_rule_start"
LEGACY_SHORT_RULE_END_MARK = "--short_rule_end"

#: Pre-2026-10-29 triple-hyphen markers, stripped for the same reason.
LEGACY_RULE_START_MARK = "---rule_start"
LEGACY_RULE_END_MARK = "---rule_end"


def _strip_blocks(text: str, start: str, end: str) -> str:
    """Remove every `start`…`end` block; an unclosed block discards the remainder."""
    if not text or start not in text:
        return text
    out: list[str] = []
    rest = text
    while True:
        i = rest.find(start)
        if i < 0:
            out.append(rest)
            break
        out.append(rest[:i])
        j = rest.find(end, i + len(start))
        if j < 0:
            break
        rest = rest[j + len(end) :]
    return "".join(out)


def strip_injected_rules(text: str) -> str:
    """Strip injected rule blocks, keeping the rest of the user text."""
    text = _strip_blocks(text, LEGACY_SHORT_RULE_START_MARK, LEGACY_SHORT_RULE_END_MARK)
    text = _strip_blocks(text, LEGACY_RULE_START_MARK, LEGACY_RULE_END_MARK)
    return _strip_blocks(text, RULE_START_MARK, RULE_END_MARK).strip()


_sys_prompt_missing_paths: set[str] = set()
_sys_prompt_content: str | None = None
_sys_prompt_mtime: float = 0
_sys_prompt_path: str = ""


def _is_real_user_input(content: object) -> bool:
    """True when the message carries user text rather than only tool results."""
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return any(
            isinstance(block, dict)
            and block.get("type") in ("text", "input_text", "output_text")
            for block in content
        )
    return False


def _starts_with_rule_marker(text: str) -> bool:
    return text.lstrip().startswith(RULE_START_MARK)


def _contains_rule_block(content: object) -> bool:
    if isinstance(content, str):
        return _starts_with_rule_marker(content)
    if isinstance(content, list):
        return any(
            isinstance(block, dict)
            and block.get("type") in ("text", "input_text", "output_text")
            and isinstance(block.get("text"), str)
            and _starts_with_rule_marker(block["text"])
            for block in content
        )
    return False


def _insert_rule_block(
    msg: dict[str, Any], block: str, *, text_type: str = "text"
) -> None:
    """Insert the block before user text, never before a leading tool_result."""
    content = msg.get("content", "")
    if isinstance(content, str):
        msg["content"] = block + content
        return
    last_tool_result = -1
    for idx, item in enumerate(content):
        if isinstance(item, dict) and item.get("type") == "tool_result":
            last_tool_result = idx
    content.insert(last_tool_result + 1, {"type": text_type, "text": block})


def _inject_system_prompt_responses(items: list[object], rule_block: str) -> int:
    """Inject the same rule block into every real user item of a Responses `input`."""
    injected = 0
    for idx, item in enumerate(items):
        if isinstance(item, str):
            if not _contains_rule_block(item):
                items[idx] = rule_block + item
                injected += 1
            continue
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content", "")
        if not _is_real_user_input(content) or _contains_rule_block(content):
            continue
        _insert_rule_block(item, rule_block, text_type="input_text")
        injected += 1
    return injected


def _inject_system_prompt(
    body: dict[str, Any],
    context: TenantContext | None = None,
    *,
    api_format: str = "",
) -> tuple[bytes | None, int]:
    """Inject the full rule block into **every** real user input."""
    global _sys_prompt_content, _sys_prompt_mtime, _sys_prompt_path
    global _sys_prompt_missing_paths

    prompt_path = SYSTEM_PROMPTS_FILE or os.path.join(
        config.notes_dir(context), "MCP", "System_Prompts.md"
    )
    if prompt_path != _sys_prompt_path:
        _sys_prompt_content = None
        _sys_prompt_mtime = 0
        _sys_prompt_path = prompt_path
    try:
        current_mtime = os.path.getmtime(prompt_path)
    except OSError:
        _sys_prompt_content = None
        _sys_prompt_mtime = 0
        if prompt_path not in _sys_prompt_missing_paths:
            if len(_sys_prompt_missing_paths) >= 256:
                _sys_prompt_missing_paths.clear()
            _sys_prompt_missing_paths.add(prompt_path)
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.SYSTEM_PROMPT_READ_FAILED,
                        "error": f"not found: {prompt_path}",
                    }
                )
            )
        return None, 0
    _sys_prompt_missing_paths.discard(prompt_path)

    if current_mtime != _sys_prompt_mtime:
        try:
            with open(prompt_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            _sys_prompt_content = content if content else None
            _sys_prompt_mtime = current_mtime
            if _sys_prompt_content and RULE_END_MARK in _sys_prompt_content:
                logger.warning(
                    json.dumps(
                        {
                            "msg": Event.SYSTEM_PROMPT_CONTAINS_END_MARK,
                        }
                    )
                )
        except Exception as e:
            _sys_prompt_content = None
            if prompt_path not in _sys_prompt_missing_paths:
                if len(_sys_prompt_missing_paths) >= 256:
                    _sys_prompt_missing_paths.clear()
                _sys_prompt_missing_paths.add(prompt_path)
                logger.warning(
                    json.dumps(
                        {"msg": Event.SYSTEM_PROMPT_READ_FAILED, "error": str(e)}
                    )
                )
            return None, 0

    if _sys_prompt_content is None:
        return None, 0

    rule_block = f"{RULE_START_MARK}\n\n{_sys_prompt_content}\n{RULE_END_MARK}\n\n"
    input_items = body.get("input")
    responses_input = (api_format == "responses") or (
        not api_format and "input" in body
    )
    if responses_input and isinstance(input_items, str):
        injected = 0
        if not _contains_rule_block(input_items):
            body["input"] = rule_block + input_items
            injected = 1
        user_messages = 1
    elif responses_input and isinstance(input_items, list):
        injected = _inject_system_prompt_responses(input_items, rule_block)
        user_messages = sum(
            1
            for item in input_items
            if isinstance(item, str)
            or (isinstance(item, dict) and item.get("role") == "user")
        )
    else:
        messages = body.get("messages", [])
        injected = 0
        for msg in messages:
            if msg.get("role") != "user":
                continue
            content = msg.get("content", "")
            if not _is_real_user_input(content):
                continue
            if _contains_rule_block(content):
                continue
            _insert_rule_block(msg, rule_block)
            injected += 1
        user_messages = sum(
            1 for m in messages if isinstance(m, dict) and m.get("role") == "user"
        )

    if injected == 0:
        logger.warning(
            json.dumps(
                {
                    "msg": Event.RULE_INJECT_NO_TARGET,
                    "user_messages": user_messages,
                }
            )
        )

    return json.dumps(body).encode(), injected
