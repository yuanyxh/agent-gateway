#!/usr/bin/env python3
"""Backfill persisted fact embeddings for active anchor-worthy facts."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.services.memory import fact_relevance, store


def _backup(db_path: str) -> str:
    source = Path(db_path)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = source.with_name(f"{source.stem}.pre-fact-embeddings-{stamp}.sqlite")
    suffix = 1
    while target.exists():
        target = source.with_name(
            f"{source.stem}.pre-fact-embeddings-{stamp}-{suffix}.sqlite"
        )
        suffix += 1
    connection = sqlite3.connect(str(source), timeout=10.0)
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    finally:
        connection.close()
    return str(target)


def run(
    db_path: str,
    *,
    apply: bool = False,
    force: bool = False,
    limit: int = 0,
    batch_size: int = 0,
) -> dict[str, Any]:
    path = db_path or os.environ.get("GATEWAY_DB") or str(store.graph_db_path())
    preview = fact_relevance.backfill_fact_embeddings(
        db_path=path,
        dry_run=True,
        force=force,
        limit=limit,
    )
    summary: dict[str, Any] = {
        **preview,
        "apply": apply,
        "backup": None,
    }
    if not apply or int(preview.get("pending") or 0) <= 0:
        return summary
    summary["backup"] = _backup(path)
    result = fact_relevance.backfill_fact_embeddings(
        db_path=path,
        dry_run=False,
        force=force,
        limit=limit,
        batch_size=batch_size,
    )
    summary.update(result)
    summary["apply"] = True
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="", help="memory_graph.sqlite path")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=0,
        help="0 uses memory.anchors.relevance.embedBatch",
    )
    args = parser.parse_args()
    summary = run(
        args.db,
        apply=args.apply,
        force=args.force,
        limit=args.limit,
        batch_size=args.batch_size,
    )
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
