"""Filesystem roots for the standalone gateway.

Home and cache env vars are the only knobs; without a host they default to
the user's config and cache directories.
"""

from __future__ import annotations

import os
from pathlib import Path

from agent_gateway.core.conventions import (
    DEFAULT_GATEWAY_CACHE,
    DEFAULT_GATEWAY_HOME,
    GATEWAY_CACHE_ENV,
    GATEWAY_HOME_ENV,
)


def _path(value: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(value)))


def gateway_home() -> Path:
    """Writable state root: config, databases and notes."""
    explicit = (os.environ.get(GATEWAY_HOME_ENV) or "").strip()
    if explicit:
        return _path(explicit)
    return _path(DEFAULT_GATEWAY_HOME)


def gateway_cache() -> Path:
    """Disposable cache root: logs, model caches and debug artifacts."""
    explicit = (os.environ.get(GATEWAY_CACHE_ENV) or "").strip()
    if explicit:
        return _path(explicit)
    return _path(DEFAULT_GATEWAY_CACHE)
