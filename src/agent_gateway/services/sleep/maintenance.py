"""Sleep maintenance phases: repair, downscale, prune and cleanup."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.core.platform import trash_dir
from agent_gateway.services.memory import (
    consolidate,
    graph_index,
    lifecycle,
    network_build,
    store,
    strength,
)
from agent_gateway.services.storage.wiki_tools import wiki_dir


def _ctx(context: Any) -> Any:
    return consolidate._ctx(context)


def _neuron_maintenance(context: Any) -> bool:
    from agent_gateway.core import config

    ctx = _ctx(context)
    return bool(
        config.memory_neuron_enabled(ctx)
        and config.memory_neuron_maintenance_enabled(ctx)
    )


def _db(params: dict[str, Any]) -> str | None:
    return params.get("db_path")


def _now(params: dict[str, Any]) -> datetime | None:
    raw = params.get("now")
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))


def _scope(params: dict[str, Any]) -> Any:
    return params.get("scope")


def _count(connection: Any, sql: str, args: tuple[Any, ...] = ()) -> int:
    row = connection.execute(sql, args).fetchone()
    return int(row[0]) if row else 0


def phase_provenance_repair(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    with store.connect(_db(params)) as connection:
        total = _count(
            connection,
            "SELECT COUNT(*) FROM memory_nodes WHERE metadata IS NULL OR NOT json_valid(metadata)",
        )
        if total and not dry_run:
            connection.execute(
                "UPDATE memory_nodes SET metadata='{}' WHERE metadata IS NULL OR NOT json_valid(metadata)"
            )
    return {"repaired": 0 if dry_run else total, "found": total}


def phase_dangling_repair(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    with store.connect(_db(params)) as connection:
        total = _count(
            connection,
            "SELECT COUNT(*) FROM memory_edges e LEFT JOIN memory_nodes a ON e.from_id=a.node_id "
            "LEFT JOIN memory_nodes b ON e.to_id=b.node_id WHERE a.node_id IS NULL OR b.node_id IS NULL",
        )
        if total and not dry_run:
            connection.execute(
                "DELETE FROM memory_edges WHERE from_id NOT IN (SELECT node_id FROM memory_nodes) "
                "OR to_id NOT IN (SELECT node_id FROM memory_nodes)"
            )
    return {"removed": 0 if dry_run else total, "found": total}


def phase_weak_prune(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if not _neuron_maintenance(context):
        return {"skipped": "maintenance_disabled"}
    result = strength.unbind_weak(
        now=_now(params),
        db_path=_db(params),
        dry_run=dry_run,
        context=context,
    )
    return {"result": result}


def phase_score_normalize(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if not _neuron_maintenance(context):
        return {"skipped": "maintenance_disabled"}
    result = lifecycle.classify_tiers(
        now=_now(params),
        db_path=_db(params),
        dry_run=dry_run,
        context=context,
    )
    return {"result": result}


def phase_cache_cleanup(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    cache = Path(wiki_dir(context)) / ".wiki-cache"
    if not cache.is_dir():
        return {"removed": 0}
    targets = [
        path
        for path in cache.iterdir()
        if ".corrupt-" in path.name or path.suffix == ".tmp"
    ]
    if targets and not dry_run:
        dest = trash_dir() / "maintenance-cache-cleanup"
        dest.mkdir(parents=True, exist_ok=True)
        for path in targets:
            path.rename(
                dest / f"{path.name}.{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
            )
    return {"removed": 0 if dry_run else len(targets), "found": len(targets)}


def phase_index_rebuild(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    with store.connect(_db(params)) as connection:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        if not dry_run:
            connection.execute("PRAGMA optimize")
    index = graph_index.current(_db(params))
    return {
        "integrity": integrity,
        "nodes": len(index.nodes) if hasattr(index, "nodes") else 0,
    }


def phase_orphan_cleanup(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        archived = (
            0
            if dry_run
            else await asyncio.to_thread(
                consolidate.forget_expired,
                db_path=_db(params),
                now=_now(params),
                context=_ctx(context),
            )
        )
        neuron = _neuron_maintenance(context)
        purged = (
            await asyncio.to_thread(
                lifecycle.purge_expired,
                now=_now(params),
                db_path=_db(params),
                dry_run=dry_run,
                context=context,
            )
            if neuron
            else 0
        )
        capped = (
            await asyncio.to_thread(
                network_build.enforce_degree_cap,
                db_path=_db(params),
                dry_run=dry_run,
                context=context,
            )
            if neuron
            else 0
        )
        unreferenced = 0
        if not dry_run:
            from agent_gateway.services.memory import entities as entity_store

            unreferenced = await asyncio.to_thread(
                entity_store.purge_unreferenced_entities_db, _db(params), dry_run=False
            )
            await asyncio.to_thread(store.vacuum, db_path=_db(params))
        return {
            "archived": archived,
            "purged": purged,
            "capped": capped,
            "unreferenced_entities": unreferenced,
        }

    return asyncio.run(_run())


def phase_contradiction_seal(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    result = asyncio.run(
        consolidate.detect_contradictions(
            db_path=_db(params),
            now=_now(params),
            sample_size=params.get("sample_size"),
            dry_run=dry_run,
            context=context,
        )
    )
    return {"result": result}


def phase_decay(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}
    if not _neuron_maintenance(context):
        return {"skipped": "maintenance_disabled"}
    result = strength.apply_decay(
        now=_now(params),
        db_path=_db(params),
        context=context,
        scope_filter=_scope(params),
    )
    return {"result": result}
