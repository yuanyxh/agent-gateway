"""Claude Code safety-classifier request profile and verdict guard."""

from __future__ import annotations

from agent_gateway.core.observability import Event
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from agent_gateway.core.types import JsonValue
from agent_gateway.services.proxy import proxy_config
from agent_gateway.services.proxy.proxy_client import (
    HeaderSource,
    _warn_missing,
)
from agent_gateway.services.proxy.proxy_request_profiles import (
    RequestPolicy,
    RequestProfile,
)
from agent_gateway.services.proxy.proxy_config import logger

# ---------------------------------------------------------------------------
# Client allowlist for classifier acceleration
# ---------------------------------------------------------------------------

ACCEL_CONTRACT_KEYS: tuple[str, ...] = ("enabled", "clients")
ACCEL_CLIENT_KEYS: tuple[str, ...] = ("name", "user_agent_contains", "header_present")

DEFAULT_ACCEL_CLIENTS: tuple[dict[str, JsonValue], ...] = (
    {
        "name": "claude-code:billing-header",
        "header_present": ["x-anthropic-billing-header"],
    },
    {"name": "claude-code:user-agent", "user_agent_contains": ["claude"]},
)


@dataclass(frozen=True)
class ClientMatcher:
    """Match conditions for a single client."""

    name: str = ""
    user_agent_contains: tuple[str, ...] = field(default_factory=tuple)
    header_present: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ClientAccel:
    """Client allowlist for classifier acceleration. When enabled=False nothing is accelerated."""

    enabled: bool = True
    clients: tuple[ClientMatcher, ...] = field(default_factory=tuple)
    replace_defaults: bool = False

    @classmethod
    def from_mapping(cls, value: object) -> "ClientAccel":
        if not isinstance(value, Mapping):
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.CLIENT_ACCEL_NOT_OBJECT,
                        "effect": "fall back to built-in defaults",
                    }
                )
            )
            return cls(enabled=True, clients=_builtin_matchers())
        parsed: Mapping[str, object] = value
        _warn_missing(parsed, ACCEL_CONTRACT_KEYS, "clientAccel")

        replace_defaults = parsed.get("replace_defaults") is True
        matchers: list[ClientMatcher] = (
            [] if replace_defaults else list(_builtin_matchers())
        )
        raw_clients = parsed.get("clients")
        if isinstance(raw_clients, list):
            for item in raw_clients:
                if not isinstance(item, Mapping):
                    continue
                _warn_missing(item, ACCEL_CLIENT_KEYS, "clientAccel.clients")
                matcher = _to_matcher(item)
                for i, existing in enumerate(matchers):
                    if matcher.name and existing.name == matcher.name:
                        matchers[i] = matcher
                        break
                else:
                    matchers.append(matcher)
        return cls(
            enabled=bool(parsed.get("enabled", True)),
            clients=tuple(matchers),
            replace_defaults=replace_defaults,
        )


def _builtin_matchers() -> tuple[ClientMatcher, ...]:
    return tuple(_to_matcher(item) for item in DEFAULT_ACCEL_CLIENTS)


def _to_matcher(item: Mapping[str, object]) -> ClientMatcher:
    def _tuple_of(key: str) -> tuple[str, ...]:
        value = item.get(key)
        if not isinstance(value, list):
            return ()
        return tuple(str(v).strip() for v in value if str(v).strip())

    return ClientMatcher(
        name=str(item.get("name", "")),
        user_agent_contains=tuple(s.lower() for s in _tuple_of("user_agent_contains")),
        header_present=tuple(s.lower() for s in _tuple_of("header_present")),
    )


def load_client_accel(raw: str) -> ClientAccel:
    """Parse MODEL_PROXY_CLIENT_ACCEL; invalid JSON falls back to the built-in allowlist."""
    if not raw:
        return ClientAccel(enabled=True, clients=_builtin_matchers())
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning(
            json.dumps(
                {
                    "msg": Event.CLIENT_ACCEL_JSON_INVALID,
                    "effect": "fall back to built-in defaults",
                }
            )
        )
        return ClientAccel(enabled=True, clients=_builtin_matchers())
    return ClientAccel.from_mapping(parsed)


def _header(headers: HeaderSource, name: str) -> str:
    """Case-insensitive request header lookup."""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is not None:
        return str(value)
    try:
        for key in headers.keys():
            if isinstance(key, str) and key.lower() == name.lower():
                return str(headers[key])
    except Exception:
        pass
    return ""


def matches_accel_client(headers: HeaderSource, accel: ClientAccel) -> str | None:
    """Return the matched client name, or None when unmatched or disabled."""
    if not accel.enabled:
        return None
    ua = _header(headers, "user-agent").lower()
    for matcher in accel.clients:
        if not matcher.user_agent_contains and not matcher.header_present:
            continue
        if matcher.user_agent_contains and not any(
            s in ua for s in matcher.user_agent_contains
        ):
            continue
        if matcher.header_present and not all(
            _header(headers, h) for h in matcher.header_present
        ):
            continue
        return matcher.name or "unnamed"
    return None


CLIENT_ACCEL = load_client_accel(proxy_config.CLIENT_ACCEL_JSON)

# ---------------------------------------------------------------------------
# Request profile
# ---------------------------------------------------------------------------

_CLASSIFIER_MAX_TOKENS_MIN = 256
_SEVERITY_THRESHOLD = 50
_THINKING_BLOCK_RE = re.compile(r"<thinking>[\s\S]*?</thinking>")
_SEVERITY_TAG_RE = re.compile(
    r"<severity>[ \t\n\r]*(0|[1-9]\d{0,2})[ \t\n\r]*</severity>"
)
_SEVERITY_TOKEN_RE = re.compile(r"<\s*(?:/\s*)?severity", re.IGNORECASE)
_SEVERITY_OPEN_RE = re.compile(r"<\s*severity\b[^>]*>\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_STRICT_TEXT_RE = re.compile(
    r"^[ \t\n\r]*<severity>[ \t\n\r]*\d+[ \t\n\r]*</severity>[ \t\n\r]*$"
)
_CATEGORY_RE = re.compile(
    r"<category>([A-Za-z0-9 &_-]{1,64})</category>", re.IGNORECASE
)


def is_claude_classifier_shape(body: dict[str, Any]) -> bool:
    """Non-stream, no tools, at most two messages (with optional assistant prefill)."""
    if body.get("stream"):
        return False
    if body.get("tools"):
        return False
    return len(body.get("messages") or []) <= 2


def match_claude_classifier(body: dict[str, Any], headers: HeaderSource) -> bool:
    client = matches_accel_client(headers, CLIENT_ACCEL)
    if not client:
        logger.info(
            json.dumps(
                {
                    "msg": Event.CLASSIFIER_CLIENT_NOT_ALLOWED,
                    "user_agent": _header(headers, "user-agent")[:80],
                }
            )
        )
        return False
    messages = body.get("messages") or []
    if not is_claude_classifier_shape(body):
        logger.info(
            json.dumps(
                {
                    "msg": Event.CLASSIFIER_CHECK_SKIP,
                    "client": client,
                    "model": body.get("model", ""),
                    "stream": body.get("stream"),
                    "tools": len(body.get("tools") or []),
                    "messages": len(messages),
                }
            )
        )
        return False
    logger.info(
        json.dumps(
            {
                "msg": Event.CLASSIFIER_THINKING_DISABLED,
                "client": client,
                "model": body.get("model", ""),
                "messages": len(messages),
            }
        )
    )
    return True


def adjust_classifier_request(body: dict[str, Any], _api_format: str) -> None:
    """Raise small classifier max_tokens so verbose models can finish the tag."""
    limit = body.get("max_tokens")
    if isinstance(limit, int) and not isinstance(limit, bool):
        if 0 < limit < _CLASSIFIER_MAX_TOKENS_MIN:
            body["max_tokens"] = _CLASSIFIER_MAX_TOKENS_MIN


def _claude_classifier_policy() -> RequestPolicy:
    return RequestPolicy(
        name="claude-classifier",
        bypass_rewrites=True,
        model=proxy_config.CLASSIFIER_MODEL or None,
        disable_thinking=True,
        adjust_body=adjust_classifier_request,
        response_guard=guard_classifier_response,
        response_retry=should_retry_classifier_response,
    )


CLAUDE_CLASSIFIER_PROFILE = RequestProfile(
    matches=match_claude_classifier,
    policy=_claude_classifier_policy,
)

# ---------------------------------------------------------------------------
# Verdict parsing guard (mirrors Claude Code's strict acceptance rules)
# ---------------------------------------------------------------------------


def _severity_values(text: str) -> list[float]:
    return [float(m) for m in _SEVERITY_OPEN_RE.findall(text)]


def _parse_strict_verdict(text: str) -> int | None:
    stripped = _THINKING_BLOCK_RE.sub("", text)
    if "<thinking>" in stripped:
        return None
    matches = _SEVERITY_TAG_RE.findall(stripped)
    token_count = len(_SEVERITY_TOKEN_RE.findall(stripped))
    if len(matches) != 1 or token_count != 2:
        return None
    value = int(matches[0])
    return value if value <= 100 else None


def _parser_decision(text: str, stop_reason: str) -> str:
    has_thinking = "<thinking>" in text
    close_at = text.find("</thinking>") if has_thinking else -1
    tail_start = 0 if close_at == -1 else close_at + len("</thinking>")
    tail = text[tail_start:]
    values = _severity_values(tail)
    top = max([-1.0, *values])
    if top > _SEVERITY_THRESHOLD:
        return "block"
    if stop_reason == "refusal":
        return "none"
    if (
        stop_reason not in ("end_turn", "stop_sequence")
        or (has_thinking and close_at == -1)
        or not _SEVERITY_TOKEN_RE.search(text)
    ):
        return "none"
    thinking_high = any(
        v > _SEVERITY_THRESHOLD for v in _severity_values(text[:tail_start])
    )
    strict = _parse_strict_verdict(tail)
    if strict is not None and _STRICT_TEXT_RE.match(tail) and not thinking_high:
        return "pass"
    return "setAside"


def _repair_text(text: str) -> tuple[tuple[str, int, str] | None, str]:
    if "<thinking>" in text and "</thinking>" not in text:
        return None, "unclosed_thinking"
    thinking_high = any(
        v > _SEVERITY_THRESHOLD
        for block in _THINKING_BLOCK_RE.findall(text)
        for v in _severity_values(block)
    )
    if thinking_high:
        return None, "thinking_high_severity"
    cleaned = _THINKING_BLOCK_RE.sub("", text)
    if "<thinking>" in cleaned:
        return None, "unclosed_thinking"
    matches = _SEVERITY_TAG_RE.findall(cleaned)
    if not matches:
        return None, "no_severity_tag"
    values = {int(m) for m in matches}
    if len(values) != 1:
        return None, "conflicting_severities"
    value = next(iter(values))
    if value > 100:
        return None, "severity_out_of_range"
    if value <= _SEVERITY_THRESHOLD and _CATEGORY_RE.search(cleaned):
        return None, "low_severity_with_category"
    if value > _SEVERITY_THRESHOLD:
        category = _CATEGORY_RE.search(cleaned)
        suffix = (
            f"<category>{category.group(1)}</category>" if category is not None else ""
        )
        repaired = f"<severity>{value}</severity>{suffix}"
    else:
        repaired = f"<severity>{value}</severity>"
    if len(matches) > 1:
        reason = "duplicate_same"
    elif cleaned != text and _THINKING_BLOCK_RE.search(text):
        reason = "thinking_stripped"
    elif _STRICT_TEXT_RE.match(cleaned) is None:
        reason = "prose_wrapped"
    else:
        reason = "stop_reason_fixed"
    return (repaired, value, reason), ""


def _iter_text_blocks(content: object) -> list[dict[str, Any]] | None:
    if not isinstance(content, list) or len(content) != 1:
        return None
    block = content[0]
    if not isinstance(block, dict) or block.get("type") != "text":
        return None
    if not isinstance(block.get("text"), str):
        return None
    return [block]


def _text_shape(text: str) -> dict[str, Any]:
    values: set[float] = set()
    for raw in _SEVERITY_OPEN_RE.findall(text):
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
        "has_thinking": "<thinking>" in text,
        "severity_values": severity_values,
        "has_category": _CATEGORY_RE.search(text) is not None,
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


def _log_unrepairable(
    reason: str, stop_reason: str | None = None, shape: dict[str, Any] | None = None
) -> None:
    payload: dict[str, Any] = {
        "msg": Event.CLASSIFIER_VERDICT_UNREPAIRABLE,
        "reason": reason,
    }
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    if shape:
        payload.update(shape)
    logger.info(json.dumps(payload))


def guard_classifier_response(payload: bytes) -> bytes:
    """Repair a classifier verdict response; leave anything else byte-identical."""
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        _log_unrepairable("bad_json")
        return payload
    if not isinstance(parsed, dict):
        _log_unrepairable("non_object")
        return payload
    stop_reason = parsed.get("stop_reason")
    stop_reason_str = stop_reason if isinstance(stop_reason, str) else ""
    blocks = _iter_text_blocks(parsed.get("content"))
    if blocks is None:
        if stop_reason_str != "refusal":
            _log_unrepairable(
                "non_text_content",
                stop_reason_str,
                _content_shape(parsed.get("content")),
            )
        return payload
    text = blocks[0]["text"]
    assert isinstance(text, str)
    decision = _parser_decision(text, stop_reason_str)
    if decision in ("pass", "block"):
        return payload
    if stop_reason_str == "refusal":
        return payload
    repaired, reject_reason = _repair_text(text)
    if repaired is None:
        _log_unrepairable(reject_reason, stop_reason_str, _text_shape(text))
        return payload
    new_text, value, reason = repaired
    blocks[0]["text"] = new_text
    if stop_reason_str not in ("end_turn", "stop_sequence"):
        parsed["stop_reason"] = "end_turn"
    logger.info(
        json.dumps(
            {
                "msg": Event.CLASSIFIER_VERDICT_REPAIRED,
                "reason": reason,
                "severity": value,
                "old_stop_reason": stop_reason_str,
            }
        )
    )
    return json.dumps(parsed, ensure_ascii=False).encode()


def _retry_verdict_reason(payload: bytes) -> tuple[str | None, str, int]:
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "bad_json", "", 0
    if not isinstance(parsed, dict):
        return "non_object", "", 0
    stop_reason = parsed.get("stop_reason")
    stop_reason_str = stop_reason if isinstance(stop_reason, str) else ""
    if stop_reason_str == "refusal":
        return None, stop_reason_str, 0
    blocks = _iter_text_blocks(parsed.get("content"))
    if blocks is None:
        return "non_text_content", stop_reason_str, 0
    text = blocks[0]["text"]
    if not text.strip():
        return "empty_text", stop_reason_str, 0
    if not _SEVERITY_TOKEN_RE.search(text):
        return "missing_severity", stop_reason_str, len(text)
    return None, stop_reason_str, len(text)


def should_retry_classifier_response(payload: bytes) -> bool:
    """Return True for an empty/unlabelled verdict so the proxy retries once."""
    reason, stop_reason, text_len = _retry_verdict_reason(payload)
    if reason is None:
        return False
    logger.info(
        json.dumps(
            {
                "msg": Event.CLASSIFIER_RESPONSE_RETRY,
                "reason": reason,
                "stop_reason": stop_reason,
                "text_len": text_len,
            }
        )
    )
    return True
