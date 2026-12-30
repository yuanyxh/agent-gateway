"""Filesystem roots for the standalone gateway.

Delegates to the unified platform capability layer; env vars are the only knobs.
"""

from __future__ import annotations

from pathlib import Path

from agent_gateway.core.platform import cache_home, config_home


def gateway_home() -> Path:
    """Writable state root: config, databases and notes."""
    return config_home()


def gateway_cache() -> Path:
    """Disposable cache root: logs, model caches and debug artifacts."""
    return cache_home()
