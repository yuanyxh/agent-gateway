#!/usr/bin/env python3
"""Apply stored governance decisions on a graph copy and compare group stats."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path


def group_stats(db: str) -> dict:
    from agent_gateway.services.memory import store

    with store.readonly_connect(db) as connection:
        rows = connection.execute(
            "SELECT neuron_id, COUNT(*) FROM neuron_members GROUP BY neuron_id"
        ).fetchall()
    total = len(rows)
    solo = sum(1 for _, count in rows if count == 1)
    return {
        "groups": total,
        "solo": solo,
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
    parser.add_argument("--decisions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--allow-production", action="store_true")
    args = parser.parse_args()
    production = Path.home() / ".config" / "utility" / "memory_graph.sqlite"
    if Path(args.db).resolve() == production.resolve() and not args.allow_production:
        raise SystemExit("refusing to write the production graph")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from agent_gateway.services.memory import group_governance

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
    }
    (out / "simulate.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
