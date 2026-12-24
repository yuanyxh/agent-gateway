"""Resident-service helpers: runtime state file, health probe, shutdown signals.

The runtime state file tells a local viewer which port and PID a self-managed
service took. It is written atomically so a reader never sees a partial file.
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from agent_gateway.core import paths, storage

SERVICE_MCP = "mcp"
SERVICE_PROXY = "proxy"
SERVICE_GATEWAY_EDGE = "gateway-edge"
SERVICE_MEMORY_WORKER = "memory-worker"
SERVICE_SCHEDULER_WORKER = "scheduler-worker"

_STATE_DIR = storage.RUNTIME_DIR


def state_dir() -> Path:
    """`<GATEWAY_HOME>/runtime`; the default home is always resolvable."""
    return paths.gateway_home() / _STATE_DIR


def state_path(service: str) -> Path:
    return state_dir() / f"{service}.json"


def write_state(
    service: str, port: int | None = None, pid: int | None = None, **extra: object
) -> Path | None:
    """Record `{service, port?, pid, startedAt}` for a running service."""
    path = state_path(service)
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "service": service,
        "pid": int(pid if pid is not None else os.getpid()),
        "startedAt": time.time(),
        **extra,
    }
    if port is not None:
        payload["port"] = int(port)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def read_state(service: str) -> dict[str, Any] | None:
    path = state_path(service)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def clear_state(service: str) -> None:
    path = state_path(service)
    if path is not None:
        path.unlink(missing_ok=True)


def write_state_for(
    service: str, context: object, *, port: int | None = None, **extra: object
) -> Path | None:
    """Write runtime state under the tenant root's `runtime/` directory."""
    root = getattr(context, "root", None)
    if not isinstance(root, str) or not root:
        raise ValueError("context with a root is required")
    target = Path(root) / _STATE_DIR
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{service}.json"
    payload: dict[str, object] = {
        "service": service,
        "pid": int(os.getpid()),
        "startedAt": time.time(),
        **extra,
    }
    if port is not None:
        payload["port"] = int(port)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def clear_state_for(service: str, context: object) -> None:
    root = getattr(context, "root", None)
    if not isinstance(root, str) or not root:
        return
    (Path(root) / _STATE_DIR / f"{service}.json").unlink(missing_ok=True)


def read_state_for(service: str, context: object) -> dict[str, Any] | None:
    """Read runtime state from the tenant root's `runtime/` directory."""
    root = getattr(context, "root", None)
    if not isinstance(root, str) or not root:
        return None
    path = Path(root) / _STATE_DIR / f"{service}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def health_ok(url: str, timeout: float = 1.5) -> bool:
    """HTTP 2xx probe; any transport error counts as unhealthy."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status: int = response.status
            return 200 <= status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def wait_until(
    predicate: Callable[[], bool], timeout: float, interval: float = 0.2
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def install_stop_handlers(stop: threading.Event) -> None:
    """Map SIGTERM/SIGINT/SIGHUP to `stop.set()` (main thread only)."""

    def _handle(_signum: int, _frame: object) -> None:
        stop.set()

    signals = [signal.SIGTERM, signal.SIGINT]
    hup = getattr(signal, "SIGHUP", None)
    if hup is not None:
        signals.append(hup)
    for sig in signals:
        signal.signal(sig, _handle)
