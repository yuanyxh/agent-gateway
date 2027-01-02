"""Unified maintenance protocol runner."""

from __future__ import annotations

import importlib
import json
import time
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.identity import identity_for_payload
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.platform import file_lock
from agent_gateway.services.maintenance.protocol import adapter_spec, phase_spec
from agent_gateway.services.maintenance.registry import register_defaults
from agent_gateway.services.maintenance.state import (
    MaintenanceState,
    read_state,
    state_path,
    write_state,
)

logger = setup_logging("maintenance")


@dataclass
class MaintenanceReport:
    adapter: str
    status: str = "ok"
    phases: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str = ""
    truncated: bool = False
    error_items: list[dict[str, Any]] = field(default_factory=list)
    trace_id: str = ""
    elapsed_ms: int = 0
    idempotent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "status": self.status,
            "phases": self.phases,
            "next_cursor": self.next_cursor,
            "truncated": self.truncated,
            "error_items": self.error_items,
            "trace_id": self.trace_id,
            "elapsed_ms": self.elapsed_ms,
            "idempotent": self.idempotent,
        }


def _emit(
    event: str, *, trace_id: str, adapter: str, phase: str, status: str, **extra: Any
) -> None:
    payload = {
        "event": event,
        "trace_id": trace_id,
        "adapter": adapter,
        "phase": phase,
        "status": status,
        **identity_for_payload(),
        **extra,
    }
    logger.info(json.dumps(payload, ensure_ascii=False, default=str))


def _load_phase(module: str, function: str) -> Any:
    return getattr(importlib.import_module(module), function)


def _resume_offset(spec: Any, cursor: str, state: MaintenanceState) -> int:
    """Resume from the earliest incomplete phase of a truncated previous run."""
    offset = int(cursor or 0)
    report = state.report or {}
    if offset <= 0 or offset > len(spec.phases) or not report.get("truncated"):
        return offset
    budget_failed = {
        str(item.get("phase") or "")
        for item in report.get("error_items") or []
        if item.get("reason_code") == "budget_exceeded"
    }
    results = {
        str(item.get("phase") or ""): item.get("result")
        for item in report.get("phases") or []
    }
    for index, name in enumerate(spec.phases[:offset]):
        result = results.get(name)
        if name in budget_failed or (
            isinstance(result, dict)
            and result.get("truncated")
            and not result.get("result_omitted")
        ):
            return index
    return offset


def _phase_resume_cursor(state: MaintenanceState, name: str) -> str:
    report = state.report or {}
    if not report.get("truncated"):
        return ""
    for item in report.get("phases") or []:
        if item.get("phase") == name and isinstance(item.get("result"), dict):
            result = item["result"]
            nested = result.get("compressed")
            cursor = result.get("next_cursor") or (
                nested.get("next_cursor") if isinstance(nested, dict) else ""
            )
            return str(cursor or "")
    return ""


def _idempotency_key(
    adapter: str,
    *,
    cursor: str,
    phase: str,
    dry_run: bool,
    context: Any,
    params: dict[str, Any],
) -> str:
    explicit = str(params.get("idempotency_key") or "")
    if not explicit:
        return ""
    scope = getattr(context, "scope_id", "") or ""
    return f"{adapter}|{cursor}|{phase}|{int(dry_run)}|{scope}|{explicit}"


def run_maintenance(
    adapter: str,
    *,
    context: Any = None,
    dry_run: bool = False,
    cursor: str = "",
    phase: str = "",
    trace_id: str = "",
    params: dict[str, Any] | None = None,
) -> MaintenanceReport:
    """Run one adapter's phases under a shared lease, budget and cursor."""
    register_defaults()
    spec = adapter_spec(adapter)
    trace_id = trace_id or new_trace_id()
    start = time.monotonic()
    params = dict(params or {})
    params.setdefault("trace_id", trace_id)
    key = _idempotency_key(
        adapter,
        cursor=cursor,
        phase=phase,
        dry_run=dry_run,
        context=context,
        params=params,
    )
    path = state_path(adapter, context)
    report = MaintenanceReport(adapter=adapter, trace_id=trace_id)
    with file_lock(path.with_suffix(".lock"), timeout=0, blocking=False):
        state = read_state(
            adapter,
            context,
            on_corrupt=lambda _path: _emit(
                "maintenance.phase.fail",
                trace_id=trace_id,
                adapter=adapter,
                phase="",
                status="failed",
                reason_code="state_corrupt",
            ),
        )
        if (
            key
            and state.status == "ok"
            and state.idempotency_key == key
            and not dry_run
        ):
            report.idempotent = True
            saved = state.report or {}
            report.phases = list(saved.get("phases") or [])
            report.error_items = list(saved.get("error_items") or [])
            report.next_cursor = str(saved.get("next_cursor") or state.cursor or "")
            report.truncated = bool(saved.get("truncated"))
            report.elapsed_ms = int((time.monotonic() - start) * 1000)
            return report
        auto_resumed = False
        if (
            not cursor
            and state.cursor
            and (state.status != "ok" or (state.report or {}).get("truncated"))
        ):
            cursor = state.cursor
            auto_resumed = True
        try:
            offset = int(cursor or 0)
            if offset < 0 or offset > len(spec.phases):
                raise ValueError(f"invalid cursor: {cursor}")
        except ValueError as exc:
            report.status = "failed"
            report.error_items.append(
                {"phase": "", "reason_code": "cursor_invalid", "error": str(exc)}
            )
            _emit(
                "maintenance.phase.fail",
                trace_id=trace_id,
                adapter=adapter,
                phase="",
                status="failed",
            )
            report.elapsed_ms = int((time.monotonic() - start) * 1000)
            return report
        if phase and phase not in spec.phases:
            report.status = "failed"
            report.error_items.append(
                {
                    "phase": phase,
                    "reason_code": "cursor_invalid",
                    "error": "unknown phase",
                }
            )
            _emit(
                "maintenance.phase.fail",
                trace_id=trace_id,
                adapter=adapter,
                phase=phase,
                status="failed",
            )
            report.elapsed_ms = int((time.monotonic() - start) * 1000)
            return report

        if auto_resumed:
            offset = _resume_offset(spec, cursor, state)
        selected = [phase] if phase else list(spec.phases[offset:])
        deadline = start + spec.budget_seconds
        for position, name in enumerate(selected):
            phase_info = phase_spec(name)
            if monotonic() >= deadline:
                report.truncated = True
                report.next_cursor = str(spec.phases.index(name))
                _emit(
                    "maintenance.phase.skip",
                    trace_id=trace_id,
                    adapter=adapter,
                    phase=name,
                    status="budget_exceeded",
                )
                break
            _emit(
                "maintenance.phase.start",
                trace_id=trace_id,
                adapter=adapter,
                phase=name,
                status="running",
            )
            phase_start = monotonic()
            phase_params = dict(params)
            phase_params["deadline"] = min(
                deadline, phase_start + phase_info.budget_seconds
            )
            if position == 0 and "phase_cursor" not in phase_params:
                phase_params["phase_cursor"] = _phase_resume_cursor(state, name)
            try:
                fn = _load_phase(phase_info.module, phase_info.function)
                result = fn(phase_params, dry_run=dry_run, context=context)
                elapsed_ms = int((monotonic() - phase_start) * 1000)
                cooperative_stop = isinstance(result, dict) and bool(
                    result.get("truncated")
                )
                if (
                    isinstance(result, dict)
                    and result.get("budget_exceeded")
                    and not cooperative_stop
                ):
                    report.next_cursor = str(spec.phases.index(name))
                    report.error_items.append(
                        {
                            "phase": name,
                            "reason_code": "budget_exceeded",
                            "error": str(
                                result.get("error") or "phase budget exceeded"
                            ),
                        }
                    )
                    _emit(
                        "maintenance.phase.skip",
                        trace_id=trace_id,
                        adapter=adapter,
                        phase=name,
                        status="budget_exceeded",
                    )
                    break
                if (
                    not cooperative_stop
                    and elapsed_ms > phase_info.budget_seconds * 1000
                ):
                    raise TimeoutError(f"phase budget exceeded: {name}")
                report.phases.append(
                    {
                        "phase": name,
                        "status": "ok",
                        "elapsed_ms": elapsed_ms,
                        "result": result,
                    }
                )
                _emit(
                    "maintenance.phase.finish",
                    trace_id=trace_id,
                    adapter=adapter,
                    phase=name,
                    status="ok",
                    elapsed_ms=elapsed_ms,
                )
                if cooperative_stop:
                    report.truncated = True
                    report.next_cursor = str(spec.phases.index(name))
                    following = selected[position + 1 :]
                    if following:
                        _emit(
                            "maintenance.phase.skip",
                            trace_id=trace_id,
                            adapter=adapter,
                            phase=following[0],
                            status="budget_exceeded",
                        )
                    break
            except Exception as exc:  # noqa: BLE001 - one phase failure must not block others
                elapsed_ms = int((monotonic() - phase_start) * 1000)
                reason_code = (
                    "budget_exceeded"
                    if isinstance(exc, TimeoutError)
                    else "phase_failed"
                )
                item = {
                    "phase": name,
                    "reason_code": reason_code,
                    "error": str(exc)[:400],
                }
                report.error_items.append(item)
                report.phases.append(
                    {"phase": name, "status": "failed", "elapsed_ms": elapsed_ms}
                )
                _emit(
                    "maintenance.phase.fail",
                    trace_id=trace_id,
                    adapter=adapter,
                    phase=name,
                    status="failed",
                    elapsed_ms=elapsed_ms,
                )
        report.status = "partial" if (report.error_items or report.truncated) else "ok"
        report.elapsed_ms = int((monotonic() - start) * 1000)
        if not dry_run:
            write_state(
                MaintenanceState(
                    adapter=adapter,
                    cursor=report.next_cursor,
                    status=report.status,
                    idempotency_key=key,
                    report=report.to_dict(),
                ),
                context=context,
                locked=True,
            )
        return report
