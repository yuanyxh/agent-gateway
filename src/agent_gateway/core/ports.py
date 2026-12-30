"""Local port probing and listener cleanup.

Delegates to the unified platform capability layer; only bind probing stays
here so callers keep the existing public API.
"""

from __future__ import annotations

from agent_gateway.core.platform import (
    is_port_available,
    listener_pids as _platform_listener_pids,
    terminate_listener as _platform_terminate_listener,
)

_HOST = "127.0.0.1"


def is_available(port: int, host: str = _HOST) -> bool:
    """Whether 127.0.0.1:port can be bound right now (bind only, no listen)."""
    return is_port_available(port, host)


def find_available(start: int, attempts: int = 100, host: str = _HOST) -> int:
    """First bindable port at or after `start`; falls back to `start` so the real bind reports."""
    for port in range(start, start + attempts):
        if is_available(port, host):
            return port
    return start


def listener_pids(port: int) -> list[int]:
    """PIDs listening on `port`, empty when unknown (missing tools or permission)."""
    return _platform_listener_pids(port)


def terminate_listener(port: int, timeout: float = 3.0) -> bool:
    """Stop whatever listens on `port`; returns whether the port is free afterwards."""
    return _platform_terminate_listener(port, timeout)
