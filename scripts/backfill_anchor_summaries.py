#!/usr/bin/env python3
"""Backfill cached LLM summaries for active memory anchors."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from agent_gateway.services.memory import (
    anchor_facts,
    anchor_summary_generate,
    anchor_summary_store,
    anchors,
    backup,
    store,
)


def _resolve_anchor_id(anchor: str, db_path: str) -> str | None:
    profile = anchors.anchor_profile(anchor, max_related=0, db_path=db_path)
    if profile is None:
        return None
    return str(profile["entity_id"])


def _candidates(
    db_path: str,
    *,
    anchor_id: str,
    force: bool,
) -> list[str]:
    with store.connect(db_path) as connection:
        if anchor_id:
            rows = connection.execute(
                "SELECT entity_id FROM anchors WHERE status='active' AND entity_id=?",
                (anchor_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT entity_id FROM anchors WHERE status='active' ORDER BY entity_id"
            ).fetchall()
    pending: list[str] = []
    for (entity_id,) in rows:
        resolved = str(entity_id)
        facts = anchor_facts.summary_facts(resolved, db_path=db_path)
        if not facts:
            continue
        if force:
            pending.append(resolved)
            continue
        view = anchor_summary_store.summary_view(resolved, facts=facts, db_path=db_path)
        if view is None or view["stale"]:
            pending.append(resolved)
    return pending


def run(
    db_path: str,
    *,
    apply: bool = False,
    force: bool = False,
    limit: int = 20,
    cursor: str = "",
    anchor: str = "",
    status: bool = False,
) -> dict[str, Any]:
    path = db_path or os.environ.get("GATEWAY_DB") or str(store.graph_db_path())
    if status:
        return {"apply": False, "status": anchor_summary_store.db_summary_stats(path)}
    bounded_limit = max(1, min(200, int(limit)))
    anchor_id = ""
    if anchor:
        resolved = _resolve_anchor_id(anchor, path)
        if resolved is None:
            return {
                "apply": apply,
                "processed": 0,
                "succeeded": 0,
                "failed": 0,
                "next_cursor": "",
                "remaining": 0,
                "backup": None,
                "error": "anchor_not_found",
            }
        anchor_id = resolved
    pending = _candidates(path, anchor_id=anchor_id, force=force)
    if cursor:
        pending = [item for item in pending if item > cursor]
    selected = pending[:bounded_limit]
    remaining = max(0, len(pending) - len(selected))
    summary: dict[str, Any] = {
        "apply": apply,
        "processed": len(selected),
        "succeeded": 0,
        "failed": 0,
        "next_cursor": selected[-1] if selected else cursor,
        "remaining": remaining,
        "backup": None,
    }
    if not apply or not selected:
        return summary
    summary["backup"] = backup.backup_database(path, "pre-anchor-summary")
    succeeded = 0
    failed = 0
    for entity_id in selected:
        result = anchor_summary_generate.generate_summary(
            entity_id, force=force, trigger="cli", db_path=path
        )
        if result.get("ok"):
            succeeded += 1
        else:
            failed += 1
    summary["succeeded"] = succeeded
    summary["failed"] = failed
    summary["apply"] = True
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="", help="memory_graph.sqlite path")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--anchor", default="")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    result = run(
        args.db,
        apply=args.apply,
        force=args.force,
        limit=args.limit,
        cursor=args.cursor,
        anchor=args.anchor,
        status=args.status,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
