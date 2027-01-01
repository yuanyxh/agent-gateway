"""Dynamic strength for memories and synapses: decay, reinforcement and unbinding."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.config import cfg_float, cfg_int
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.principal import personal_scope_id
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.memory import forgetting, network, store

logger = setup_logging("server")


@dataclass(frozen=True)
class StrengthTuning:
    strength_half_life_days: float
    synapse_half_life_days: float
    access_reinforce: float
    path_reinforce: float
    coactivate_reinforce: float
    unbind_weight: float
    unbind_days: int
    coactivate_initial_factor: float
    ltd_delta: float
    stability_floor: float
    stability_fallback: float

    @classmethod
    def from_config(cls, context: TenantContext) -> StrengthTuning:
        return cls(
            strength_half_life_days=cfg_float(
                "memory.strength.halfLifeDays", 30, context=context
            ),
            synapse_half_life_days=cfg_float(
                "memory.strength.synapseHalfLifeDays", 90, context=context
            ),
            access_reinforce=cfg_float(
                "memory.strength.accessReinforce", 0.15, context=context
            ),
            path_reinforce=cfg_float(
                "memory.strength.pathReinforce", 0.10, context=context
            ),
            coactivate_reinforce=cfg_float(
                "memory.strength.coactivateReinforce", 0.20, context=context
            ),
            unbind_weight=cfg_float(
                "memory.strength.unbindWeight", 0.15, context=context
            ),
            unbind_days=cfg_int("memory.strength.unbindDays", 60, context=context),
            coactivate_initial_factor=cfg_float(
                "memory.strength.coactivateInitialFactor", 0.3, context=context
            ),
            ltd_delta=cfg_float("memory.strength.ltdDelta", 0.05, context=context),
            stability_floor=cfg_float(
                "memory.strength.stabilityFloor", 1.0, context=context
            ),
            stability_fallback=cfg_float(
                "memory.strength.stabilityFallback", 30.0, context=context
            ),
        )


def _tuning(context: TenantContext | None) -> StrengthTuning:
    ctx = context if context is not None else TenantContext.default_local()
    return StrengthTuning.from_config(ctx)


def _now(value: datetime | None) -> datetime:
    return forgetting.as_utc(value) if value else datetime.now(timezone.utc)


def _bump(current: float, delta: float) -> float:
    return min(1.0, current + delta * (1.0 - current))


def _scope_sql(
    column: str, scope_filter: Any, *, legacy_visible: bool
) -> tuple[str, list[Any]]:
    if scope_filter is None:
        return "", []
    allowed = list(scope_filter.readable_scope_ids)
    if not allowed:
        return " AND 1=0", []
    marks = ",".join("?" for _ in allowed)
    if legacy_visible:
        return f" AND ({column} IN ({marks}) OR {column}='')", [*allowed]
    return f" AND {column} IN ({marks})", [*allowed]


def _resolved_scope_filter(scope_filter: Any) -> Any:
    if scope_filter is not None:
        return scope_filter
    from agent_gateway.core.scope import current_scope_filter

    return current_scope_filter()


def _network_sql(network_scope: network.NetworkScope | None) -> tuple[str, list[Any]]:
    if network_scope is None:
        return "", []
    clause, params = network._network_filter(network_scope)
    return (f" AND {clause}", list(params)) if clause else ("", [])


def _decay_synapses(
    days: float,
    db_path: str | None,
    tuning: StrengthTuning,
    scope_filter: Any = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    from agent_gateway.core.scope import legacy_unscoped_visible

    factor = math.exp(-math.log(2) * days / tuning.synapse_half_life_days)
    scope_sql, scope_params = _scope_sql(
        "scope_id",
        _resolved_scope_filter(scope_filter),
        legacy_visible=legacy_unscoped_visible(),
    )
    network_sql, network_params = _network_sql(network_scope)
    with store.connect(db_path) as connection:
        return connection.execute(
            f"UPDATE synapses SET weight=MAX(0.0, weight*?) "
            f"WHERE status='active'{scope_sql}{network_sql}",
            (factor, *scope_params, *network_params),
        ).rowcount


def apply_decay(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    scope_filter: Any = None,
    network_scope: network.NetworkScope | None = None,
) -> dict[str, Any]:
    now = _now(now)
    tuning = _tuning(context)
    selected = _resolved_scope_filter(scope_filter)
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
        return {"memory_rows": 0, "synapse_rows": 0, "days": 0.0}
    days = forgetting.days_between(last, now)
    if days <= 0:
        return {"memory_rows": 0, "synapse_rows": 0, "days": 0.0}
    if config.memory_brain_forgetting(context):
        result = forgetting.apply_decay_v3(
            now=now,
            db_path=db_path,
            context=context,
            scope_filter=selected,
            network_scope=resolved_network,
        )
        return {
            "memory_rows": result["rows"],
            "synapse_rows": _decay_synapses(
                days, db_path, tuning, selected, resolved_network
            ),
            "days": result["days"],
        }
    from agent_gateway.core.scope import legacy_unscoped_visible

    memory_factor = math.exp(-math.log(2) * days / tuning.strength_half_life_days)
    scope_sql, scope_params = _scope_sql(
        "scope_id", selected, legacy_visible=legacy_unscoped_visible()
    )
    network_sql, network_params = _network_sql(resolved_network)
    with store.connect(db_path) as connection:
        memory_rows = connection.execute(
            f"UPDATE memory_activation SET strength=MAX(0.0, strength*?) "
            f"WHERE 1=1{scope_sql}{network_sql}",
            (memory_factor, *scope_params, *network_params),
        ).rowcount
    synapse_rows = _decay_synapses(days, db_path, tuning, selected, resolved_network)
    network.set_meta(meta_key, now.isoformat(), db_path=db_path)
    return {"memory_rows": memory_rows, "synapse_rows": synapse_rows, "days": days}


def reinforce_memory(
    node_id: str,
    *,
    delta: float | None = None,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> float:
    now = _now(now)
    tuning = _tuning(context)
    resolved_delta = tuning.access_reinforce if delta is None else delta
    with store.connect(db_path) as connection:
        node = connection.execute(
            "SELECT owner_scope_id, visibility_scope_id FROM memory_nodes "
            "WHERE node_id=? LIMIT 1",
            (node_id,),
        ).fetchone()
        if node is None:
            return 0.0
        scope_id = str(node[0] or node[1] or "").strip()
        if not scope_id:
            ctx = context or current_tenant_context() or TenantContext.default_local()
            scope_id = personal_scope_id(ctx.tenant_id, ctx.user_id)
        previous = connection.execute(
            "SELECT stability, difficulty, last_activated_at FROM memory_activation "
            "WHERE node_id=?",
            (node_id,),
        ).fetchone()
        row = connection.execute(
            """
            INSERT INTO memory_activation
              (node_id, strength, tier, activation_count, last_activated_at, scope_id)
            VALUES (?, ?, 'active', 1, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
              strength=MIN(1.0, memory_activation.strength
                           + ? * (1.0 - memory_activation.strength)),
              activation_count=memory_activation.activation_count + 1,
              last_activated_at=excluded.last_activated_at,
              scope_id=CASE WHEN excluded.scope_id != ''
                THEN excluded.scope_id ELSE memory_activation.scope_id END
            RETURNING strength
            """,
            (node_id, resolved_delta, now.isoformat(), scope_id, resolved_delta),
        ).fetchone()
        if config.memory_brain_forgetting(context):
            stability = float(previous[0] or 0.0) if previous else 0.0
            if stability <= 0:
                stability = forgetting.initial_stability(5, context)
            difficulty = float(previous[1] or 0.0) if previous else 0.0
            last_at = previous[2] if previous else now.isoformat()
            elapsed = forgetting.days_between(last_at, now)
            retrievable = forgetting.retrievability(stability, elapsed, context)
            default_difficulty = forgetting.ForgettingTuning.from_config(
                context if context is not None else TenantContext.default_local()
            ).default_difficulty
            grown = forgetting.next_stability(
                stability,
                difficulty or default_difficulty,
                retrievable,
                context=context,
            )
            connection.execute(
                "UPDATE memory_activation SET stability=? WHERE node_id=?",
                (grown, node_id),
            )
    return float(row[0]) if row else 0.0


def reinforce_synapse(
    synapse_id: int,
    *,
    delta: float | None = None,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> float:
    now = _now(now)
    resolved_delta = _tuning(context).path_reinforce if delta is None else delta
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT weight, activation_count FROM synapses WHERE synapse_id=?",
            (synapse_id,),
        ).fetchone()
        if row is None:
            return 0.0
        weight = _bump(float(row[0]), resolved_delta)
        connection.execute(
            "UPDATE synapses SET weight=?, activation_count=?, last_activated_at=?, "
            "updated_at=? WHERE synapse_id=?",
            (weight, int(row[1]) + 1, now.isoformat(), now.isoformat(), synapse_id),
        )
    return weight


def coactivate(
    left_neuron: str,
    right_neuron: str,
    *,
    delta: float | None = None,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> bool:
    if not left_neuron or not right_neuron or left_neuron == right_neuron:
        return False
    now = _now(now)
    tuning = _tuning(context)
    resolved_delta = tuning.coactivate_reinforce if delta is None else delta
    initial = tuning.coactivate_reinforce * tuning.coactivate_initial_factor
    left, right = sorted((left_neuron, right_neuron))
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT synapse_id, weight FROM synapses WHERE from_neuron=? AND to_neuron=?",
            (left, right),
        ).fetchone()
    if row is None:
        return network.upsert_synapse(
            {
                "from_neuron": left,
                "to_neuron": right,
                "weight": initial,
                "base_weight": initial,
                "relation": "coactivation",
            },
            db_path=db_path,
        )
    reinforce_synapse(
        int(row[0]),
        delta=resolved_delta,
        now=now,
        db_path=db_path,
        context=context,
    )
    return True


def reinforce_after_recall(
    items: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    if not config.memory_neuron_enabled(context):
        return {"memories": 0, "synapses": 0}
    now = _now(now)
    memories = 0
    synapses = 0
    seen_memories: set[str] = set()
    seen_synapses: set[int] = set()
    for item in items:
        memory_id = str(item.get("id") or "")
        if memory_id.startswith("notes:"):
            continue
        if memory_id and memory_id not in seen_memories:
            seen_memories.add(memory_id)
            reinforce_memory(memory_id, now=now, db_path=db_path, context=context)
            memories += 1
        for hop in item.get("path") or []:
            if not isinstance(hop, dict):
                continue
            synapse_id = hop.get("synapse_id")
            if not synapse_id or synapse_id in seen_synapses:
                continue
            seen_synapses.add(int(synapse_id))
            reinforce_synapse(
                int(synapse_id), now=now, db_path=db_path, context=context
            )
            synapses += 1
    return {"memories": memories, "synapses": synapses}


def coactivate_recalled(
    items: list[dict[str, Any]],
    *,
    limit: int = 5,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> int:
    """Link neurons returned by one recall; weak edges only, capped per call."""
    if not config.memory_neuron_enabled(context):
        return 0
    neurons: list[str] = []
    seen: set[str] = set()
    for item in items:
        memory_id = str(item.get("id") or "")
        if not memory_id or memory_id.startswith("notes:"):
            continue
        neuron_id = network.neuron_of(memory_id, db_path=db_path)
        if neuron_id and neuron_id not in seen:
            seen.add(neuron_id)
            neurons.append(neuron_id)
        if len(neurons) >= limit:
            break
    pairs = 0
    for left, right in itertools.combinations(neurons, 2):
        if coactivate(left, right, db_path=db_path, context=context):
            pairs += 1
    return pairs


def apply_ltd(
    memory_id: str,
    *,
    delta: float | None = None,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> dict[str, Any]:
    """Weaken the synapses around one memory and halve its stability."""
    now = _now(now)
    tuning = _tuning(context)
    resolved_delta = tuning.ltd_delta if delta is None else delta
    neuron_id = network.neuron_of(memory_id, db_path=db_path)
    if not neuron_id:
        return {"synapses": 0, "stability": 0.0}
    network_sql, network_params = _network_sql(network_scope)
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT synapse_id FROM synapses WHERE status='active' "
            "AND (from_neuron=? OR to_neuron=?)" + network_sql,
            (neuron_id, neuron_id, *network_params),
        ).fetchall()
        for (synapse_id,) in rows:
            connection.execute(
                "UPDATE synapses SET weight=MAX(0.0, weight-?), updated_at=? "
                "WHERE synapse_id=?",
                (resolved_delta, now.isoformat(), synapse_id),
            )
        row = connection.execute(
            "SELECT stability FROM memory_activation WHERE node_id=?", (memory_id,)
        ).fetchone()
        stability = 0.0
        if row is not None:
            stability = max(
                tuning.stability_floor,
                float(row[0] or tuning.stability_fallback) / 2.0,
            )
            connection.execute(
                "UPDATE memory_activation SET stability=? WHERE node_id=?",
                (stability, memory_id),
            )
    return {"synapses": len(rows), "stability": round(stability, 3)}


def unbind_weak(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
    scope_filter: Any = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    from agent_gateway.core.scope import legacy_unscoped_visible

    now = _now(now)
    tuning = _tuning(context)
    cutoff = (now - timedelta(days=tuning.unbind_days)).isoformat()
    scope_sql, scope_params = _scope_sql(
        "scope_id",
        _resolved_scope_filter(scope_filter),
        legacy_visible=legacy_unscoped_visible(),
    )
    network_sql, network_params = _network_sql(network_scope)
    where = (
        "status='active' AND weight<? AND COALESCE(last_activated_at, created_at)<=?"
        f"{scope_sql}{network_sql}"
    )
    with store.connect(db_path) as connection:
        if dry_run:
            return int(
                connection.execute(
                    f"SELECT COUNT(*) FROM synapses WHERE {where}",
                    (
                        tuning.unbind_weight,
                        cutoff,
                        *scope_params,
                        *network_params,
                    ),
                ).fetchone()[0]
            )
        return connection.execute(
            f"UPDATE synapses SET status='archived', updated_at=? WHERE {where}",
            (
                now.isoformat(),
                tuning.unbind_weight,
                cutoff,
                *scope_params,
                *network_params,
            ),
        ).rowcount
