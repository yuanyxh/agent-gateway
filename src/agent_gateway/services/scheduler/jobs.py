"""Scheduler job catalog; every job triggers memory-worker over IPC."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from agent_gateway.core.settings import MemoryTuning
from agent_gateway.core.tenant import TenantContext

JOB_NAMES: tuple[str, ...] = (
    "archive",
    "consolidation",
    "rss_sampler",
    "pending_reconcile",
    "warm_hot",
    "auto_calibrate",
    "anchor_refresh",
    "auto_rejudge",
    "projection_drain",
    "projection_reconcile",
    "projection_scan",
    "backup_cleanup",
)


@dataclass(frozen=True)
class SchedulerJobSpec:
    name: str
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    interval_s: float | None = None
    initial_delay_s: float = 0.0


def rss_interval_seconds() -> int:
    raw = os.environ.get("MCP_RSS_SAMPLE_SECONDS") or "600"
    try:
        value = int(raw)
    except ValueError:
        return 600
    return value


def job_specs(
    context: TenantContext,
    *,
    intervals: dict[str, float | None] | None = None,
    initial_delays: dict[str, float] | None = None,
    selected: list[str] | tuple[str, ...] | None = None,
) -> list[SchedulerJobSpec]:
    tuning = MemoryTuning.from_config(context)
    archive_interval = tuning.archive_interval_hours * 3600
    defaults: dict[str, tuple[str, dict[str, Any], float | None, float]] = {
        "archive": (
            "maintenance.archive",
            {},
            archive_interval if archive_interval > 0 else None,
            300.0,
        ),
        "consolidation": (
            "maintenance.consolidation",
            {"job": "daily"},
            24 * 3600.0,
            900.0,
        ),
        "rss_sampler": (
            "maintenance.rss_sample",
            {},
            float(rss_interval_seconds()) if rss_interval_seconds() > 0 else None,
            0.0,
        ),
        "pending_reconcile": (
            "maintenance.pending_reconcile",
            {},
            1800.0,
            0.0,
        ),
        "warm_hot": ("maintenance.warm_hot", {}, None, 0.0),
        "auto_calibrate": ("maintenance.auto_calibrate", {}, None, 0.0),
        "anchor_refresh": (
            "maintenance.anchor_refresh",
            {},
            3600.0,
            300.0,
        ),
        "auto_rejudge": ("maintenance.auto_rejudge", {}, 3600.0, 900.0),
        "projection_drain": (
            "maintenance.projection_drain",
            {"limit": 100},
            30.0,
            1.0,
        ),
        "projection_reconcile": (
            "maintenance.projection_reconcile",
            {"limit": 500},
            120.0,
            120.0,
        ),
        "projection_scan": (
            "maintenance.projection_scan",
            {"pages": 15},
            300.0,
            60.0,
        ),
        "backup_cleanup": (
            "maintenance.backup_cleanup",
            {},
            24 * 3600.0,
            600.0,
        ),
    }
    overrides_interval = intervals or {}
    overrides_delay = initial_delays or {}
    names = list(selected) if selected is not None else list(JOB_NAMES)
    specs: list[SchedulerJobSpec] = []
    for name in names:
        if name not in defaults:
            continue
        method, params, interval, delay = defaults[name]
        if name in overrides_interval:
            interval = overrides_interval[name]
        if name in overrides_delay:
            delay = float(overrides_delay[name])
        specs.append(
            SchedulerJobSpec(
                name=name,
                method=method,
                params=dict(params),
                interval_s=interval,
                initial_delay_s=max(0.0, delay),
            )
        )
    return specs
