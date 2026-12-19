"""YAML configuration source: `agent-gateway.yaml` under `GATEWAY_HOME`."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from agent_gateway.core import paths, storage

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a declared dependency
    yaml = None

logger = logging.getLogger("gateway.config_loader")

_NATIVE_NAME = storage.AGENT_GATEWAY_CONFIG_FILE

#: (path, mtime_ns, size) -> parsed mapping. A config reload is picked up on the next read.
_cache: tuple[tuple[str, int, int], dict[str, Any]] | None = None


def config_file() -> Path:
    """`GATEWAY_CONFIG` wins, otherwise `agent-gateway.yaml` under `GATEWAY_HOME`."""
    explicit = (os.environ.get("GATEWAY_CONFIG") or "").strip()
    if explicit:
        return Path(os.path.abspath(os.path.expanduser(explicit)))
    return paths.gateway_home() / _NATIVE_NAME


def load(path: Path | None = None) -> dict[str, Any]:
    """Parsed config mapping; empty when the file is missing or unreadable."""
    global _cache
    target = path or config_file()
    try:
        stat = target.stat()
    except OSError:
        return {}

    key = (str(target), stat.st_mtime_ns, stat.st_size)
    if _cache is not None and _cache[0] == key:
        return _cache[1]

    data: Any = {}
    if yaml is None:
        logger.warning("PyYAML missing, cannot read %s", target)
    else:
        try:
            data = yaml.safe_load(target.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("config read failed: %s: %s", target, exc)
    parsed = data if isinstance(data, dict) else {}

    _cache = (key, parsed)
    return parsed


def value(dotted: str, default: Any = None) -> Any:
    """Read a dotted key (`llm.apiKey`); any missing level yields `default`."""
    node: Any = load()
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


def reset_cache() -> None:
    """Drop the parsed cache (tests, explicit reload)."""
    global _cache
    _cache = None
