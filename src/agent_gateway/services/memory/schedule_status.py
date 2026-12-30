"""Tenant-scoped scheduler status registry shared by memory maintenance tasks."""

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
from agent_gateway.core.identity import current_identity
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.tenant import TenantContext, current_tenant_context

logger = setup_logging("server")

TASK_NAMES = ("archive", "consolidation", "replay", "pending_reconcile")
STATUS_VALUES = tuple(DOMAIN_STATUSES["schedule_run_status"])
_lock = threading.RLock()
_states: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}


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


def _scope(context: TenantContext | None = None) -> tuple[str, str]:
    resolved = context if context is not None else current_tenant_context()
    if resolved is None:
        resolved = TenantContext.default_local()
    return resolved.tenant_id, resolved.root


def _state_for(context: TenantContext | None = None) -> dict[str, dict[str, Any]]:
    key = _scope(context)
    state = _states.get(key)
    if state is None:
        state = {}
        _states[key] = state
    return state


def _entry(name: str, context: TenantContext | None = None) -> dict[str, Any]:
    state = _state_for(context)
    entry = state.get(name)
    if entry is None:
        entry = _blank(name)
        state[name] = entry
    return entry


def start(
    name: str,
    *,
    trace_id: str | None = None,
    context: TenantContext | None = None,
) -> str:
    trace = trace_id or new_trace_id(datetime.now(timezone.utc))
    with _lock:
        entry = _entry(name, context)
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
    context: TenantContext | None = None,
) -> dict[str, Any]:
    if status not in STATUS_VALUES:
        status = "error"
    with _lock:
        entry = _entry(name, context)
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
        identity = current_identity()
        if context is not None:
            identity["tenant_id"] = context.tenant_id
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
                **identity,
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
    context: TenantContext | None = None,
) -> None:
    with _lock:
        entry = _entry(name, context)
        if enabled is not None:
            entry["enabled"] = bool(enabled)
        if interval_seconds is not None:
            entry["interval_seconds"] = float(interval_seconds)
        if next_run_in_seconds is not None:
            moment = datetime.now(timezone.utc) + timedelta(
                seconds=max(0.0, float(next_run_in_seconds))
            )
            entry["next_run_at"] = format_utc_timestamp(moment)


def mark_skipped(
    name: str,
    reason: str,
    *,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    return finish(name, "skipped", result={"reason": reason}, context=context)


def snapshot(context: TenantContext | None = None) -> dict[str, Any]:
    with _lock:
        state = _state_for(context)
        names = list(TASK_NAMES)
        extra = sorted(name for name in state if name not in TASK_NAMES)
        return {
            name: {
                key: value
                for key, value in _entry(name, context).items()
                if not key.startswith("_")
            }
            for name in [*names, *extra]
        }


def reset(
    context: TenantContext | None = None, *, tenant_id: str | None = None
) -> None:
    with _lock:
        if context is None and tenant_id is None:
            _states.clear()
            return
        if context is not None:
            _states.pop(_scope(context), None)
            return
        for key in [key for key in _states if key[0] == tenant_id]:
            _states.pop(key, None)
