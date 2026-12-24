"""Client-injected text/tag tables and the shared HeaderSource protocol."""

from __future__ import annotations

from agent_gateway.core.observability import Event
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from agent_gateway.core.log_utils import setup_logging

logger = setup_logging("token_proxy", json_format=True)

CLIENT_TEXT_CONTRACT_KEYS: tuple[str, ...] = (
    "continuation_prefixes",
    "summary_prefixes",
    "injected_tags",
)

DEFAULT_CONTINUATION_PREFIXES: tuple[str, ...] = (
    "This session is being continued from a previous conversation",
)
DEFAULT_SUMMARY_PREFIXES: tuple[str, ...] = ("Summary:",)
DEFAULT_INJECTED_TAGS: tuple[str, ...] = (
    "system-reminder",
    "local-command-caveat",
    "local-command-stdout",
    "command-name",
    "command-message",
    "command-args",
)


@dataclass(frozen=True)
class ClientText:
    """Each client's injected text and prefix/tag tables."""

    continuation_prefixes: tuple[str, ...] = DEFAULT_CONTINUATION_PREFIXES
    summary_prefixes: tuple[str, ...] = DEFAULT_SUMMARY_PREFIXES
    injected_tags: tuple[str, ...] = DEFAULT_INJECTED_TAGS
    replace_defaults: bool = False

    @classmethod
    def from_mapping(cls, value: object) -> "ClientText":
        if not isinstance(value, Mapping):
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.CLIENT_TEXT_NOT_OBJECT,
                        "effect": "fall back to built-in defaults",
                    }
                )
            )
            return cls()
        parsed: Mapping[str, object] = value
        _warn_missing(parsed, CLIENT_TEXT_CONTRACT_KEYS, "clientText")
        replace_defaults = parsed.get("replace_defaults") is True

        def _strs(key: str, fallback: tuple[str, ...]) -> tuple[str, ...]:
            raw = parsed.get(key)
            base = () if replace_defaults else fallback
            if not isinstance(raw, list):
                return base
            return _merge(base, tuple(str(v) for v in raw if str(v)))

        return cls(
            continuation_prefixes=_strs(
                "continuation_prefixes", DEFAULT_CONTINUATION_PREFIXES
            ),
            summary_prefixes=_strs("summary_prefixes", DEFAULT_SUMMARY_PREFIXES),
            injected_tags=_strs("injected_tags", DEFAULT_INJECTED_TAGS),
            replace_defaults=replace_defaults,
        )


def _merge(defaults: tuple[str, ...], configured: tuple[str, ...]) -> tuple[str, ...]:
    """Defaults first, config after, de-duplicated preserving order."""
    out = list(defaults)
    seen = set(defaults)
    for item in configured:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _warn_missing(
    payload: Mapping[str, object], contract: tuple[str, ...], scope: str
) -> None:
    missing = [k for k in contract if k not in payload]
    if missing:
        logger.warning(
            json.dumps(
                {
                    "msg": Event.CLIENT_CONFIG_MISSING,
                    "scope": scope,
                    "keys": missing,
                    "effect": "missing keys fall back to built-in defaults",
                }
            )
        )


def load_client_text(raw: str) -> ClientText:
    """Parse MODEL_PROXY_CLIENT_TEXT; on invalid JSON fall back to the built-in default tables."""
    if not raw:
        return ClientText()
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning(
            json.dumps(
                {
                    "msg": Event.CLIENT_TEXT_JSON_INVALID,
                    "effect": "fall back to built-in defaults",
                }
            )
        )
        return ClientText()
    return ClientText.from_mapping(parsed)


class HeaderSource(Protocol):
    def get(self, name: str) -> object: ...

    def keys(self) -> Iterable[str]: ...

    def __getitem__(self, name: str) -> object: ...
