"""Maintenance state persistence with CAS and snapshot rotation."""

from __future__ import annotations

import json
import os
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_gateway.core.config import data_dir
from agent_gateway.core.platform import (
    PlatformLockBusy,
    file_lock,
    private_file,
    trash_dir,
)

STATE_DIR = "maintenance"
SNAPSHOT_DIR = "snapshots"
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_SNAPSHOT_COUNT = 5
MAX_PHASE_RESULT_BYTES = 64 * 1024


@dataclass(frozen=True)
class MaintenanceState:
    adapter: str
    cursor: str = ""
    status: str = ""
    idempotency_key: str = ""
    version: int = 0
    report: dict[str, Any] | None = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "cursor": self.cursor,
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "version": self.version,
            "report": self.report or {},
            "updated_at": self.updated_at,
        }


def _root(context: Any = None) -> Path:
    return Path(data_dir(context)) / STATE_DIR


def state_path(adapter: str, context: Any = None) -> Path:
    return _root(context) / f"{adapter}-state.json"


def _snapshot_dir(context: Any = None) -> Path:
    return _root(context) / SNAPSHOT_DIR


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _bounded_payload(payload: dict[str, Any]) -> dict[str, Any]:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) <= MAX_SNAPSHOT_BYTES:
        return payload
    bounded: dict[str, Any] = json.loads(raw)
    report = bounded.get("report")
    if isinstance(report, dict):
        truncated_phases: list[str] = []
        for item in report.get("phases") or []:
            result = item.get("result")
            if result is None:
                continue
            size = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if size > MAX_PHASE_RESULT_BYTES:
                item["result"] = {
                    "result_omitted": True,
                    "omitted_bytes": size,
                    "keys": sorted(result) if isinstance(result, dict) else [],
                }
                truncated_phases.append(str(item.get("phase") or ""))
        if truncated_phases:
            report["truncated"] = True
            report["result_truncated_phases"] = truncated_phases
    return bounded


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        tmp.touch()
        private_file(tmp)
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _rotate_snapshots(adapter: str, raw: bytes, context: Any = None) -> None:
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return
    folder = _snapshot_dir(context)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    target = folder / f"{adapter}-{stamp}.json"
    target.write_bytes(raw)
    private_file(target)
    snapshots = sorted(folder.glob(f"{adapter}-*.json"))
    if len(snapshots) > MAX_SNAPSHOT_COUNT:
        dest = trash_dir() / "maintenance-snapshots"
        dest.mkdir(parents=True, exist_ok=True)
        for stale in snapshots[:-MAX_SNAPSHOT_COUNT]:
            target = dest / f"{stale.stem}-{stale.stat().st_mtime_ns}{stale.suffix}"
            stale.rename(target)


def read_state(
    adapter: str,
    context: Any = None,
    *,
    on_corrupt: Any = None,
) -> MaintenanceState:
    path = state_path(adapter, context)
    if not path.is_file():
        return MaintenanceState(adapter=adapter)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("adapter") != adapter:
            raise ValueError("state adapter mismatch")
        return MaintenanceState(
            adapter=adapter,
            cursor=str(raw.get("cursor") or ""),
            status=str(raw.get("status") or ""),
            idempotency_key=str(raw.get("idempotency_key") or ""),
            version=int(raw.get("version") or 0),
            report=raw.get("report") if isinstance(raw.get("report"), dict) else {},
            updated_at=str(raw.get("updated_at") or ""),
        )
    except (OSError, ValueError, TypeError):
        suffix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        corrupt = path.with_name(f"{path.name}.corrupt-{suffix}")
        path.rename(corrupt)
        if on_corrupt is not None:
            on_corrupt(str(corrupt))
        return _recover_from_snapshot(adapter, context)


def _recover_from_snapshot(adapter: str, context: Any = None) -> MaintenanceState:
    snapshots = sorted(_snapshot_dir(context).glob(f"{adapter}-*.json"), reverse=True)
    for snapshot in snapshots:
        try:
            raw = json.loads(snapshot.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("adapter") == adapter:
                state = MaintenanceState(
                    adapter=adapter,
                    cursor=str(raw.get("cursor") or ""),
                    status=str(raw.get("status") or ""),
                    idempotency_key=str(raw.get("idempotency_key") or ""),
                    version=int(raw.get("version") or 0),
                    report=raw.get("report")
                    if isinstance(raw.get("report"), dict)
                    else {},
                    updated_at=str(raw.get("updated_at") or ""),
                )
                _atomic_write(state_path(adapter, context), state.to_dict())
                return state
        except (OSError, ValueError, TypeError):
            continue
    return MaintenanceState(adapter=adapter)


def write_state(
    state: MaintenanceState,
    *,
    expected_version: int | None = None,
    context: Any = None,
    locked: bool = False,
) -> MaintenanceState:
    path = state_path(state.adapter, context)
    lock_cm = (
        nullcontext() if locked else file_lock(path.with_suffix(".lock"), timeout=5.0)
    )
    with lock_cm:
        current = read_state(state.adapter, context)
        if expected_version is not None and current.version != expected_version:
            raise PlatformLockBusy(
                f"state version conflict: expected {expected_version}, got {current.version}"
            )
        updated = MaintenanceState(
            adapter=state.adapter,
            cursor=state.cursor,
            status=state.status,
            idempotency_key=state.idempotency_key,
            version=current.version + 1,
            report=state.report,
            updated_at=_utc_now(),
        )
        payload = _bounded_payload(updated.to_dict())
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write(path, payload)
        _rotate_snapshots(state.adapter, raw, context)
        return updated
