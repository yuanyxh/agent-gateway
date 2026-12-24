"""Backfill synapses by reviewing neuron groups in anchor batches."""

import argparse
import asyncio
import json
import time
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import network_build, store

BATCH_ANCHORS = 200


def anchor_ids(
    db_path: str,
    low: int = 2,
    high: int = 8,
    all_groups: bool = False,
    *,
    only_isolated: bool = False,
    member_max: int = 0,
    months: tuple[str, ...] = (),
    limit: int = 0,
    offset: int = 0,
) -> list[str]:
    filtered = only_isolated or member_max > 0 or bool(months)
    with store.connect(db_path) as connection:
        if filtered:
            where = ["n.status='active'"]
            having: list[str] = []
            params: list[object] = []
            if member_max > 0:
                having.append("COUNT(*) <= ?")
                params.append(member_max)
            if months:
                marks = ",".join("?" for _ in months)
                having.append(f"substr(MIN(n.created_at),1,7) IN ({marks})")
                params.extend(months)
            if only_isolated:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM synapses s "
                    "WHERE s.status='active' AND (s.from_neuron=m.neuron_id "
                    "OR s.to_neuron=m.neuron_id))"
                )
            sql = (
                "SELECT m.neuron_id FROM neuron_members m "
                "JOIN memory_nodes n ON n.node_id=m.memory_id "
                f"WHERE {' AND '.join(where)} GROUP BY m.neuron_id"
            )
            if having:
                sql += " HAVING " + " AND ".join(having)
            sql += " ORDER BY MIN(n.created_at) ASC"
            rows = connection.execute(sql, params).fetchall()
        elif all_groups:
            rows = connection.execute(
                "SELECT neuron_id FROM neuron_members GROUP BY neuron_id "
                "ORDER BY neuron_id"
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT neuron_id, COUNT(*) AS n FROM neuron_members "
                "GROUP BY neuron_id HAVING n >= ? AND n <= ? ORDER BY neuron_id",
                (low, high),
            ).fetchall()
    ids = [str(row[0]) for row in rows]
    ids = ids[max(0, int(offset)) :]
    if limit > 0:
        ids = ids[:limit]
    return ids


async def run(
    args: argparse.Namespace, context: TenantContext | None = None
) -> dict[str, Any]:
    from agent_gateway.services.mcp import server_memory

    context = context if context is not None else TenantContext.default_local()
    if not await server_memory.ensure_hot_memory(context=context):
        print(
            json.dumps(
                {"warning": "hot memory unavailable; falling back to stored centroids"}
            )
        )
    months = tuple(part.strip() for part in args.months.split(",") if part.strip())
    anchors = anchor_ids(
        args.db,
        all_groups=args.pair_mode == "v3",
        only_isolated=args.only_isolated,
        member_max=args.member_max,
        months=months,
        limit=args.limit,
        offset=args.offset,
    )
    batches = [
        anchors[start : start + args.batch_anchors]
        for start in range(0, len(anchors), args.batch_anchors)
    ]
    all_batches = batches
    if args.max_batches:
        batches = batches[: args.max_batches]
    truncated_batches = len(all_batches) > len(batches)
    report: list[dict[str, Any]] = []
    for index, batch in enumerate(batches, 1):
        started = time.perf_counter()
        built = await network_build.build_synapse_candidates(
            db_path=args.db,
            seed_neurons=batch,
            pair_limit=args.pair_limit,
            llm_limit=args.llm_pairs,
            concurrency=args.concurrency,
            pair_mode=args.pair_mode,
            sparse_floor=args.sparse_floor,
            persist_centroids=not args.dry_run,
            context=context,
        )
        written = 0
        if not args.dry_run:
            written = network_build.write_synapses(
                built["decisions"], db_path=args.db, run_tag=args.run_tag
            )
        item = {
            "batch": index,
            "anchors": len(batch),
            "pairs": len(built["pairs"]),
            "decisions": len(built["decisions"]),
            "written": written,
            "calls": built["calls"],
            "parse_failed": built["parse_failed"],
            "failed_pairs": built.get("failed_pairs", 0),
            "llm_skipped": built.get("llm_skipped", False),
            "vector_unavailable": built.get("vector_unavailable", False),
            "vector_missing": built.get("vector_missing", 0),
            "elapsed_s": round(time.perf_counter() - started, 1),
        }
        report.append(item)
        print(json.dumps(item, ensure_ascii=False), flush=True)
    bridges = 0
    if not args.dry_run and args.pair_mode == "v3" and not args.skip_bridges:
        proposed = network_build.bridge_components(args.db, context=context)
        bridges = network_build.write_bridges(proposed, db_path=args.db)
    processed_anchors = sum(len(batch) for batch in batches)
    remaining_anchors = len(anchors) - processed_anchors
    return {
        "anchors": len(anchors),
        "batches": len(batches),
        "pairs": sum(item["pairs"] for item in report),
        "written": sum(item["written"] for item in report),
        "calls": sum(item["calls"] for item in report),
        "bridges": bridges,
        "run_tag": args.run_tag,
        "offset": args.offset,
        "processed_anchors": processed_anchors,
        "remaining": remaining_anchors,
        "truncated": truncated_batches or remaining_anchors > 0,
        "next_offset": args.offset + processed_anchors
        if truncated_batches or remaining_anchors > 0
        else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--batch-anchors", type=int, default=BATCH_ANCHORS)
    parser.add_argument("--pair-limit", type=int, default=None)
    parser.add_argument("--llm-pairs", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--max-batches", type=int, default=0)
    parser.add_argument("--pair-mode", default="v2", choices=("v2", "v3"))
    parser.add_argument("--sparse-floor", type=float, default=0.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only-isolated", action="store_true")
    parser.add_argument("--member-max", type=int, default=0)
    parser.add_argument("--months", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--run-tag", default="")
    parser.add_argument("--skip-bridges", action="store_true")
    args = parser.parse_args()
    summary = asyncio.run(run(args, TenantContext.default_local()))
    print(json.dumps({"summary": summary}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
