"""Reinforce phases used by the daily adapter."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from agent_gateway.core import config
from agent_gateway.services.memory import (
    consolidate,
    network_build,
    replay,
    schedule_status,
)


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
        migrated = await asyncio.to_thread(
            network_build.migrate_network,
            db_path=db_path,
            apply=True,
            now=_now(params),
            context=ctx,
        )
        if config.memory_neuron_maintenance_enabled(ctx):
            migrated["reconciled"] = await asyncio.to_thread(
                network_build.reconcile_network, db_path=db_path, context=ctx
            )
        if not config.memory_neuron_build_enabled(ctx):
            return {"migrated": migrated, "skipped": "build_disabled"}
        built = await network_build.build_synapse_candidates(
            db_path=db_path,
            since=params.get("since", ""),
            llm_limit=config.memory_neuron_llm_pairs(ctx),
            concurrency=config.memory_neuron_review_concurrency(ctx),
            pair_mode=config.memory_brain_pair_mode(ctx),
            sparse_floor=config.memory_brain_sparse_floor(ctx),
            context=ctx,
        )
        written = await asyncio.to_thread(
            network_build.write_synapses,
            built["decisions"],
            db_path=db_path,
            context=ctx,
        )
        return {
            "migrated": migrated,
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
        ctx = _ctx(context)
        sampled = await asyncio.to_thread(
            consolidate.sample_relations,
            db_path=params.get("db_path"),
            now=_now(params),
            sample_size=params.get("sample_size"),
            context=ctx,
        )
        compressed = await consolidate.compress_clusters(
            sampled["clusters"], sampled["rows"], now=_now(params), context=ctx
        )
        merged = await consolidate.merge_summaries(
            db_path=params.get("db_path"), now=_now(params), context=ctx
        )
        return {"compressed": compressed, "merged": merged}

    return asyncio.run(_run())


def phase_replay(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}
    trace = schedule_status.start("replay")
    try:
        result = asyncio.run(
            replay.run_replay(
                now=_now(params),
                db_path=params.get("db_path"),
                context=_ctx(context),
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
