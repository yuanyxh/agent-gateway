"""Search engine registry: built-in specs merged with gateway config and env overrides.

Config shape (all keys optional):

    search:
      order:
        cjk: [sogou, google, so360, baidu, bing, marginalia, brave, duckduckgo]
        latin: [bing, google, marginalia, brave, duckduckgo, sogou, so360, baidu]
      engines:
        bing: {enabled: true, endpoint: "...", home: "...", parser: bing, min_interval: 1.2}
      providers:
        google:
          command: ["/path/to/browser-helper", "websearch", "--query", "{q}", "--limit", "{limit}"]
          timeout: 15
      runtime:
        timeoutSeconds: 25   # hard ceiling for the whole cascade
        parallel: false      # fan out engines concurrently
        concurrency: 4

Env overrides (highest priority): `GATEWAY_SEARCH_ENGINES`, `GATEWAY_SEARCH_PROVIDERS`,
`GATEWAY_SEARCH_ORDER` and `GATEWAY_SEARCH_RUNTIME`, each holding the JSON object shown above.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.platform import split_command
from agent_gateway.core.config_defaults import (
    SEARCH_ENGINE_DEFAULTS,
    SEARCH_ORDER_DEFAULTS,
    SEARCH_RUNTIME_CONCURRENCY,
    SEARCH_RUNTIME_PARALLEL,
    SEARCH_RUNTIME_TIMEOUT_SECONDS,
)

logger = logging.getLogger("gateway.search_config")


@dataclass(frozen=True)
class EngineSpec:
    endpoint: str
    home: str
    parser: str
    min_interval: float = 1.5
    warmup: bool = False


@dataclass(frozen=True)
class ProviderSpec:
    command: tuple[str, ...]
    timeout: int = 15


@dataclass(frozen=True)
class SearchRuntime:
    """Cascade-wide limits; every engine and provider is subject to the same rules."""

    timeout_seconds: float = SEARCH_RUNTIME_TIMEOUT_SECONDS
    parallel: bool = SEARCH_RUNTIME_PARALLEL
    concurrency: int = SEARCH_RUNTIME_CONCURRENCY


DEFAULT_ENGINES: dict[str, EngineSpec] = {
    name: EngineSpec(**spec) for name, spec in SEARCH_ENGINE_DEFAULTS.items()
}

DEFAULT_ORDER: dict[str, tuple[str, ...]] = {
    name: tuple(order) for name, order in SEARCH_ORDER_DEFAULTS.items()
}


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _json_env(name: str) -> dict[str, Any]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        logger.warning(f"{name} is not valid JSON, ignored: {exc}")
        return {}
    return _as_dict(parsed)


def _merge_engines(base: dict[str, EngineSpec], overrides: dict[str, Any]) -> None:
    for name, raw in overrides.items():
        if not isinstance(raw, dict):
            continue
        if raw.get("enabled") is False:
            base.pop(str(name), None)
            continue
        current = base.get(str(name)) or EngineSpec("", "", str(name))
        base[str(name)] = EngineSpec(
            endpoint=str(raw.get("endpoint", current.endpoint)),
            home=str(raw.get("home", current.home)),
            parser=str(raw.get("parser", current.parser)),
            min_interval=float(raw.get("min_interval", current.min_interval)),
            warmup=bool(raw.get("warmup", current.warmup)),
        )


def _merge_providers(base: dict[str, ProviderSpec], overrides: dict[str, Any]) -> None:
    for name, raw in overrides.items():
        if not isinstance(raw, dict):
            continue
        command = raw.get("command", ())
        if isinstance(command, str):
            command = split_command(command)
        if not command:
            base.pop(str(name), None)
            continue
        base[str(name)] = ProviderSpec(
            tuple(str(part) for part in command),
            int(raw.get("timeout", 15)),
        )


def _merge_order(base: dict[str, tuple[str, ...]], overrides: dict[str, Any]) -> None:
    for key in ("cjk", "latin"):
        value = overrides.get(key)
        if isinstance(value, list) and value:
            base[key] = tuple(str(item) for item in value)


def _available(
    order: tuple[str, ...],
    engines: dict[str, EngineSpec],
    providers: dict[str, ProviderSpec],
) -> tuple[str, ...]:
    return tuple(name for name in order if name in engines or name in providers)


def load_runtime() -> SearchRuntime:
    """Hard cascade timeout plus the optional parallel fan-out settings."""
    raw = _as_dict(_as_dict(config.raw("search", {})).get("runtime"))
    raw = {**raw, **_json_env("GATEWAY_SEARCH_RUNTIME")}

    def _float(name: str, default: float, low: float) -> float:
        try:
            return max(low, float(raw.get(name, default)))
        except (TypeError, ValueError):
            return default

    def _int(name: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(int(raw.get(name, default)), high))
        except (TypeError, ValueError):
            return default

    return SearchRuntime(
        timeout_seconds=_float("timeoutSeconds", SEARCH_RUNTIME_TIMEOUT_SECONDS, 1.0),
        parallel=bool(raw.get("parallel", SEARCH_RUNTIME_PARALLEL)),
        concurrency=_int("concurrency", SEARCH_RUNTIME_CONCURRENCY, 1, 8),
    )


def load() -> tuple[
    dict[str, EngineSpec], dict[str, ProviderSpec], dict[str, tuple[str, ...]]
]:
    """Return `(engines, providers, order)` after config-file and env overrides."""
    engines = dict(DEFAULT_ENGINES)
    providers: dict[str, ProviderSpec] = {}
    order = dict(DEFAULT_ORDER)

    file_config = _as_dict(config.raw("search", {}))
    _merge_engines(engines, _as_dict(file_config.get("engines")))
    _merge_providers(providers, _as_dict(file_config.get("providers")))
    _merge_order(order, _as_dict(file_config.get("order")))

    _merge_engines(engines, _json_env("GATEWAY_SEARCH_ENGINES"))
    _merge_providers(providers, _json_env("GATEWAY_SEARCH_PROVIDERS"))
    _merge_order(order, _json_env("GATEWAY_SEARCH_ORDER"))

    resolved = {
        "cjk": _available(order["cjk"], engines, providers),
        "latin": _available(order["latin"], engines, providers),
    }
    return engines, providers, resolved
