"""Stop/usage/finish-reason constants shared by the protocol adapters."""

from __future__ import annotations

from typing import Any

#: OpenAI `finish_reason` → canonical (Anthropic) `stop_reason`.
FINISH_REASON_MAP: dict[str, str] = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "content_filter",
}

#: Fallback canonical stop reason for unknown upstream finish reasons.
FALLBACK_STOP_REASON = "end_turn"

#: Canonical (Anthropic) `stop_reason` → OpenAI `finish_reason`.
STOP_REASON_MAP_REVERSE: dict[str, str] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "content_filter": "content_filter",
    "error": "stop",
}

FALLBACK_FINISH_REASON = "stop"

#: Anthropic Messages requires `max_tokens`; OpenAI requests may omit it.
DEFAULT_ANTHROPIC_MAX_TOKENS = 4096

#: Approximate Anthropic thinking budget ceilings for OpenAI effort levels.
EFFORT_BUDGETS: dict[str, int] = {
    "minimal": 512,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
}

ANTHROPIC_STOP_REASONS: frozenset[str] = frozenset(
    {
        "end_turn",
        "max_tokens",
        "stop_sequence",
        "tool_use",
        "pause_turn",
        "refusal",
        "content_filter",
        "error",
    }
)


def int_or_zero(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return 0
    return 0


def number_or_none(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def tool_index(value: object) -> int:
    """Normalize a stream tool-call index (int or numeric string) to an int."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return 0


def int_or_none(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def canonical_stop_reason(value: object) -> str:
    """Validate an Anthropic-side stop reason, falling back to end_turn."""
    if isinstance(value, str) and value in ANTHROPIC_STOP_REASONS:
        return value
    return FALLBACK_STOP_REASON


def finish_to_stop(finish: object) -> str:
    if not isinstance(finish, str) or not finish:
        return FALLBACK_STOP_REASON
    return FINISH_REASON_MAP.get(finish, FALLBACK_STOP_REASON)


def stop_to_finish(stop: object) -> str:
    if not isinstance(stop, str) or not stop:
        return FALLBACK_FINISH_REASON
    return STOP_REASON_MAP_REVERSE.get(stop, FALLBACK_FINISH_REASON)


def effort_budget(effort: str) -> int:
    return EFFORT_BUDGETS.get(effort, 2048)


def budget_effort(budget: int | None) -> str:
    if isinstance(budget, int) and budget <= 1024:
        return "low"
    if isinstance(budget, int) and budget <= 4096:
        return "medium"
    if isinstance(budget, int):
        return "high"
    return "medium"


def dict_or_empty(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


_ERROR_TYPE_MAP: dict[str, str] = {
    "rate_limit_exceeded": "rate_limit_error",
    "rate_limit_exceeded_error": "rate_limit_error",
    "rate_limit_error": "rate_limit_error",
    "insufficient_quota": "rate_limit_error",
    "overloaded": "overloaded_error",
    "overloaded_error": "overloaded_error",
    "authentication_error": "authentication_error",
    "invalid_request_error": "invalid_request_error",
    "invalid_request": "invalid_request_error",
    "not_found_error": "not_found_error",
    "permission_error": "permission_error",
    "permission_denied": "permission_error",
    "api_error": "api_error",
    "server_error": "api_error",
    "internal_error": "api_error",
    "context_length_exceeded": "invalid_request_error",
}


def anthropic_error_type(value: object) -> str:
    """Map an upstream error type/code onto an Anthropic error type."""
    raw = str(value or "").strip().lower()
    if not raw:
        return "api_error"
    mapped = _ERROR_TYPE_MAP.get(raw)
    if mapped:
        return mapped
    compact = raw.replace("_", "").replace("-", "").replace(" ", "")
    if "ratelimit" in compact or "quota" in compact:
        return "rate_limit_error"
    if "overload" in compact:
        return "overloaded_error"
    if "auth" in compact:
        return "authentication_error"
    if "permission" in compact or "forbidden" in compact:
        return "permission_error"
    if "notfound" in compact:
        return "not_found_error"
    if "invalid" in compact or "badrequest" in compact or "contextlength" in compact:
        return "invalid_request_error"
    return "api_error"


def upstream_error(payload: object) -> tuple[str, str]:
    """Return (Anthropic error type, message) from an upstream error payload."""
    if isinstance(payload, str):
        message = payload.strip()
        return "api_error", message or "upstream returned an error"
    error = dict_or_empty(payload)
    raw_type = error.get("type")
    if raw_type in (None, "", "error"):
        raw_type = error.get("code") or ""
    raw_message = error.get("message") or error.get("detail") or error.get("code")
    message = str(raw_message or "").strip() or "upstream returned an error"
    return anthropic_error_type(raw_type), message
