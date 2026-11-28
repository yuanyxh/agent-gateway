#!/usr/bin/env python3
"""Apply stored governance decisions on a graph copy and compare group stats."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path


def group_stats(db: str) -> dict:
    """Same bucketing as the gate: ep_ episodes with one or many active nodes."""
    from agent_gateway.services.memory import group_governance

    loaded = group_governance.load_groups(db, readonly=True)
    multi = len(loaded["groups"])
    solo = len(loaded["singles"])
    total = multi + solo
    return {
        "groups": multi,
        "solo": solo,
        "total": total,
        "solo_ratio": round(solo / total, 4) if total else 0.0,
    }


def read_decisions(path: Path) -> list[dict]:
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--qdrant", required=True)
    parser.add_argument("--decisions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--allow-production", action="store_true")
    args = parser.parse_args()
    production = Path.home() / ".config" / "utility" / "memory_graph.sqlite"
    production_qdrant = Path.home() / ".config" / "utility" / "data" / "qdrant"
    if not args.allow_production:
        if Path(args.db).resolve() == production.resolve():
            raise SystemExit("refusing to write the production graph")
        if Path(args.qdrant).resolve() == production_qdrant.resolve():
            raise SystemExit("refusing to write the production qdrant")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["QDRANT_PATH"] = str(Path(args.qdrant).resolve())

    from agent_gateway.services.memory import group_governance
    from agent_gateway.services.mcp import server_memory

    if not asyncio.run(server_memory.ensure_hot_memory()):
        raise SystemExit("hot layer unavailable; simulation would misreport writes")

    candidates = group_governance.build_candidates(db_path=args.db, readonly=True)
    nodes = {
        node["node_id"]: node for node in group_governance._load_active_nodes(args.db)
    }
    single_ids = {member["id"] for member in candidates.get("singles") or []}
    decisions = read_decisions(Path(args.decisions))
    before = group_stats(args.db)
    applied, written, skipped, errors, touched = group_governance._apply_decisions(
        decisions,
        candidates,
        nodes,
        single_ids=single_ids,
        db_path=args.db,
        now=datetime.now(),
    )
    from agent_gateway.services.memory import network_build

    rebuilt = (
        network_build.migrate_network(args.db, apply=True)
        if touched
        else {"applied": False}
    )
    after = group_stats(args.db)
    drop_pp = round((before["solo_ratio"] - after["solo_ratio"]) * 100, 2)
    result = {
        "before": before,
        "after": after,
        "solo_ratio_drop_pp": drop_pp,
        "applied": applied,
        "written": written,
        "skipped": skipped,
        "errors": errors,
        "touched": len(touched),
        "decisions": len(decisions),
        "migrated": rebuilt,
    }
    (out / "simulate.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
