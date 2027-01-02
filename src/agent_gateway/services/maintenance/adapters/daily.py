"""Reinforce phases used by the daily adapter."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.numbers import clamp_float, clamp_int
from agent_gateway.services.maintenance.state import state_path
from agent_gateway.services.memory import (
    consolidate,
    network_build,
    replay,
    schedule_status,
)

SYNAPSE_MIGRATE_LIMIT = 500
SYNAPSE_MAX_BATCHES = 10


def _ctx(context: Any) -> Any:
    return consolidate._ctx(context)


def _now(params: dict[str, Any]) -> datetime | None:
    raw = params.get("now")
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))


def phase_relevance_score(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> int:
    if dry_run:
        return 0

    async def _run() -> int:
        return await asyncio.to_thread(
            consolidate.score_relevance,
            db_path=params.get("db_path"),
            now=_now(params),
            context=_ctx(context),
        )

    return asyncio.run(_run())


def _synapse_network_scope(db_path: str | None, ctx: Any) -> Any:
    """Resolve the network scope from active memory_nodes.owner_scope_id."""
    from agent_gateway.core.principal import (
        personal_scope_id,
        tenant_public_scope_id,
        tenant_scope_id,
    )
    from agent_gateway.core.scope import current_scope_filter, current_scope_ref
    from agent_gateway.services.memory import network, store

    preferred = personal_scope_id(ctx.tenant_id, ctx.user_id) if ctx.user_id else ""
    layer = "" if config.memory_brain_pair_mode(ctx) == "v3" else "hot"
    sql = (
        "SELECT DISTINCT owner_scope_id FROM memory_nodes "
        "WHERE status='active' AND owner_scope_id != ''"
    )
    params: tuple[Any, ...] = ()
    if layer:
        sql += " AND layer=?"
        params = (layer,)
    sql += " ORDER BY owner_scope_id"
    with store.connect(db_path, readonly=True) as connection:
        owners = [str(row[0]) for row in connection.execute(sql, params).fetchall()]
    if preferred and preferred in owners:
        scope_id = preferred
    else:
        tenant_scope = tenant_scope_id(ctx.tenant_id)
        public_scope = tenant_public_scope_id(ctx.tenant_id)
        bound = current_scope_ref()
        scope_filter = current_scope_filter()
        readable: set[str] = set()
        if bound is not None and bound.tenant_id == ctx.tenant_id:
            readable.add(bound.scope_id)
        if scope_filter is not None and scope_filter.tenant_id == ctx.tenant_id:
            readable.update(scope_filter.readable_scope_ids)
        candidates = [
            owner
            for owner in owners
            if owner in (tenant_scope, public_scope, preferred) or owner in readable
        ]
        if not candidates and ctx.tenant_id == "local":
            candidates = [owner for owner in owners if owner.startswith("personal:")]
        if sum(1 for owner in candidates if owner.startswith("personal:")) > 1:
            raise ValueError(
                "ambiguous personal scope owners; explicit scope mapping required"
            )
        scope_id = (
            candidates[0]
            if candidates
            else (network.resolve_network_scope(context=ctx).scope_id)
        )
    return network.NetworkScope.for_scope(ctx.tenant_id, scope_id)


def _uses_legacy_neuron_ids(db_path: str | None, scope_id: str) -> bool:
    from agent_gateway.services.memory import store

    with store.connect(db_path, readonly=True) as connection:
        legacy = int(
            connection.execute(
                "SELECT count(*) FROM neurons WHERE neuron_id LIKE 'ep_%' "
                "OR neuron_id LIKE 'solo:%'"
            ).fetchone()[0]
        )
        prefixed = int(
            connection.execute(
                "SELECT count(*) FROM neurons WHERE neuron_id LIKE ?",
                (f"{scope_id}:%",),
            ).fetchone()[0]
        )
    return bool(legacy) and prefixed == 0


def _synapse_cursor_path(context: Any) -> Path:
    return state_path("daily", context).parent / "synapse-build-cursor.json"


def _read_synapse_cursors(path: Path) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    cursors = payload.get("cursors")
    if isinstance(cursors, dict):
        return {str(key): str(value or "") for key, value in cursors.items()}
    legacy_key = str(payload.get("key") or "")
    if legacy_key:
        return {legacy_key: str(payload.get("cursor") or "")}
    return {}


def _read_synapse_cursor(path: Path, key: str) -> str:
    return _read_synapse_cursors(path).get(key, "")


def _write_synapse_cursor(path: Path, key: str, cursor: str) -> None:
    from agent_gateway.core.platform import file_lock, private_file

    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock"), timeout=5.0):
        cursors = _read_synapse_cursors(path)
        cursors[key] = cursor
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.touch()
        private_file(tmp)
        tmp.write_text(json.dumps({"cursors": cursors}), encoding="utf-8")
        os.replace(tmp, path)


def phase_synapse_build(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}

    async def _run() -> dict[str, Any]:
        ctx = _ctx(context)
        db_path = params.get("db_path")
        if not config.memory_neuron_enabled(ctx):
            return {"skipped": "neuron_disabled"}
        deadline = params.get("deadline")
        try:
            deadline = float(deadline) if deadline not in (None, "") else None
        except (TypeError, ValueError):
            deadline = None
        migrated: dict[str, Any] = {}
        cursor = ""

        def _expired() -> bool:
            return deadline is not None and monotonic() >= deadline

        def _stop() -> dict[str, Any]:
            return {
                "migrated": migrated,
                "next_cursor": cursor,
                "truncated": True,
            }

        if _expired():
            return {
                "truncated": True,
                "next_cursor": str(
                    params.get("synapse_cursor") or params.get("phase_cursor") or ""
                ),
            }
        network_scope = await asyncio.to_thread(_synapse_network_scope, db_path, ctx)
        cursor_key = (
            f"{ctx.tenant_id}|{network_scope.scope_id}|{network_scope.network_id}"
        )
        cursor_path = _synapse_cursor_path(context)
        phase_cursor = str(params.get("phase_cursor") or "")
        if "synapse_cursor" in params:
            cursor = str(params.get("synapse_cursor") or "")
        elif phase_cursor:
            cursor = phase_cursor
        else:
            cursor = _read_synapse_cursor(cursor_path, cursor_key)
        limit = clamp_int(params.get("synapse_limit"), SYNAPSE_MIGRATE_LIMIT, 1, 10000)
        max_batches = clamp_int(
            params.get("synapse_max_batches"), SYNAPSE_MAX_BATCHES, 1, 1000
        )
        first_batch = True
        for _batch in range(max_batches):
            if _expired():
                break
            result = await asyncio.to_thread(
                network_build.migrate_network,
                db_path=db_path,
                apply=True,
                now=_now(params),
                context=ctx,
                network_scope=network_scope,
                limit=limit,
                cursor=cursor,
                group_scope_id=(
                    ""
                    if _uses_legacy_neuron_ids(db_path, network_scope.scope_id)
                    else None
                ),
            )
            if first_batch:
                migrated = dict(result)
                first_batch = False
            else:
                for key in ("nodes", "neurons", "members", "solo"):
                    migrated[key] = int(migrated.get(key) or 0) + int(
                        result.get(key) or 0
                    )
                skipped = migrated.get("skipped")
                extra_skipped = result.get("skipped")
                if isinstance(skipped, list) and isinstance(extra_skipped, list):
                    skipped.extend(extra_skipped)
                migrated["remaining"] = result.get("remaining")
            cursor = str(result.get("next_cursor") or "")
            if not result.get("truncated") or not cursor:
                cursor = ""
                break
        migrated["truncated"] = bool(cursor)
        migrated["next_cursor"] = cursor
        _write_synapse_cursor(cursor_path, cursor_key, cursor)
        if _expired():
            return _stop()
        if config.memory_neuron_maintenance_enabled(ctx):
            if _expired():
                return _stop()
            migrated["reconciled"] = await asyncio.to_thread(
                network_build.reconcile_network, db_path=db_path, context=ctx
            )
        if not config.memory_neuron_build_enabled(ctx):
            return {
                "migrated": migrated,
                "next_cursor": cursor,
                "truncated": bool(cursor),
                "skipped": "build_disabled",
            }
        if _expired():
            return _stop()
        built = await network_build.build_synapse_candidates(
            db_path=db_path,
            since=params.get("since", ""),
            llm_limit=config.memory_neuron_llm_pairs(ctx),
            concurrency=config.memory_neuron_review_concurrency(ctx),
            pair_mode=config.memory_brain_pair_mode(ctx),
            sparse_floor=config.memory_brain_sparse_floor(ctx),
            context=ctx,
        )
        if _expired():
            return _stop()
        written = await asyncio.to_thread(
            network_build.write_synapses,
            built["decisions"],
            db_path=db_path,
            context=ctx,
        )
        return {
            "migrated": migrated,
            "next_cursor": cursor,
            "truncated": bool(cursor),
            "pairs": len(built["pairs"]),
            "written": written,
            "calls": built.get("calls", 0),
            "budget_exhausted": built.get("budget_exhausted", False),
            "llm_skipped": built.get("llm_skipped", False),
            "vector_unavailable": built.get("vector_unavailable", False),
        }

    return asyncio.run(_run())


def phase_bridge_write(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run or not config.memory_neuron_enabled(_ctx(context)):
        return {"skipped": "dry_run" if dry_run else "neuron_disabled"}

    async def _run() -> dict[str, Any]:
        ctx = _ctx(context)
        db_path = params.get("db_path")
        components = await asyncio.to_thread(
            network_build.bridge_components, db_path, context=ctx
        )
        written = await asyncio.to_thread(
            network_build.write_bridges, components, db_path=db_path
        )
        return {"bridges": written}

    return asyncio.run(_run())


def phase_orphan_sweep(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run or not config.memory_neuron_enabled(_ctx(context)):
        return {"skipped": "dry_run" if dry_run else "neuron_disabled"}
    return asyncio.run(
        consolidate._sweep_orphans(
            db_path=params.get("db_path"),
            pair_mode=config.memory_brain_pair_mode(_ctx(context)),
            context=_ctx(context),
        )
    )


def phase_relation_sample(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}

    async def _run() -> dict[str, Any]:
        ctx = _ctx(context)
        sample = await asyncio.to_thread(
            consolidate.sample_relations,
            db_path=params.get("db_path"),
            now=_now(params),
            sample_size=params.get("sample_size"),
            context=ctx,
        )
        return {key: value for key, value in sample.items() if key != "rows"}

    return asyncio.run(_run())


def phase_cluster_compress(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}

    async def _run() -> dict[str, Any]:
        from agent_gateway.services.maintenance.registry import (
            CLUSTER_COMPRESS_BATCH_SIZE,
            CLUSTER_COMPRESS_CLUSTER_TIMEOUT_S,
        )

        ctx = _ctx(context)
        sampled = await asyncio.to_thread(
            consolidate.sample_relations,
            db_path=params.get("db_path"),
            now=_now(params),
            sample_size=params.get("sample_size"),
            context=ctx,
        )
        compressed = await consolidate.compress_clusters_batched(
            sampled["clusters"],
            sampled["rows"],
            now=_now(params),
            db_path=params.get("db_path"),
            context=ctx,
            cursor=clamp_int(params.get("phase_cursor"), 0, 0, 1_000_000),
            batch_size=clamp_int(
                params.get("cluster_batch_size"), CLUSTER_COMPRESS_BATCH_SIZE, 1, 1000
            ),
            deadline=params.get("deadline"),
            cluster_timeout_s=clamp_float(
                params.get("cluster_timeout_s"),
                float(CLUSTER_COMPRESS_CLUSTER_TIMEOUT_S),
                1.0,
                120.0,
            ),
        )
        merged = (
            0
            if compressed.get("truncated")
            else await consolidate.merge_summaries(
                db_path=params.get("db_path"), now=_now(params), context=ctx
            )
        )
        return {
            "compressed": compressed,
            "merged": merged,
            "truncated": bool(compressed.get("truncated")),
            "next_cursor": str(compressed.get("next_cursor") or ""),
        }

    return asyncio.run(_run())


def phase_replay(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}
    trace = schedule_status.start("replay")
    deadline = params.get("deadline")
    replay_budget = (
        max(1.0, float(deadline) - monotonic() - 5.0) if deadline is not None else None
    )
    try:
        result = asyncio.run(
            replay.run_replay(
                now=_now(params),
                db_path=params.get("db_path"),
                context=_ctx(context),
                budget_seconds=replay_budget,
                deadline=deadline,
            )
        )
    except Exception as exc:
        schedule_status.finish("replay", "error", error=str(exc), trace_id=trace)
        raise
    status = {
        "done": "ok",
        "disabled": "disabled",
        "no_llm": "skipped",
        "daily_budget": "skipped",
        "budget": "timeout",
        "time": "timeout",
    }.get(str(result.get("stopped") or "done"), "ok")
    schedule_status.finish("replay", status, result=result, trace_id=trace)
    return result
