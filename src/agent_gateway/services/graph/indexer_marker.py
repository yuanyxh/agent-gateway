"""Register live graph indexers per project.

The registry is advisory: a missing or damaged file means "no indexer", never
an error. Entries hold the PID and the process start time so a reused PID is
not mistaken for a running indexer.
"""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from agent_gateway.core import project_paths
from agent_gateway.core.platform import file_lock, pid_alive
from agent_gateway.core.types import JsonValue

MARKER_NAME = "indexer.json"
LOCK_NAME = "indexer.lock"


def _root_path(root: str) -> str:
    return os.path.realpath(root)


def _marker_path(root: str) -> Path:
    return (
        project_paths.project_state_dir(root, project_paths.context_or_default())
        / MARKER_NAME
    )


def _lock_path(root: str) -> Path:
    return (
        project_paths.project_state_dir(root, project_paths.context_or_default())
        / LOCK_NAME
    )


@contextmanager
def _locked(root: str) -> Iterator[Path]:
    project_paths.ensure_state_dir(root, project_paths.context_or_default())
    with file_lock(_lock_path(root)):
        yield _marker_path(root)


def _read_entries(path: Path) -> list[dict[str, JsonValue]]:
    try:
        data: JsonValue = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("indexers") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _write_entries(path: Path, entries: list[dict[str, JsonValue]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps({"indexers": entries}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _process_state(pid: int) -> tuple[str, str] | None:
    """Return (status, UTC start stamp) for a PID, or None when unavailable."""
    try:
        from agent_gateway.core.platform import WINDOWS, process_started_at

        if WINDOWS:
            stamp_value = process_started_at(pid)
            if stamp_value is None:
                return None
            stamp = datetime.fromtimestamp(stamp_value, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            return "R", stamp
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=2.0,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    line = result.stdout.strip().splitlines()
    if not line:
        return None
    parts = line[0].split(None, 1)
    if len(parts) != 2:
        return None
    return parts[0], parts[1].strip()


def _entry_alive(entry: dict[str, JsonValue]) -> bool:
    pid = entry.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not pid_alive(pid):
        return False
    state = _process_state(pid)
    if state is None:
        return True
    status, started_at = state
    if status.startswith("Z"):
        return False
    recorded = entry.get("started_at")
    if isinstance(recorded, str) and recorded and started_at and recorded != started_at:
        return False
    return True


def register(root: str, pid: int | None = None) -> None:
    """Record the current (or supplied) indexer process for ``root``."""
    root = _root_path(root)
    pid = os.getpid() if pid is None else pid
    state = _process_state(pid)
    entry: dict[str, JsonValue] = {
        "pid": pid,
        "started_at": state[1] if state is not None else "",
        "root": root,
    }
    with _locked(root) as path:
        entries = [
            item
            for item in _read_entries(path)
            if not (item.get("pid") == pid and item.get("root") == root)
        ]
        entries.append(entry)
        _write_entries(path, entries)


def unregister(root: str, pid: int | None = None) -> None:
    """Remove one indexer from the registry; keep the file itself."""
    root = _root_path(root)
    pid = os.getpid() if pid is None else pid
    if not _marker_path(root).is_file():
        return
    with _locked(root) as path:
        entries = [
            item
            for item in _read_entries(path)
            if not (item.get("pid") == pid and item.get("root") == root)
        ]
        _write_entries(path, entries)


def active_pids(root: str) -> list[int]:
    """Return live indexer PIDs for ``root`` and prune dead entries."""
    root = _root_path(root)
    path = _marker_path(root)
    if not path.is_file():
        return []
    with _locked(root) as locked_path:
        entries = _read_entries(locked_path)
        kept = [
            item for item in entries if item.get("root") != root or _entry_alive(item)
        ]
        if len(kept) != len(entries):
            _write_entries(locked_path, kept)
    pids: list[int] = []
    for item in kept:
        if item.get("root") != root:
            continue
        pid = item.get("pid")
        if isinstance(pid, int) and pid > 0:
            pids.append(int(pid))
    return pids


def has_active(root: str) -> bool:
    return bool(active_pids(root))
