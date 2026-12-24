"""Typed JSON value tree and boundary parsing helpers for gateway inputs."""

from __future__ import annotations

import json
import math
from typing import TypeAlias, cast

JsonValue: TypeAlias = (
    None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
)


class BoundaryError(ValueError):
    """Raised when a boundary value does not match the expected JSON shape."""

    def __init__(self, where: str, message: str) -> None:
        self.where = where
        self.message = message
        super().__init__(f"{where}: {message}")


def _kind(value: object) -> str:
    if value is None:
        return "null"
    return type(value).__name__


def _check_json_value(value: object, where: str, active: set[int]) -> None:
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BoundaryError(where, "non-finite number")
        return
    if isinstance(value, (list, dict)):
        ident = id(value)
        if ident in active:
            raise BoundaryError(where, "cyclic value")
        active.add(ident)
        try:
            if isinstance(value, list):
                for index, item in enumerate(value):
                    _check_json_value(item, f"{where}[{index}]", active)
                return
            for key, item in value.items():
                if not isinstance(key, str):
                    raise BoundaryError(where, "object keys must be strings")
                _check_json_value(item, f"{where}.{key}", active)
        finally:
            active.discard(ident)
        return
    raise BoundaryError(where, f"expected JSON value, got {_kind(value)}")


def parse_json_object(raw: object) -> dict[str, JsonValue]:
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        if not isinstance(loaded, dict):
            return {}
        raw = loaded
    if not isinstance(raw, dict):
        return {}
    try:
        return require_object(raw, "json_object")
    except BoundaryError:
        return {}


def require_object(value: object, where: str) -> dict[str, JsonValue]:
    """Return `value` as a JSON object or raise `BoundaryError`."""
    if not isinstance(value, dict):
        raise BoundaryError(where, f"expected object, got {_kind(value)}")
    _check_json_value(value, where, set())
    return cast(dict[str, JsonValue], value)


def optional_object(value: object, where: str) -> dict[str, JsonValue] | None:
    """Accept `null` or a JSON object; reject every other shape."""
    if value is None:
        return None
    return require_object(value, where)


def require_string(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise BoundaryError(where, f"expected string, got {_kind(value)}")
    return value


def require_bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise BoundaryError(where, f"expected bool, got {_kind(value)}")
    return value


def require_int(value: object, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise BoundaryError(where, f"expected int, got {_kind(value)}")
    return value


def require_number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BoundaryError(where, f"expected number, got {_kind(value)}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise BoundaryError(where, "expected finite number")
    return parsed


def require_string_list(value: object, where: str) -> list[str]:
    if not isinstance(value, list):
        raise BoundaryError(where, f"expected string list, got {_kind(value)}")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise BoundaryError(
                f"{where}[{index}]", f"expected string, got {_kind(item)}"
            )
        result.append(item)
    return result
