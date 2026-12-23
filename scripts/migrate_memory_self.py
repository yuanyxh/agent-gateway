#!/usr/bin/env python3
"""Idempotent self-anchor migration with backup, dry-run and cursor paging."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from agent_gateway.services.memory import (
    anchor_embeddings,
    backup as memory_backup,
    self_migration,
    anchor_facts,
)


def run(
    db_path: str,
    *,
    dry_run: bool = False,
    user_id: str = "",
    aliases: list[str] | tuple[str, ...] = (),
    limit: int = 0,
    cursor: str = "",
    refresh_embedding: bool = False,
) -> dict[str, Any]:
    uid = user_id or os.environ.get("GATEWAY_USER_ID") or ""
    backup = (
        None
        if dry_run
        else memory_backup.backup_database(db_path, "pre-self-migration")
    )
    result = self_migration.migrate_self_identity(
        db_path,
        user_id=uid,
        aliases=aliases,
        dry_run=dry_run,
        limit=limit,
        cursor=cursor,
    )
    result["backup"] = backup
    if not dry_run and refresh_embedding:
        anchor_embeddings.refresh_anchor_embedding(
            anchor_facts.SELF_ENTITY_ID, db_path=db_path
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate and consolidate self anchor")
    parser.add_argument("--db", required=True, help="memory_graph.sqlite path")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--user-id", default="")
    parser.add_argument("--alias", action="append", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--refresh-embedding", action="store_true")
    args = parser.parse_args()
    result = run(
        args.db,
        dry_run=args.dry_run,
        user_id=args.user_id,
        aliases=args.alias,
        limit=max(0, args.limit),
        cursor=args.cursor,
        refresh_embedding=args.refresh_embedding,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
