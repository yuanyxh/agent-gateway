"""Offline sequence replay: sample seeds, walk paths, reinforce what holds."""

from __future__ import annotations

import json
import time
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from agent_gateway.core import config, prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import graph_index, network, store

logger = setup_logging("server")


@dataclass(frozen=True)
class ReplaySettings:
    default_calls: int
    default_seconds: float
    width: int
    hops: int
    reinforce_delta: float
    seed_scan_limit: int
    infer_weight: float
    infer_accept_weight: float
    infer_days: int

    @classmethod
    def from_config(cls, context: TenantContext) -> ReplaySettings:
        return cls(
            default_calls=int(
                config.yaml_value("memory.replay.defaultCalls", 40, context=context)
            ),
            default_seconds=float(
                config.yaml_value("memory.replay.defaultSeconds", 1200, context=context)
            ),
            width=int(config.yaml_value("memory.replay.width", 5, context=context)),
            hops=int(config.yaml_value("memory.replay.hops", 4, context=context)),
            reinforce_delta=float(
                config.yaml_value("memory.replay.reinforceDelta", 0.05, context=context)
            ),
            seed_scan_limit=int(
                config.yaml_value("memory.replay.seedScanLimit", 500, context=context)
            ),
            infer_weight=float(
                config.yaml_value("memory.replay.inferWeight", 0.35, context=context)
            ),
            infer_accept_weight=float(
                config.yaml_value(
                    "memory.replay.inferAcceptWeight", 0.6, context=context
                )
            ),
            infer_days=int(
                config.yaml_value("memory.replay.inferDays", 14, context=context)
            ),
        )


def _settings(context: TenantContext | None) -> ReplaySettings:
    ctx = context if context is not None else TenantContext.default_local()
    return ReplaySettings.from_config(ctx)


def sample_seeds(
    *,
    limit: int | None = None,
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> list[dict[str, Any]]:
    now = now or datetime.now()
    settings = _settings(context)
    resolved_limit = settings.default_calls if limit is None else limit
    scope = network.resolve_network_scope(network_scope, context=context)
    neuron_clause, neuron_params = network._network_filter(scope, alias="n")
    neuron_sql = f" AND {neuron_clause}" if neuron_clause else ""
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT n.neuron_id, n.importance, COALESCE(MAX(a.strength), 0.0), "
            "COALESCE(MAX(a.last_activated_at), n.created_at) "
            "FROM neurons n "
            "LEFT JOIN neuron_members m ON m.neuron_id = n.neuron_id "
            "LEFT JOIN memory_activation a ON a.node_id = m.memory_id "
            f"WHERE n.status='active'{neuron_sql} AND EXISTS ("
            "SELECT 1 FROM synapses s WHERE s.status='active' "
            "AND (s.from_neuron = n.neuron_id OR s.to_neuron = n.neuron_id)) "
            "GROUP BY n.neuron_id "
            f"ORDER BY n.importance DESC LIMIT {max(1, int(settings.seed_scan_limit))}",
            neuron_params,
        ).fetchall()
    scored = []
    for neuron_id, importance, strength, last_at in rows:
        novelty = 1.0 - min(1.0, float(strength or 0.0))
        weight = (1.0 + float(importance or 0.0)) * (0.2 + novelty)
        scored.append((weight, str(neuron_id)))
    scored.sort(reverse=True)
    return [
        {"neuron_id": neuron_id, "score": round(weight, 4)}
        for weight, neuron_id in scored[: max(1, resolved_limit)]
    ]


def walk_sequences(
    index: graph_index.GraphIndex,
    seed: str,
    *,
    width: int | None = None,
    hops: int | None = None,
    context: TenantContext | None = None,
) -> list[list[str]]:
    settings = _settings(context)
    resolved_width = settings.width if width is None else width
    resolved_hops = settings.hops if hops is None else hops
    result = index.expand(seed, hops=resolved_hops, limit=resolved_width)
    sequences = [[seed, item["neuron_id"]] for item in result["neurons"]]
    for item in result["neurons"]:
        path = item.get("path") or []
        if len(path) > 2:
            sequences.append(path)
    bounded = sequences[:resolved_width]  # overfit-allow: 有界扩展
    return bounded


def propose_inference(path: list[str]) -> dict[str, Any] | None:
    steps = [str(step) for step in path if step]
    if len(steps) < 3 or steps[0] == steps[-1]:
        return None
    left, right = sorted((steps[0], steps[-1]))
    return {
        "left": left,
        "right": right,
        "reason": f"co_activated:{len(steps) - 1}hops",
    }


def parse_replay(raw: str) -> dict[str, Any]:
    parsed = llm_client.parse_json(raw)
    if not isinstance(parsed, dict):
        return {"reinforce": [], "parse_failed": True}
    data: dict[str, Any] = parsed
    reinforce = [
        [str(step) for step in path]
        for path in data.get("reinforce") or []
        if isinstance(path, list) and len(path) >= 2
    ]
    return {"reinforce": reinforce, "parse_failed": False}


def _title(connection: sqlite3.Connection, neuron_id: str) -> str:
    row = connection.execute(
        "SELECT title, summary FROM neurons WHERE neuron_id=?", (neuron_id,)
    ).fetchone()
    return str((row[0] if row else "") or (row[1] if row else "") or neuron_id)


def calls_today(
    db_path: str | None = None,
    *,
    today: datetime | None = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    day = (today or datetime.now()).date().isoformat()
    scope = network.resolve_network_scope(network_scope)
    clause, clause_params = network._network_filter(scope)
    network_sql = f" AND {clause}" if clause else ""
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT metadata FROM replay_runs WHERE substr(started_at, 1, 10)=?"
            f"{network_sql}",
            (day, *clause_params),
        ).fetchall()
    total = 0
    for (raw,) in rows:
        try:
            total += int((json.loads(raw or "{}") or {}).get("calls") or 0)
        except (TypeError, ValueError):
            continue
    return total


async def run_replay(
    *,
    db_path: str | None = None,
    budget_calls: int | None = None,
    budget_seconds: float | None = None,
    deadline: float | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> dict[str, Any]:
    if not config.memory_brain_replay(context):
        return {"sampled": 0, "reinforced": 0, "stopped": "disabled"}
    if not llm_client.is_configured():
        return {"sampled": 0, "reinforced": 0, "stopped": "no_llm"}
    settings = _settings(context)
    scope = network.resolve_network_scope(network_scope, context=context)
    call_budget = settings.default_calls if budget_calls is None else budget_calls
    second_budget = (
        settings.default_seconds if budget_seconds is None else budget_seconds
    )
    spent = calls_today(db_path, network_scope=scope)
    remaining = max(0, int(call_budget) - spent)
    if remaining <= 0:
        return {
            "sampled": 0,
            "reinforced": 0,
            "inferred": 0,
            "stopped": "daily_budget",
            "spent": spent,
        }
    started = time.monotonic()
    run_id = f"rp_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"
    seeds = sample_seeds(
        limit=max(10, remaining * 2),
        db_path=db_path,
        context=context,
        network_scope=scope,
    )
    index = graph_index.current(db_path, network_scope=scope)
    calls = 0
    reinforced = 0
    inferred = 0
    failed = 0
    stopped = "done"
    with store.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO replay_runs (run_id, kind, started_at, sampled, "
            "network_id, scope_id) VALUES (?, 'daily', ?, ?, ?, ?)",
            (
                run_id,
                datetime.now().isoformat(),
                len(seeds),
                scope.network_id,
                scope.scope_id,
            ),
        )
    expired = 0
    try:
        for seed in seeds:
            if calls >= remaining:
                stopped = "budget"
                break
            if time.monotonic() - started > second_budget:
                stopped = "time"
                break
            if deadline is not None and time.monotonic() >= deadline:
                stopped = "time"
                break
            sequences = walk_sequences(index, seed["neuron_id"], context=context)
            if not sequences:
                continue
            with store.connect(db_path) as connection:
                lines = [
                    " -> ".join(f"{step}|{_title(connection, step)}" for step in path)
                    for path in sequences
                ]
            prompt = prompt_loader.prompt(
                "replay_sequence",
                current=_title_connection(db_path, seed["neuron_id"]),
                sequences_text="\n".join(f"- {line}" for line in lines),
            )
            calls += 1
            try:
                raw = await llm_client.achat(
                    prompt,
                    temperature=0.1,
                    disable_thinking=True,
                    retry=llm_client.BACKGROUND_RETRY,
                    label="Sequence replay failed",
                )
            except Exception as error:  # noqa: BLE001 - one seed must not stop replay
                logger.warning(f"[replay] {seed['neuron_id']} failed: {error}")
                failed += 1
                continue
            parsed = parse_replay(str(raw or ""))
            if parsed["parse_failed"]:
                failed += 1
                continue
            for path in parsed["reinforce"]:
                reinforced += _reinforce_path(path, db_path=db_path, context=context)
                proposal = propose_inference(path)
                if proposal is None:
                    continue
                action = write_inference(
                    proposal["left"],
                    proposal["right"],
                    run_id=run_id,
                    reason=proposal["reason"],
                    db_path=db_path,
                    context=context,
                    network_scope=scope,
                )
                if action == "inserted":
                    inferred += 1
        expired = expire_inferences(
            db_path=db_path, context=context, network_scope=scope
        )
    finally:
        with store.connect(db_path) as connection:
            connection.execute(
                "UPDATE replay_runs SET ended_at=?, reinforced=?, metadata=? "
                "WHERE run_id=?",
                (
                    (now or datetime.now()).isoformat(),
                    reinforced,
                    f'{{"calls": {calls}, "failed": {failed}, "stopped": "{stopped}", '
                    f'"inferred": {inferred}, "expired": {expired}}}',
                    run_id,
                ),
            )
    return {
        "run_id": run_id,
        "sampled": len(seeds),
        "calls": calls,
        "reinforced": reinforced,
        "inferred": inferred,
        "expired": expired,
        "failed": failed,
        "stopped": stopped,
    }


def _title_connection(db_path: str | None, neuron_id: str) -> str:
    with store.connect(db_path) as connection:
        return _title(connection, neuron_id)


def write_inference(
    left: str,
    right: str,
    *,
    run_id: str,
    reason: str = "",
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> str:
    now = now or datetime.now()
    settings = _settings(context)
    scope = network.resolve_network_scope(network_scope, context=context)
    pair = sorted((left, right))
    if pair[0] == pair[1]:
        return "skipped"
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT synapse_id FROM synapses WHERE from_neuron=? AND to_neuron=?",
            pair,
        ).fetchone()
        if row is not None:
            return "exists"
        network._ensure_network_connection(connection, scope)
        connection.execute(
            "INSERT INTO synapses (from_neuron, to_neuron, weight, base_weight, "
            "relation, kind, inferred, status, created_at, updated_at, metadata, "
            "network_id, scope_id, cross_scope) "
            "VALUES (?, ?, ?, ?, 'inferred', 'inferred', 1, 'active', ?, ?, ?, ?, ?, 0)",
            (
                pair[0],
                pair[1],
                settings.infer_weight,
                settings.infer_weight,
                now.isoformat(),
                now.isoformat(),
                f'{{"run_id": "{run_id}", "reason": "{reason}"}}',
                scope.network_id,
                scope.scope_id,
            ),
        )
    return "inserted"


def expire_inferences(
    *,
    days: int | None = None,
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    settings = _settings(context)
    resolved_days = settings.infer_days if days is None else days
    cutoff = (
        (now or datetime.now()) - timedelta(days=max(1, int(resolved_days)))
    ).isoformat()
    scope = network.resolve_network_scope(network_scope, context=context)
    clause, clause_params = network._network_filter(scope)
    network_sql = f" AND {clause}" if clause else ""
    with store.connect(db_path) as connection:
        return connection.execute(
            "UPDATE synapses SET status='archived', updated_at=? "
            "WHERE inferred=1 AND status='active' AND created_at < ?"
            f"{network_sql}",
            (datetime.now().isoformat(), cutoff, *clause_params),
        ).rowcount


def decide_inference(
    synapse_id: int,
    *,
    accept: bool,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> bool:
    weight = _settings(context).infer_accept_weight
    with store.connect(db_path) as connection:
        if accept:
            cursor = connection.execute(
                "UPDATE synapses SET inferred=0, kind='assoc', weight=?, updated_at=? "
                "WHERE synapse_id=?",
                (weight, datetime.now().isoformat(), int(synapse_id)),
            )
        else:
            cursor = connection.execute(
                "UPDATE synapses SET status='archived', updated_at=? WHERE synapse_id=?",
                (datetime.now().isoformat(), int(synapse_id)),
            )
    return cursor.rowcount > 0


def _reinforce_path(
    path: list[str],
    *,
    db_path: str | None,
    context: TenantContext | None = None,
) -> int:
    updated = 0
    delta = _settings(context).reinforce_delta
    for left, right in zip(path, path[1:]):
        pair = sorted((left, right))
        with store.connect(db_path) as connection:
            row = connection.execute(
                "SELECT synapse_id FROM synapses WHERE from_neuron=? AND to_neuron=?",
                (pair[0], pair[1]),
            ).fetchone()
        if row is None:
            continue
        from agent_gateway.services.memory import strength

        strength.reinforce_synapse(
            int(row[0]), delta=delta, db_path=db_path, context=context
        )
        updated += 1
    return updated
