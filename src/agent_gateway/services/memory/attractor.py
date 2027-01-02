"""Inhibitory attractor over neuron synapses.

Each round keeps the top-k activations, applies signed weights, and prunes by a
relative threshold so a chain does not die just because absolute values decayed.
Hub nodes restart activation, which is what lets a five-hop chain keep going.
"""

from __future__ import annotations

import os
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import graph_index, network, store
from agent_gateway.services.retrieval import tuning

_degree_cache: dict[tuple[Any, ...], dict[str, int]] = {}


def _degrees(db_path: str | None, network_scope: Any = None) -> dict[str, int]:
    from agent_gateway.core.scope import (
        current_scope_filter,
        legacy_unscoped_visible,
    )
    from agent_gateway.core.tenant import current_tenant_context

    path = db_path or str(store.graph_db_path())
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0.0
    filt = current_scope_filter()
    ctx = current_tenant_context()
    scopes = tuple(filt.readable_scope_ids) if filt is not None else ()
    scope_key = ",".join(scopes)
    tenant_key = str(ctx.tenant_id) if ctx is not None else ""
    resolved = network.resolve_network_scope(network_scope)
    key = (path, mtime, tenant_key, scope_key, resolved.network_id)
    cached = _degree_cache.get(key)
    if cached is not None:
        return cached
    sql = "SELECT from_neuron, to_neuron FROM synapses WHERE status='active'"
    clause, clause_params = network._network_filter(resolved)
    if clause:
        cross_sql, cross_params = network._cross_scope_filter()
        sql += f" AND ({clause} OR ({cross_sql}))"
        params: list[Any] = [*clause_params, *cross_params]
    else:
        params = []
    if scopes:
        marks = ",".join("?" for _ in scopes)
        if legacy_unscoped_visible():
            sql += f" AND (scope_id IN ({marks}) OR scope_id='')"
        else:
            sql += f" AND scope_id IN ({marks})"
        params.extend(scopes)
    with store.connect(db_path, readonly=True) as connection:
        rows = connection.execute(sql, params).fetchall()
    counts: dict[str, int] = {}
    for left, right in rows:
        counts[left] = counts.get(left, 0) + 1
        counts[right] = counts.get(right, 0) + 1
    _degree_cache[key] = counts
    if len(_degree_cache) > 256:
        _degree_cache.clear()
        _degree_cache[key] = counts
    return counts


def _index(
    db_path: str | None, network_scope: Any = None
) -> graph_index.GraphIndex | None:
    try:
        return graph_index.current(db_path, network_scope=network_scope)
    except Exception:  # noqa: BLE001 - the SQL path stays as the fallback
        return None


def activate(
    seeds: dict[str, float],
    *,
    db_path: str | None = None,
    network_scope: Any = None,
    steps: int | None = None,
    k: int | None = None,
    alpha: float | None = None,
    beta: float | None = None,
    gamma: float | None = None,
    relative: float | None = None,
    restart: float | None = None,
    floor: float | None = None,
    hub_degree: int | None = None,
    edges_per_neuron: int | None = None,
    max_active: int | None = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    resolved_network = network.resolve_network_scope(network_scope, context=context)
    steps = (
        tuning.int_value("attractor.steps", 10, context=context)
        if steps is None
        else steps
    )
    k = tuning.int_value("attractor.topK", 32, context=context) if k is None else k
    alpha = (
        tuning.float_value("attractor.alpha", 0.35, context=context)
        if alpha is None
        else alpha
    )
    beta = (
        tuning.float_value("attractor.beta", 0.55, context=context)
        if beta is None
        else beta
    )
    gamma = (
        tuning.float_value("attractor.gamma", 0.10, context=context)
        if gamma is None
        else gamma
    )
    relative = (
        tuning.float_value("attractor.relative", 0.02, context=context)
        if relative is None
        else relative
    )
    restart = (
        tuning.float_value("attractor.restart", 0.6, context=context)
        if restart is None
        else restart
    )
    floor = (
        tuning.float_value("attractor.floor", 0.005, context=context)
        if floor is None
        else floor
    )
    hub_degree = (
        tuning.int_value("attractor.hubDegree", 8, context=context)
        if hub_degree is None
        else hub_degree
    )
    edges_per_neuron = (
        tuning.int_value("attractor.edgesPerNeuron", 8, context=context)
        if edges_per_neuron is None
        else edges_per_neuron
    )
    max_active = (
        tuning.int_value("attractor.maxActive", 200, context=context)
        if max_active is None
        else max_active
    )
    convergence_delta = tuning.float_value(
        "attractor.convergenceDelta", 0.01, context=context
    )
    activation = {
        str(key): float(value) for key, value in seeds.items() if key and value > 0
    }
    empty = {"activated": [], "rounds": 0, "converged": True, "budget_exhausted": False}
    if not activation:
        return empty
    peak = max(activation.values())
    activation = {key: value / peak for key, value in activation.items()}
    source = dict(activation)
    index = _index(db_path, resolved_network)
    degrees = _degrees(db_path, resolved_network) if index is None else {}
    rounds = 0
    converged = False
    budget_hit = False
    for step in range(max(1, steps)):
        rounds = step + 1
        frontier = sorted(activation.items(), key=lambda item: -item[1])[: max(1, k)]
        if index is None:
            links = network.synapses_of_many(
                [neuron_id for neuron_id, _ in frontier],
                limit=edges_per_neuron,
                db_path=db_path,
                network_scope=resolved_network,
            )
        else:
            links = {
                neuron_id: index.neighbors(neuron_id, limit=edges_per_neuron)
                for neuron_id, _ in frontier
            }
        incoming: dict[str, float] = {}
        for neuron_id, value in frontier:
            for link in links.get(neuron_id, []):
                other = str(link.get("other") or "")
                if not other:
                    continue
                polarity = int(link.get("polarity") or 1)
                incoming[other] = incoming.get(other, 0.0) + (
                    polarity * float(link["weight"]) * value
                )
        updated: dict[str, float] = {}
        for neuron_id in set(activation) | set(incoming):
            value = (
                alpha * activation.get(neuron_id, 0.0)
                + beta * incoming.get(neuron_id, 0.0)
                + gamma * source.get(neuron_id, 0.0)
            )
            if value > 0:
                updated[neuron_id] = value
        peak = max(updated.values(), default=0.0)
        if peak <= 0:
            break
        updated = {key: value / peak for key, value in updated.items()}
        kept = {
            key: value
            for key, value in updated.items()
            if value >= relative or key in source
        }
        kept = {key: value for key, value in kept.items() if value >= floor}
        for key in kept:
            degree = index.degree(key) if index is not None else degrees.get(key, 0)
            if degree >= hub_degree:
                kept[key] = max(kept[key], restart)
        if len(kept) > max_active:
            kept = dict(sorted(kept.items(), key=lambda item: -item[1])[:max_active])
            budget_hit = True
        added = set(kept) - set(activation)
        delta = sum(
            abs(kept.get(key, 0.0) - activation.get(key, 0.0))
            for key in set(kept) | set(activation)
        )
        activation = kept
        if not added and delta < convergence_delta:
            converged = True
            break
    ordered = sorted(activation.items(), key=lambda item: -item[1])
    return {
        "activated": [
            {"neuron_id": neuron_id, "activation": round(value, 4)}
            for neuron_id, value in ordered
        ],
        "rounds": rounds,
        "converged": converged,
        "budget_exhausted": budget_hit,
    }
