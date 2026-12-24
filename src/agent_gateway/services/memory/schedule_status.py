"""Read-only scheduler status registry shared by memory maintenance tasks."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_gateway.core.conventions import (
    DOMAIN_STATUSES,
    format_utc_timestamp,
    new_trace_id,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event

logger = setup_logging("server")

TASK_NAMES = ("archive", "consolidation", "replay", "pending_reconcile")
STATUS_VALUES = tuple(DOMAIN_STATUSES["schedule_run_status"])
_lock = threading.RLock()
_state: dict[str, dict[str, Any]] = {}


def _now_iso() -> str:
    return format_utc_timestamp()


def _blank(name: str) -> dict[str, Any]:
    return {
        "task": name,
        "status": "idle",
        "enabled": True,
        "last_started_at": None,
        "last_finished_at": None,
        "last_duration_ms": None,
        "last_error": "",
        "last_trace_id": None,
        "last_result": {},
        "next_run_at": None,
        "interval_seconds": None,
    }


def _entry(name: str) -> dict[str, Any]:
    entry = _state.get(name)
    if entry is None:
        entry = _blank(name)
        _state[name] = entry
    return entry


def start(name: str, *, trace_id: str | None = None) -> str:
    trace = trace_id or new_trace_id(datetime.now(timezone.utc))
    with _lock:
        entry = _entry(name)
        entry.update(
            {
                "status": "running",
                "last_started_at": _now_iso(),
                "last_finished_at": None,
                "last_duration_ms": None,
                "last_error": "",
                "last_trace_id": trace,
                "last_result": {},
                "_started_monotonic": time.monotonic(),
            }
        )
    return trace


def finish(
    name: str,
    status: str,
    *,
    result: dict[str, Any] | None = None,
    error: str = "",
    trace_id: str | None = None,
) -> dict[str, Any]:
    if status not in STATUS_VALUES:
        status = "error"
    with _lock:
        entry = _entry(name)
        started = entry.pop("_started_monotonic", None)
        duration = (
            int((time.monotonic() - started) * 1000) if started is not None else None
        )
        entry.update(
            {
                "status": status,
                "last_finished_at": _now_iso(),
                "last_duration_ms": duration,
                "last_error": str(error or ""),
                "last_result": result if isinstance(result, dict) else {},
            }
        )
        if trace_id:
            entry["last_trace_id"] = trace_id
        snapshot = {k: v for k, v in entry.items() if not k.startswith("_")}
    logger.info(
        json.dumps(
            {
                "msg": Event.SCHEDULE_RUN,
                "task": name,
                "status": status,
                "trace_id": snapshot.get("last_trace_id"),
                "started_at": snapshot.get("last_started_at"),
                "ended_at": snapshot.get("last_finished_at"),
                "elapsed_ms": snapshot.get("last_duration_ms"),
                "error": snapshot.get("last_error"),
            },
            ensure_ascii=False,
        )
    )
    return snapshot


def configure(
    name: str,
    *,
    enabled: bool | None = None,
    interval_seconds: float | None = None,
    next_run_in_seconds: float | None = None,
) -> None:
    with _lock:
        entry = _entry(name)
        if enabled is not None:
            entry["enabled"] = bool(enabled)
        if interval_seconds is not None:
            entry["interval_seconds"] = float(interval_seconds)
        if next_run_in_seconds is not None:
            moment = datetime.now(timezone.utc) + timedelta(
                seconds=max(0.0, float(next_run_in_seconds))
            )
            entry["next_run_at"] = format_utc_timestamp(moment)


def mark_skipped(name: str, reason: str) -> dict[str, Any]:
    return finish(name, "skipped", result={"reason": reason})


def snapshot() -> dict[str, Any]:
    with _lock:
        return {
            name: {
                key: value
                for key, value in _entry(name).items()
                if not key.startswith("_")
            }
            for name in TASK_NAMES
        }


def reset() -> None:
    with _lock:
        _state.clear()
