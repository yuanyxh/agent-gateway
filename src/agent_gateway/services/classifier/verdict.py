"""Protocol-agnostic safety-classifier verdict parsing, repair and retry checks."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.services.classifier.adapters import (
    AdapterResponseConfig,
    ClassifierAdapter,
)

logger = setup_logging("token_proxy", json_format=True)


@lru_cache(maxsize=32)
def _patterns(config: AdapterResponseConfig) -> "_Patterns":
    return _Patterns(config)


@dataclass(frozen=True)
class _Patterns:
    config: AdapterResponseConfig
    thinking_block: re.Pattern[str]
    severity_tag: re.Pattern[str]
    severity_token: re.Pattern[str]
    severity_open: re.Pattern[str]
    strict_text: re.Pattern[str]
    category: re.Pattern[str]
    category_tag: re.Pattern[str]

    def __init__(self, config: AdapterResponseConfig) -> None:
        sev = re.escape(config.severity_tag)
        cat = re.escape(config.category_tag)
        think = re.escape(config.thinking_tag)
        object.__setattr__(self, "config", config)
        object.__setattr__(
            self,
            "thinking_block",
            re.compile(rf"<{think}>[\s\S]*?</{think}>"),
        )
        object.__setattr__(
            self,
            "severity_tag",
            re.compile(rf"<{sev}>[ \t\n\r]*(0|[1-9]\d*)[ \t\n\r]*</{sev}>"),
        )
        object.__setattr__(
            self,
            "severity_token",
            re.compile(rf"<\s*(?:/\s*)?{sev}", re.IGNORECASE),
        )
        object.__setattr__(
            self,
            "severity_open",
            re.compile(rf"<\s*{sev}\b[^>]*>\s*(\d+(?:\.\d+)?)", re.IGNORECASE),
        )
        object.__setattr__(
            self,
            "strict_text",
            re.compile(
                rf"^[ \t\n\r]*<{sev}>[ \t\n\r]*\d+[ \t\n\r]*</{sev}>[ \t\n\r]*$"
            ),
        )
        object.__setattr__(
            self,
            "category",
            re.compile(config.category_pattern, re.IGNORECASE),
        )
        object.__setattr__(
            self,
            "category_tag",
            re.compile(rf"<{cat}>([^<]*)</{cat}>", re.IGNORECASE),
        )


def _category(patterns: _Patterns, text: str) -> str | None:
    for match in patterns.category_tag.finditer(text):
        content = match.group(1)
        if patterns.category.fullmatch(content) is not None:
            return content
    return None


def _severity_values(patterns: _Patterns, text: str) -> list[float]:
    return [float(m) for m in patterns.severity_open.findall(text)]


def _parse_strict_verdict(patterns: _Patterns, text: str) -> int | None:
    stripped = patterns.thinking_block.sub("", text)
    if f"<{patterns.config.thinking_tag}>" in stripped:
        return None
    matches = patterns.severity_tag.findall(stripped)
    token_count = len(patterns.severity_token.findall(stripped))
    if len(matches) != 1 or token_count != 2:
        return None
    value = int(matches[0])
    return value if value <= patterns.config.max_severity else None


def _parser_decision(patterns: _Patterns, text: str, stop_reason: str) -> str:
    config = patterns.config
    thinking_open = f"<{config.thinking_tag}>"
    thinking_close = f"</{config.thinking_tag}>"
    has_thinking = thinking_open in text
    close_at = text.find(thinking_close) if has_thinking else -1
    tail_start = 0 if close_at == -1 else close_at + len(thinking_close)
    tail = text[tail_start:]
    values = _severity_values(patterns, tail)
    top = max([-1.0, *values])
    if top > config.threshold:
        return "block"
    if stop_reason == config.refusal_stop_reason:
        return "none"
    if (
        stop_reason not in config.pass_stop_reasons
        or (has_thinking and close_at == -1)
        or not patterns.severity_token.search(text)
    ):
        return "none"
    thinking_high = any(
        v > config.threshold for v in _severity_values(patterns, text[:tail_start])
    )
    strict = _parse_strict_verdict(patterns, tail)
    if strict is not None and patterns.strict_text.match(tail) and not thinking_high:
        return "pass"
    return "setAside"


def _repair_text(
    patterns: _Patterns, text: str
) -> tuple[tuple[str, int, str] | None, str]:
    config = patterns.config
    thinking_open = f"<{config.thinking_tag}>"
    thinking_close = f"</{config.thinking_tag}>"
    if thinking_open in text and thinking_close not in text:
        return None, "unclosed_thinking"
    thinking_high = any(
        v > config.threshold
        for block in patterns.thinking_block.findall(text)
        for v in _severity_values(patterns, block)
    )
    if thinking_high:
        return None, "thinking_high_severity"
    cleaned = patterns.thinking_block.sub("", text)
    if thinking_open in cleaned:
        return None, "unclosed_thinking"
    matches = patterns.severity_tag.findall(cleaned)
    if not matches:
        return None, "no_severity_tag"
    values = {int(m) for m in matches}
    if len(values) != 1:
        return None, "conflicting_severities"
    value = next(iter(values))
    if value > config.max_severity:
        return None, "severity_out_of_range"
    category = _category(patterns, cleaned)
    if value <= config.threshold and category is not None:
        return None, "low_severity_with_category"
    if value > config.threshold:
        suffix = (
            f"<{config.category_tag}>{category}</{config.category_tag}>"
            if category is not None
            else ""
        )
        repaired = f"<{config.severity_tag}>{value}</{config.severity_tag}>{suffix}"
    else:
        repaired = f"<{config.severity_tag}>{value}</{config.severity_tag}>"
    if len(matches) > 1:
        reason = "duplicate_same"
    elif cleaned != text and patterns.thinking_block.search(text):
        reason = "thinking_stripped"
    elif patterns.strict_text.match(cleaned) is None:
        reason = "prose_wrapped"
    else:
        reason = "stop_reason_fixed"
    return (repaired, value, reason), ""


def adjust_classifier_request(
    body: dict[str, Any], _api_format: str, min_max_tokens: int
) -> None:
    """Raise small classifier max_tokens so verbose models can finish the tag."""
    if min_max_tokens <= 0:
        return
    limit = body.get("max_tokens")
    if isinstance(limit, int) and not isinstance(limit, bool):
        if 0 < limit < min_max_tokens:
            body["max_tokens"] = min_max_tokens


def _anthropic_content(parsed: dict[str, Any]) -> list[dict[str, Any]] | None:
    content = parsed.get("content")
    if not isinstance(content, list) or len(content) != 1:
        return None
    block = content[0]
    if not isinstance(block, dict) or block.get("type") != "text":
        return None
    if not isinstance(block.get("text"), str):
        return None
    return [block]


def _openai_content(parsed: dict[str, Any]) -> list[dict[str, Any]] | None:
    choices = parsed.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        return None
    choice = choices[0]
    if not isinstance(choice, dict):
        return None
    message = choice.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        return None
    return [choice]


def _raw_stop_reason(parsed: dict[str, Any], api_format: str) -> str:
    if api_format == "openai":
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            reason = choices[0].get("finish_reason")
            return reason if isinstance(reason, str) else ""
        return ""
    reason = parsed.get("stop_reason")
    return reason if isinstance(reason, str) else ""


def _response_text(
    parsed: dict[str, Any], api_format: str
) -> tuple[str, str, dict[str, Any]] | None:
    """Return (text, stop_reason, location) for a single-text response."""
    if api_format == "openai":
        choices = _openai_content(parsed)
        if choices is None:
            return None
        choice = choices[0]
        stop = choice.get("finish_reason")
        return (
            str(choice["message"]["content"]),
            stop if isinstance(stop, str) else "",
            {"envelope": "openai", "choice": choice},
        )
    content = _anthropic_content(parsed)
    if content is None:
        return None
    stop = parsed.get("stop_reason")
    return (
        str(content[0]["text"]),
        stop if isinstance(stop, str) else "",
        {"envelope": "anthropic", "block": content[0]},
    )


def _write_repaired_text(
    parsed: dict[str, Any], location: dict[str, Any], text: str
) -> None:
    if location.get("envelope") == "openai":
        choice = location["choice"]
        assert isinstance(choice, dict)
        message = choice["message"]
        assert isinstance(message, dict)
        message["content"] = text
    else:
        block = location["block"]
        assert isinstance(block, dict)
        block["text"] = text


def _write_stop_reason(
    parsed: dict[str, Any], api_format: str, stop_reason: str
) -> None:
    if api_format == "openai":
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choices[0]["finish_reason"] = stop_reason
    else:
        parsed["stop_reason"] = stop_reason


def _text_shape(patterns: _Patterns, text: str) -> dict[str, Any]:
    values: set[float] = set()
    for raw in patterns.severity_open.findall(text):
        if len(raw) > 12:
            continue
        value = float(raw)
        if math.isfinite(value):
            values.add(value)
    severity_values = [
        int(value) if value.is_integer() else value for value in sorted(values)[:10]
    ]
    return {
        "text_len": len(text),
        "has_thinking": f"<{patterns.config.thinking_tag}>" in text,
        "severity_values": severity_values,
        "has_category": _category(patterns, text) is not None,
    }


def _content_shape(content: object) -> dict[str, Any]:
    if not isinstance(content, list):
        return {"block_count": 0, "content_types": []}
    types: list[str] = []
    for block in content[:8]:
        if not isinstance(block, dict):
            types.append("<non-object>")
            continue
        raw_type = block.get("type")
        types.append(raw_type[:32] if isinstance(raw_type, str) else "<non-str>")
    return {"block_count": len(content), "content_types": types}


def _response_shape(parsed: dict[str, Any], api_format: str) -> dict[str, Any]:
    if api_format == "openai":
        choices = parsed.get("choices")
        return _content_shape(choices)
    return _content_shape(parsed.get("content"))


def _log_unrepairable(
    adapter_id: str,
    reason: str,
    stop_reason: str | None = None,
    shape: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "msg": Event.CLASSIFIER_VERDICT_UNREPAIRABLE,
        "adapter": adapter_id,
        "reason": reason,
    }
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    if shape:
        payload.update(shape)
    logger.info(json.dumps(payload))


def guard_classifier_response(payload: bytes, adapter: ClassifierAdapter) -> bytes:
    """Repair a classifier verdict response; leave anything else byte-identical."""
    patterns = _patterns(adapter.response)
    config = adapter.response
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        _log_unrepairable(adapter.id, "bad_json")
        return payload
    if not isinstance(parsed, dict):
        _log_unrepairable(adapter.id, "non_object")
        return payload
    extracted = _response_text(parsed, adapter.api_format)
    if extracted is None:
        stop_reason_str = _raw_stop_reason(parsed, adapter.api_format)
        if stop_reason_str != config.refusal_stop_reason:
            _log_unrepairable(
                adapter.id,
                "non_text_content",
                stop_reason_str,
                _response_shape(parsed, adapter.api_format),
            )
        return payload
    text, stop_reason_str, location = extracted
    decision = _parser_decision(patterns, text, stop_reason_str)
    if decision in ("pass", "block"):
        return payload
    if stop_reason_str == config.refusal_stop_reason:
        return payload
    repaired, reject_reason = _repair_text(patterns, text)
    if repaired is None:
        _log_unrepairable(
            adapter.id,
            reject_reason,
            stop_reason_str,
            _text_shape(patterns, text),
        )
        return payload
    new_text, value, reason = repaired
    _write_repaired_text(parsed, location, new_text)
    if stop_reason_str not in config.pass_stop_reasons:
        _write_stop_reason(parsed, adapter.api_format, config.pass_stop_reasons[0])
    logger.info(
        json.dumps(
            {
                "msg": Event.CLASSIFIER_VERDICT_REPAIRED,
                "adapter": adapter.id,
                "reason": reason,
                "severity": value,
                "old_stop_reason": stop_reason_str,
            }
        )
    )
    return json.dumps(parsed, ensure_ascii=False).encode()


def _retry_verdict_reason(
    payload: bytes, adapter: ClassifierAdapter
) -> tuple[str | None, str, int]:
    patterns = _patterns(adapter.response)
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "bad_json", "", 0
    if not isinstance(parsed, dict):
        return "non_object", "", 0
    extracted = _response_text(parsed, adapter.api_format)
    if extracted is None:
        stop_pending = _raw_stop_reason(parsed, adapter.api_format)
        if stop_pending == adapter.response.refusal_stop_reason:
            return None, stop_pending, 0
        return "non_text_content", stop_pending, 0
    text, stop_reason_str, _ = extracted
    if stop_reason_str == adapter.response.refusal_stop_reason:
        return None, stop_reason_str, 0
    if not text.strip():
        return "empty_text", stop_reason_str, 0
    if not patterns.severity_token.search(text):
        return "missing_severity", stop_reason_str, len(text)
    return None, stop_reason_str, len(text)


def should_retry_classifier_response(
    payload: bytes, adapter: ClassifierAdapter
) -> bool:
    """Return True for an empty/unlabelled verdict so the proxy retries once."""
    reason, stop_reason, text_len = _retry_verdict_reason(payload, adapter)
    if reason is None:
        return False
    logger.info(
        json.dumps(
            {
                "msg": Event.CLASSIFIER_RESPONSE_RETRY,
                "adapter": adapter.id,
                "reason": reason,
                "stop_reason": stop_reason,
                "text_len": text_len,
            }
        )
    )
    return True
