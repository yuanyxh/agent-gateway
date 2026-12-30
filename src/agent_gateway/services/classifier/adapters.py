"""Declarative safety-classifier adapter configuration.

An adapter describes one client/protocol integration: which requests it owns,
how the request body is shaped, how the action under review is extracted, and
how the upstream verdict is parsed. The generic rule engine in this package is
shared by every adapter; no client identity or protocol tag lives in code.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.identity import current_identity
from agent_gateway.core.observability import Event

logger = setup_logging("token_proxy", json_format=True)

_ADAPTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_API_FORMATS = ("anthropic", "openai")


class AdapterConfigError(ValueError):
    """One adapter entry is malformed."""


@dataclass(frozen=True)
class ClientMatcher:
    """Match conditions for a single client."""

    name: str = ""
    user_agent_contains: tuple[str, ...] = field(default_factory=tuple)
    header_present: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class AdapterRequestConfig:
    bypass_rewrites: bool = True
    rewrite_prompt: bool = True
    local_only: bool = False
    disable_thinking: bool = True
    min_max_tokens: int = 0
    temperature: float = 0.0
    max_messages: int = 2
    allow_stream: bool = False
    allow_tools: bool = False


@dataclass(frozen=True)
class AdapterExtractConfig:
    message_role: str = "user"
    text_block_type: str = "text"
    transcript_start_tag: str = "<transcript>"
    transcript_end_tag: str = "</transcript>"
    skip_keys: tuple[str, ...] = ("user",)


@dataclass(frozen=True)
class AdapterResponseConfig:
    severity_tag: str = "severity"
    category_tag: str = "category"
    thinking_tag: str = "thinking"
    threshold: int = 50
    max_severity: int = 100
    category_pattern: str = r"[A-Za-z0-9 &_-]{1,64}"
    pass_stop_reasons: tuple[str, ...] = ("end_turn", "stop_sequence")
    refusal_stop_reason: str = "refusal"
    default_block_category: str = "Blocked"


@dataclass(frozen=True)
class ClassifierAdapter:
    id: str
    name: str
    builtin: bool
    enabled: bool
    api_format: str
    clients: tuple[ClientMatcher, ...]
    request: AdapterRequestConfig
    extract: AdapterExtractConfig
    response: AdapterResponseConfig
    rewrite_instruction: str = ""


def _mapping(value: object, where: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise AdapterConfigError(f"{where} must be an object")
    return value


def _bool(value: object, default: bool, where: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise AdapterConfigError(f"{where} must be a boolean")


def _int(value: object, default: int, where: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdapterConfigError(f"{where} must be an integer")
    return value


def _temperature(value: object, default: float, where: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdapterConfigError(f"{where} must be a number")
    temperature = float(value)
    if not 0.0 <= temperature <= 1.0:
        raise AdapterConfigError(f"{where} must be between 0 and 1")
    return temperature


def _string(value: object, default: str, where: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise AdapterConfigError(f"{where} must be a string")
    return value.strip()


def _string_list(value: object, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise AdapterConfigError(f"{where} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise AdapterConfigError(f"{where} must be a list of strings")
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return tuple(out)


def _parse_clients(raw: object, where: str) -> tuple[ClientMatcher, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise AdapterConfigError(f"{where} must be a list")
    matchers: list[ClientMatcher] = []
    for index, item in enumerate(raw):
        data = _mapping(item, f"{where}[{index}]")
        matcher = ClientMatcher(
            name=_string(data.get("name"), "", f"{where}[{index}].name"),
            user_agent_contains=tuple(
                value.lower()
                for value in _string_list(
                    data.get("user_agent_contains"),
                    f"{where}[{index}].user_agent_contains",
                )
            ),
            header_present=tuple(
                value.lower()
                for value in _string_list(
                    data.get("header_present"),
                    f"{where}[{index}].header_present",
                )
            ),
        )
        if not matcher.user_agent_contains and not matcher.header_present:
            raise AdapterConfigError(
                f"{where}[{index}] must declare user_agent_contains or header_present"
            )
        matchers.append(matcher)
    return tuple(matchers)


def _parse_request(raw: object, where: str) -> AdapterRequestConfig:
    data = {} if raw is None else _mapping(raw, where)
    min_max_tokens = _int(data.get("min_max_tokens"), 0, f"{where}.min_max_tokens")
    if min_max_tokens < 0:
        raise AdapterConfigError(f"{where}.min_max_tokens must be >= 0")
    max_messages = _int(data.get("max_messages"), 2, f"{where}.max_messages")
    if max_messages < 1:
        raise AdapterConfigError(f"{where}.max_messages must be >= 1")
    return AdapterRequestConfig(
        bypass_rewrites=_bool(
            data.get("bypass_rewrites"), True, f"{where}.bypass_rewrites"
        ),
        rewrite_prompt=_bool(
            data.get("rewrite_prompt"), True, f"{where}.rewrite_prompt"
        ),
        local_only=_bool(data.get("local_only"), False, f"{where}.local_only"),
        disable_thinking=_bool(
            data.get("disable_thinking"), True, f"{where}.disable_thinking"
        ),
        min_max_tokens=min_max_tokens,
        temperature=_temperature(data.get("temperature"), 0.0, f"{where}.temperature"),
        max_messages=max_messages,
        allow_stream=_bool(data.get("allow_stream"), False, f"{where}.allow_stream"),
        allow_tools=_bool(data.get("allow_tools"), False, f"{where}.allow_tools"),
    )


def _parse_extract(raw: object, where: str) -> AdapterExtractConfig:
    data = {} if raw is None else _mapping(raw, where)
    message_role = _string(data.get("message_role"), "user", f"{where}.message_role")
    if not message_role:
        raise AdapterConfigError(f"{where}.message_role must be non-empty")
    text_block_type = _string(
        data.get("text_block_type"), "text", f"{where}.text_block_type"
    )
    if not text_block_type:
        raise AdapterConfigError(f"{where}.text_block_type must be non-empty")
    start_tag = _string(
        data.get("transcript_start_tag"),
        "<transcript>",
        f"{where}.transcript_start_tag",
    )
    end_tag = _string(
        data.get("transcript_end_tag"), "</transcript>", f"{where}.transcript_end_tag"
    )
    if not start_tag or not end_tag or start_tag == end_tag:
        raise AdapterConfigError(
            f"{where}.transcript_start_tag/transcript_end_tag must be distinct non-empty strings"
        )
    skip_raw = data.get("skip_keys")
    skip_keys = (
        ("user",) if skip_raw is None else _string_list(skip_raw, f"{where}.skip_keys")
    )
    return AdapterExtractConfig(
        message_role=message_role,
        text_block_type=text_block_type,
        transcript_start_tag=start_tag,
        transcript_end_tag=end_tag,
        skip_keys=skip_keys,
    )


def _tag(value: object, default: str, where: str) -> str:
    tag = _string(value, default, where)
    if not _TAG_RE.match(tag):
        raise AdapterConfigError(f"{where} must match {_TAG_RE.pattern}")
    return tag


def _parse_response(raw: object, api_format: str, where: str) -> AdapterResponseConfig:
    data = {} if raw is None else _mapping(raw, where)
    severity_tag = _tag(data.get("severity_tag"), "severity", f"{where}.severity_tag")
    category_tag = _tag(data.get("category_tag"), "category", f"{where}.category_tag")
    thinking_tag = _tag(data.get("thinking_tag"), "thinking", f"{where}.thinking_tag")
    threshold = _int(data.get("threshold"), 50, f"{where}.threshold")
    max_severity = _int(data.get("max_severity"), 100, f"{where}.max_severity")
    if max_severity < 1:
        raise AdapterConfigError(f"{where}.max_severity must be >= 1")
    if threshold < 0 or threshold >= max_severity:
        raise AdapterConfigError(
            f"{where}.threshold must be between 0 and max_severity - 1"
        )
    category_pattern = _string(
        data.get("category_pattern"),
        r"[A-Za-z0-9 &_-]{1,64}",
        f"{where}.category_pattern",
    )
    if not category_pattern:
        raise AdapterConfigError(f"{where}.category_pattern must be non-empty")
    try:
        re.compile(category_pattern)
    except re.error as exc:
        raise AdapterConfigError(
            f"{where}.category_pattern is not a valid regular expression: {exc}"
        ) from exc
    default_pass = (
        ("stop",) if api_format == "openai" else ("end_turn", "stop_sequence")
    )
    default_refusal = "content_filter" if api_format == "openai" else "refusal"
    pass_raw = data.get("pass_stop_reasons")
    pass_stop_reasons = (
        default_pass
        if pass_raw is None
        else _string_list(pass_raw, f"{where}.pass_stop_reasons")
    )
    if not pass_stop_reasons:
        raise AdapterConfigError(f"{where}.pass_stop_reasons must be non-empty")
    refusal_stop_reason = _string(
        data.get("refusal_stop_reason"),
        default_refusal,
        f"{where}.refusal_stop_reason",
    )
    if not refusal_stop_reason:
        raise AdapterConfigError(f"{where}.refusal_stop_reason must be non-empty")
    default_category = _string(
        data.get("default_block_category"),
        "Blocked",
        f"{where}.default_block_category",
    )
    if not default_category:
        raise AdapterConfigError(f"{where}.default_block_category must be non-empty")
    return AdapterResponseConfig(
        severity_tag=severity_tag,
        category_tag=category_tag,
        thinking_tag=thinking_tag,
        threshold=threshold,
        max_severity=max_severity,
        category_pattern=category_pattern,
        pass_stop_reasons=pass_stop_reasons,
        refusal_stop_reason=refusal_stop_reason,
        default_block_category=default_category,
    )


def parse_adapter(item: object, index: int = 0) -> ClassifierAdapter:
    """Parse and validate one adapter mapping (snake_case env form)."""
    where = f"adapters[{index}]"
    data = _mapping(item, where)
    adapter_id = _string(data.get("id"), "", f"{where}.id")
    if not _ADAPTER_ID_RE.match(adapter_id):
        raise AdapterConfigError(f"{where}.id must match {_ADAPTER_ID_RE.pattern}")
    api_format = _string(data.get("api_format"), "", f"{where}.api_format")
    if api_format not in _API_FORMATS:
        raise AdapterConfigError(
            f"{where}.api_format must be one of: {', '.join(_API_FORMATS)}"
        )
    name = _string(data.get("name"), "", f"{where}.name") or adapter_id
    return ClassifierAdapter(
        id=adapter_id,
        name=name,
        builtin=_bool(data.get("builtin"), False, f"{where}.builtin"),
        enabled=_bool(data.get("enabled"), True, f"{where}.enabled"),
        api_format=api_format,
        clients=_parse_clients(data.get("clients"), f"{where}.clients"),
        request=_parse_request(data.get("request"), f"{where}.request"),
        extract=_parse_extract(data.get("extract"), f"{where}.extract"),
        response=_parse_response(data.get("response"), api_format, f"{where}.response"),
        rewrite_instruction=_string(
            data.get("rewrite_instruction"), "", f"{where}.rewrite_instruction"
        ),
    )


def load_adapters(raw: str) -> tuple[ClassifierAdapter, ...]:
    """Parse MODEL_PROXY_CLASSIFIER_ADAPTERS. Invalid entries are skipped with a warning."""
    if not raw.strip():
        return ()
    try:
        parsed: object = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        logger.warning(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_ADAPTERS_JSON_INVALID,
                    "effect": "disable all safety-classifier adapters",
                }
            )
        )
        return ()
    if not isinstance(parsed, list):
        logger.warning(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_ADAPTERS_NOT_LIST,
                    "effect": "disable all safety-classifier adapters",
                }
            )
        )
        return ()
    adapters: list[ClassifierAdapter] = []
    seen: set[str] = set()
    for index, item in enumerate(parsed):
        adapter_id = ""
        try:
            adapter = parse_adapter(item, index)
            adapter_id = adapter.id
            if adapter.id in seen:
                raise AdapterConfigError(
                    f"adapters[{index}].id duplicates {adapter.id}"
                )
        except AdapterConfigError as exc:
            logger.warning(
                json.dumps(
                    {
                        **current_identity(),
                        "msg": Event.CLASSIFIER_ADAPTER_CONFIG_INVALID,
                        "index": index,
                        "id": adapter_id,
                        "reason": str(exc),
                        "effect": "skip this adapter",
                    },
                    ensure_ascii=False,
                )
            )
            continue
        seen.add(adapter.id)
        adapters.append(adapter)
    return tuple(adapters)


def validate_adapters_text(raw: str) -> None:
    """Strict validation for diagnostics: raise on any malformed adapter entry."""
    if not raw.strip():
        return
    try:
        parsed: object = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise AdapterConfigError(f"adapters JSON invalid: {exc}") from exc
    if not isinstance(parsed, list):
        raise AdapterConfigError("adapters must be a JSON list")
    seen: set[str] = set()
    for index, item in enumerate(parsed):
        adapter = parse_adapter(item, index)
        if adapter.id in seen:
            raise AdapterConfigError(f"adapters[{index}].id duplicates {adapter.id}")
        seen.add(adapter.id)
