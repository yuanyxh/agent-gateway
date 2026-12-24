"""YAML configuration source resolved from core.conventions constants."""

from __future__ import annotations

import logging
import math
import os
import threading
from datetime import date, datetime
from pathlib import Path
from typing import cast

from agent_gateway.core import paths
from agent_gateway.core.conventions import CONFIG_FILE_ENV, CONFIG_FILE_NAME
from agent_gateway.core.types import BoundaryError, JsonValue

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a declared dependency
    yaml = None

logger = logging.getLogger("gateway.config_loader")


#: (path, mtime_ns, size) -> parsed mapping. A config reload is picked up on the next read.
_cache: dict[tuple[str, int, int], dict[str, JsonValue]] = {}
_cache_lock = threading.RLock()


def config_file() -> Path:
    """CONFIG_FILE_ENV wins, otherwise CONFIG_FILE_NAME under gateway_home()."""
    explicit = (os.environ.get(CONFIG_FILE_ENV) or "").strip()
    if explicit:
        return Path(os.path.abspath(os.path.expanduser(explicit)))
    return paths.gateway_home() / CONFIG_FILE_NAME


def config_file_for_root(root: str) -> Path:
    """Tenant-scoped config path: `CONFIG_FILE_NAME` under the tenant root."""
    return Path(root) / CONFIG_FILE_NAME


def _to_json_value(
    node: object, where: str, active: set[int] | None = None
) -> JsonValue:
    if node is None or isinstance(node, (bool, int, str)):
        return node
    if isinstance(node, float):
        if not math.isfinite(node):
            raise BoundaryError(where, "non-finite number")
        return node
    if isinstance(node, (datetime, date)):
        return node.isoformat()
    stack = set() if active is None else active
    if isinstance(node, list):
        ident = id(node)
        if ident in stack:
            raise BoundaryError(where, "cyclic YAML alias")
        stack.add(ident)
        try:
            return [
                _to_json_value(item, f"{where}[{index}]", stack)
                for index, item in enumerate(node)
            ]
        finally:
            stack.discard(ident)
    if isinstance(node, dict):
        ident = id(node)
        if ident in stack:
            raise BoundaryError(where, "cyclic YAML alias")
        stack.add(ident)
        try:
            converted: dict[str, JsonValue] = {}
            for key, value in node.items():
                if not isinstance(key, str):
                    raise BoundaryError(where, "object keys must be strings")
                converted[key] = _to_json_value(value, f"{where}.{key}", stack)
            return converted
        finally:
            stack.discard(ident)
    raise BoundaryError(where, f"unsupported YAML value type {type(node).__name__}")


def load_document(path: Path | None = None) -> dict[str, JsonValue]:
    """Typed config mapping; raises `BoundaryError` for invalid nodes."""
    target = path or config_file()
    try:
        stat = target.stat()
    except OSError:
        return {}

    key = (str(target), stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None:
        return cached

    parsed: dict[str, JsonValue] = {}
    if yaml is None:
        logger.warning("PyYAML missing, cannot read %s", target)
    else:
        try:
            loaded: object = yaml.safe_load(target.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("config read failed: %s: %s", target, exc)
        else:
            if isinstance(loaded, dict):
                parsed = cast(dict[str, JsonValue], _to_json_value(loaded, "config"))

    with _cache_lock:
        stale = [old for old in _cache if old[0] == str(target) and old != key]
        for old in stale:
            _cache.pop(old, None)
        _cache[key] = parsed
    return parsed


def load(path: Path | None = None) -> dict[str, JsonValue]:
    """Backward-compatible alias for `load_document`."""
    return load_document(path)


def value_in(
    document: dict[str, JsonValue], dotted: str, default: JsonValue | None = None
) -> JsonValue | None:
    """Read a dotted key from an already-loaded document."""
    node: JsonValue = document
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


def value(dotted: str, default: JsonValue | None = None) -> JsonValue | None:
    """Read a dotted key (`llm.apiKey`); any missing level yields `default`."""
    return value_in(load_document(), dotted, default)


def reset_cache() -> None:
    """Drop the parsed cache (tests, explicit reload)."""
    with _cache_lock:
        _cache.clear()
