#!/usr/bin/env python3
"""Backfill memory anchors: aliases, default self anchor, promotion, embeddings."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from agent_gateway.core import config
from agent_gateway.services.memory import anchors, entities, store


def _now() -> str:
    return datetime.now().isoformat()


def _schema_version(db_path: str) -> int:
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def _has_table(connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _missing_aliases(connection) -> int:
    if not _has_table(connection, "entity_aliases"):
        existing: set[tuple[str, str]] = set()
    else:
        existing = {
            (str(row[0]), str(row[1]))
            for row in connection.execute(
                "SELECT alias_key, scope FROM entity_aliases"
            ).fetchall()
        }
    missing = 0
    rows = connection.execute(
        "SELECT entity_id, name, aliases FROM entities"
    ).fetchall()
    for entity_id, name, raw_aliases in rows:
        aliases_list = [str(name or "").strip()]
        try:
            parsed = json.loads(raw_aliases) if raw_aliases else []
        except (TypeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            aliases_list.extend(
                str(item).strip() for item in parsed if str(item).strip()
            )
        for alias in aliases_list:
            key = entities.normalize(alias)
            if not key:
                continue
            pair = (key, "")
            if pair in existing:
                continue
            existing.add(pair)
            missing += 1
    return missing


def _plan_promotions(connection) -> tuple[int, int, set[str]]:
    metrics = anchors._entity_metrics(connection)
    if not _has_table(connection, "anchors"):
        rows = []
    else:
        rows = connection.execute(
            "SELECT entity_id, status, protected, implicit FROM anchors"
        ).fetchall()
    info = {
        str(row[0]): {
            "status": str(row[1] or ""),
            "protected": bool(row[2]),
            "implicit": bool(row[3]),
        }
        for row in rows
    }
    active = {
        eid
        for eid, item in info.items()
        if item["status"] == "active" and not item["protected"] and not item["implicit"]
    }
    eligible: list[str] = []
    self_id = entities.entity_id(anchors.IMPLICIT_SELF_NAME)
    legacy_self_id = entities.entity_id("我")
    for eid, metric in metrics.items():
        if eid in active or eid in (self_id, legacy_self_id):
            continue
        item = info.get(eid)
        if item and (item["protected"] or item["implicit"]):
            continue
        if not anchors._meets_threshold(metric):
            continue
        eligible.append(eid)
    ranked_ids = active | set(eligible)
    ranked = sorted(
        (
            (
                anchors._score(
                    metrics.get(eid, {"mentions": 0, "degree": 0, "importance": 0})
                ),
                eid,
            )
            for eid in ranked_ids
        ),
        key=lambda item: (-item[0], item[1]),
    )
    keep = {eid for _, eid in ranked[: config.memory_anchors_auto_max()]}
    promoted_ids = {eid for eid in eligible if eid in keep}
    promoted = len(promoted_ids)
    demoted = len(active - keep)
    return promoted, demoted, promoted_ids


def _pending_embeddings(
    connection,
    promoted_ids: set[str],
    target_id: str,
    *,
    embeddings_only: bool = False,
    force: bool = False,
) -> int:
    try:
        from agent_gateway.core import embedder as server_embed

        model = server_embed.EMBEDDER_MODEL
    except Exception:  # noqa: BLE001 - dry run without embedder
        model = ""
    if not _has_table(connection, "anchors"):
        return 0 if embeddings_only else len(promoted_ids) + 1
    count = 0
    active_ids: set[str] = set()
    for entity_id, embedding, embed_model in connection.execute(
        "SELECT entity_id, embedding, embedding_model FROM anchors "
        "WHERE status='active'"
    ):
        active_ids.add(str(entity_id))
        if force or embedding is None or (model and embed_model != model):
            count += 1
    if embeddings_only:
        return count
    count += len(promoted_ids - active_ids)
    if target_id not in active_ids and target_id not in promoted_ids:
        count += 1
    return count


def _source_needs_merge(connection, source_id: str, target_id: str) -> bool:
    if (
        connection.execute(
            "SELECT 1 FROM entities WHERE entity_id=?", (source_id,)
        ).fetchone()
        is None
    ):
        return False
    for table, column in (
        ("entity_mentions", "entity_id"),
        ("memory_edges", "from_id"),
        ("memory_edges", "to_id"),
        ("entity_aliases", "entity_id"),
    ):
        if not _has_table(connection, table):
            continue
        if (
            connection.execute(
                f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (source_id,)
            ).fetchone()
            is not None
        ):
            return True
    row = connection.execute(
        "SELECT name FROM entities WHERE entity_id=?", (source_id,)
    ).fetchone()
    alias = str(row[0] or "").strip() if row else ""
    key = entities.normalize(alias)
    if not key:
        return False
    if not _has_table(connection, "entity_aliases"):
        return True
    existing = connection.execute(
        "SELECT entity_id FROM entity_aliases WHERE alias_key=? AND scope=''",
        (key,),
    ).fetchone()
    return existing is None or str(existing[0]) != target_id


def _dry_run(
    db_path: str,
    user_id: str,
    limit: int,
    *,
    embeddings_only: bool = False,
    force: bool = False,
) -> dict:
    with store.readonly_connect(db_path) as connection:
        scanned = connection.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        source_id = entities.entity_id("我")
        target_id = entities.entity_id(anchors.IMPLICIT_SELF_NAME)
        default_anchor = target_id
        if embeddings_only:
            aliases_added = 0
            needs_merge = False
            promoted = 0
            demoted = 0
            promoted_ids: set[str] = set()
            row = connection.execute(
                "SELECT entity_id FROM anchors WHERE implicit=1 LIMIT 1"
            ).fetchone()
            if row is not None:
                default_anchor = str(row[0])
        else:
            aliases_added = _missing_aliases(connection)
            needs_merge = _source_needs_merge(connection, source_id, target_id)
            promoted, demoted, promoted_ids = _plan_promotions(connection)
        pending = _pending_embeddings(
            connection,
            promoted_ids,
            target_id,
            embeddings_only=embeddings_only,
            force=force,
        )
        if limit:
            pending = min(pending, limit)
        return {
            "aliases_added": aliases_added,
            "entities_scanned": int(scanned or 0),
            "promoted": promoted,
            "demoted": demoted,
            "embeddings_updated": pending,
            "embeddings_failed": 0,
            "default_anchor": default_anchor,
            "merged_self_entities": 1 if needs_merge else 0,
            "dry_run": True,
        }


def _backup(db_path: str) -> str:
    source = Path(db_path)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = source.with_name(f"{source.stem}.pre-anchor-backfill-{stamp}.sqlite")
    suffix = 1
    while target.exists():
        target = source.with_name(
            f"{source.stem}.pre-anchor-backfill-{stamp}-{suffix}.sqlite"
        )
        suffix += 1
    connection = sqlite3.connect(str(source), timeout=5.0)
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    finally:
        connection.close()
    return str(target)


def _raw_missing_aliases(db_path: str) -> int:
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return _missing_aliases(connection)
    finally:
        connection.close()


def run(
    db_path: str,
    *,
    dry_run: bool = False,
    limit: int = 0,
    user_id: str = "",
    embeddings_only: bool = False,
    force: bool = False,
    batch: int = 500,
) -> dict:
    uid = user_id or os.environ.get("GATEWAY_USER_ID") or ""
    if embeddings_only and _schema_version(db_path) < store.SCHEMA_VERSION:
        raise ValueError(
            "--embeddings-only requires schema "
            f"v{store.SCHEMA_VERSION}; run without it to migrate first"
        )
    if dry_run:
        return _dry_run(
            db_path,
            uid,
            limit,
            embeddings_only=embeddings_only,
            force=force,
        )
    backup = _backup(db_path)
    aliases_added = 0 if embeddings_only else _raw_missing_aliases(db_path)
    default_anchor = entities.entity_id(anchors.IMPLICIT_SELF_NAME)
    merged = 0
    promoted = 0
    demoted = 0
    if not embeddings_only:
        default_anchor = anchors.ensure_default_anchors(
            uid, db_path=db_path, refresh_embedding=False
        )
        with store.connect(db_path) as connection:
            store.backfill_aliases_v5(connection)
        source_id = entities.entity_id("我")
        target_id = entities.entity_id(anchors.IMPLICIT_SELF_NAME)
        with store.connect(db_path) as connection:
            needs_merge = _source_needs_merge(connection, source_id, target_id)
        if needs_merge and source_id != target_id:
            merge_result = anchors.merge_anchors(
                source_id, target_id, db_path=db_path, refresh_embedding=False
            )
            if (
                merge_result["mentions"]
                or merge_result["edges"]
                or merge_result["aliases"]
            ):
                merged = 1
        result = anchors.auto_promote(None, db_path=db_path, refresh_embedding=False)
        promoted = result["promoted"]
        demoted = result["demoted"]
    embedding_result = anchors.backfill_anchor_embeddings(
        force=force,
        limit=limit,
        db_path=db_path,
        batch_size=max(1, int(batch)),
    )
    with store.connect(db_path) as connection:
        scanned = connection.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        if embeddings_only:
            row = connection.execute(
                "SELECT 1 FROM anchors WHERE entity_id=?", (default_anchor,)
            ).fetchone()
            if row is None:
                row = connection.execute(
                    "SELECT entity_id FROM anchors WHERE implicit=1 LIMIT 1"
                ).fetchone()
                if row is not None:
                    default_anchor = str(row[0])
    return {
        "aliases_added": aliases_added,
        "entities_scanned": int(scanned or 0),
        "promoted": promoted,
        "demoted": demoted,
        "embeddings_updated": embedding_result["updated"],
        "embeddings_failed": embedding_result["failed"],
        "default_anchor": default_anchor,
        "merged_self_entities": merged,
        "dry_run": False,
        "backup": backup,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill memory anchors")
    parser.add_argument("--db", required=True, help="memory_graph.sqlite path")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--user-id", default="")
    parser.add_argument("--embeddings-only", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        result = run(
            args.db,
            dry_run=args.dry_run,
            limit=max(0, args.limit),
            user_id=args.user_id,
            embeddings_only=args.embeddings_only,
            force=args.force,
            batch=max(1, args.batch),
        )
    except ValueError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
