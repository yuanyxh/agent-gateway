"""FSRS-style forgetting: retrievability, stability growth and per-row decay."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from agent_gateway.core.config import cfg_float
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.time_utils import parse_iso_utc
from agent_gateway.services.memory import network, store


@dataclass(frozen=True)
class ForgettingTuning:
    decay_base: float
    gain: float
    min_stability: float
    max_stability: float
    default_stability: float
    default_difficulty: float
    initial_stability_base: float
    initial_stability_span: float

    @classmethod
    def from_config(cls, context: TenantContext) -> ForgettingTuning:
        return cls(
            decay_base=cfg_float("memory.forgetting.decayBase", 0.9, context=context),
            gain=cfg_float("memory.forgetting.gain", 0.8, context=context),
            min_stability=cfg_float(
                "memory.forgetting.minStability", 1.0, context=context
            ),
            max_stability=cfg_float(
                "memory.forgetting.maxStability", 3650.0, context=context
            ),
            default_stability=cfg_float(
                "memory.forgetting.defaultStability", 30.0, context=context
            ),
            default_difficulty=cfg_float(
                "memory.forgetting.defaultDifficulty", 5.0, context=context
            ),
            initial_stability_base=cfg_float(
                "memory.forgetting.initialBase", 3.0, context=context
            ),
            initial_stability_span=cfg_float(
                "memory.forgetting.initialSpan", 12.0, context=context
            ),
        )


def _tuning(context: TenantContext | None) -> ForgettingTuning:
    ctx = context if context is not None else TenantContext.default_local()
    return ForgettingTuning.from_config(ctx)


def retrievability(
    stability: float,
    elapsed_days: float,
    context: TenantContext | None = None,
) -> float:
    tuning = _tuning(context)
    stability = max(tuning.min_stability, float(stability or tuning.default_stability))
    elapsed = max(0.0, float(elapsed_days))
    return math.exp(math.log(tuning.decay_base) * elapsed / stability)


def next_stability(
    stability: float,
    difficulty: float,
    retrievable: float,
    *,
    gain: float | None = None,
    context: TenantContext | None = None,
) -> float:
    tuning = _tuning(context)
    resolved_gain = tuning.gain if gain is None else gain
    base = max(tuning.min_stability, float(stability or tuning.default_stability))
    ease = 1.0 - min(
        1.0, max(0.0, float(difficulty or tuning.default_difficulty)) / 10.0
    )
    grown = base * (1.0 + resolved_gain * (1.0 - retrievable) * (0.5 + 0.5 * ease))
    return min(tuning.max_stability, max(tuning.min_stability, grown))


def initial_stability(importance: int, context: TenantContext | None = None) -> float:
    tuning = _tuning(context)
    return min(
        tuning.max_stability,
        tuning.initial_stability_base
        + tuning.initial_stability_span * max(0, min(10, int(importance))) / 10.0,
    )


def as_utc(value: datetime) -> datetime:
    """Naive values are local wall time (legacy writes); both forms become UTC."""
    return value.astimezone(timezone.utc)


def days_between(start: object, now: datetime) -> float:
    parsed = parse_iso_utc(start)
    if parsed is None:
        return 0.0
    return max(0.0, (as_utc(now) - parsed).total_seconds() / 86400)


def apply_decay_v3(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    scope_filter: Any = None,
    network_scope: Any = None,
) -> dict[str, int | float]:
    now = as_utc(now) if now else datetime.now(timezone.utc)
    tuning = _tuning(context)
    resolved_network = (
        network.resolve_network_scope(network_scope)
        if network_scope is not None
        else None
    )
    meta_key = (
        f"last_decay_at:{resolved_network.network_id}"
        if resolved_network is not None
        else "last_decay_at"
    )
    last = network.get_meta(meta_key, db_path=db_path)
    if not last:
        network.set_meta(meta_key, now.isoformat(), db_path=db_path)
        return {"rows": 0, "days": 0.0}
    days = days_between(last, now)
    if days <= 0:
        return {"rows": 0, "days": 0.0}
    from agent_gateway.core.scope import node_visible

    clause, clause_params = network._network_filter(resolved_network, alias="a")
    network_sql = f" WHERE {clause}" if clause else ""
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT a.node_id, a.strength, a.stability, n.owner_scope_id, "
            "n.visibility_scope_id, n.metadata FROM memory_activation a "
            "LEFT JOIN memory_nodes n ON n.node_id=a.node_id"
            f"{network_sql}",
            clause_params,
        ).fetchall()
        updates = []
        for node_id, strength, stability, owner, visibility, raw_meta in rows:
            if scope_filter is not None:
                node = {
                    "owner_scope_id": str(owner or ""),
                    "visibility_scope_id": str(visibility or ""),
                    "metadata": {},
                }
                if not node_visible(node, scope_filter):
                    continue
            factor = retrievability(
                stability or tuning.default_stability, days, context
            )
            updates.append((max(0.0, float(strength) * factor), node_id))
        if updates:
            connection.executemany(
                "UPDATE memory_activation SET strength=? WHERE node_id=?", updates
            )
    network.set_meta(meta_key, now.isoformat(), db_path=db_path)
    return {"rows": len(updates), "days": days}
