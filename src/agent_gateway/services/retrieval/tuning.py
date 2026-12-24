"""Config-driven retrieval tuning.

Values live under the `retrieval` section of the gateway YAML config. Each signal has its
own enable switch so it can be evaluated and disabled independently; absent keys fall
back to the baseline values below.
"""

from __future__ import annotations

import math

from agent_gateway.core import config
from agent_gateway.core.config_defaults import RETRIEVAL_TUNING_DEFAULTS
from agent_gateway.core.numbers import coerce_int
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import JsonValue

_DEFAULTS: dict[str, JsonValue] = RETRIEVAL_TUNING_DEFAULTS


def _section(context: TenantContext | None = None) -> dict[str, JsonValue]:
    raw = config.raw("retrieval", {}, context=context)
    return raw if isinstance(raw, dict) else {}


def get(
    path: str,
    default: JsonValue | None = None,
    *,
    context: TenantContext | None = None,
) -> JsonValue:
    node: JsonValue = _section(context)
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return _DEFAULTS.get(path, default)
        node = node[part]
    return _DEFAULTS.get(path, default) if node is None else node


def _to_float(value: JsonValue) -> float | None:
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def float_value(
    path: str, default: float, *, context: TenantContext | None = None
) -> float:
    converted = _to_float(get(path, default, context=context))
    return default if converted is None else converted


def int_value(path: str, default: int, *, context: TenantContext | None = None) -> int:
    return coerce_int(get(path, default, context=context), default)


def bool_value(
    path: str, default: bool, *, context: TenantContext | None = None
) -> bool:
    value = get(path, default, context=context)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(value)


def list_value(
    path: str, default: list[str], *, context: TenantContext | None = None
) -> list[str]:
    default_value: JsonValue = [*default]
    value = get(path, default_value, context=context)
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(default)


def map_value(
    path: str,
    default: dict[str, float],
    *,
    context: TenantContext | None = None,
) -> dict[str, float]:
    default_value: dict[str, JsonValue] = dict(default)
    value = get(path, default_value, context=context)
    if not isinstance(value, dict):
        return dict(default)
    out: dict[str, float] = {}
    for key, item in value.items():
        converted = _to_float(item)
        if converted is not None:
            out[str(key)] = converted
    return out or dict(default)
