#!/usr/bin/env python3
"""Dry-run-first repair of 384-dim mixed anchors with surgical rollback."""

from __future__ import annotations

# ruff: noqa: E402 - cache isolation must precede agent_gateway imports

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from scripts._eval_env import isolate_cache

isolate_cache(__file__)

import argparse
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Any

from agent_gateway.core.config import embedder_model_configured
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import anchor_embeddings, store

LEGACY_BYTES = 1536


def _default_db() -> Path:
    return store.graph_db_path().expanduser()


def _connect_ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def _snapshot(db: Path) -> dict[str, dict[str, Any]]:
    with closing(_connect_ro(db)) as connection:
        rows = connection.execute(
            "SELECT entity_id, embedding, embedding_model, metadata, updated_at, status "
            "FROM anchors"
        ).fetchall()
    return {
        str(entity_id): {
            "blob_hash": hashlib.sha256(blob or b"").hexdigest(),
            "bytes": len(blob or b""),
            "model": model,
            "metadata": metadata,
            "updated_at": updated_at,
            "status": status,
        }
        for entity_id, blob, model, metadata, updated_at, status in rows
    }


def _targets(db: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with closing(_connect_ro(db)) as connection:
        rows = connection.execute(
            "SELECT a.entity_id, a.scope_id, a.status, a.metadata, a.embedding_model, "
            "length(a.embedding), e.name "
            "FROM anchors a LEFT JOIN entities e ON e.entity_id=a.entity_id "
            "WHERE length(a.embedding)=?"
            " AND (a.scope_id=e.scope_id OR a.scope_id='' OR e.scope_id='')",
            (LEGACY_BYTES,),
        ).fetchall()
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for entity_id, scope_id, status, raw_meta, model, byte_len, name in rows:
        try:
            meta = json.loads(raw_meta or "{}")
        except ValueError:
            meta = {}
        merged_into = meta.get("merged_into") if isinstance(meta, dict) else None
        reason = ""
        if status != "merged":
            reason = "status_not_merged"
        elif not merged_into:
            reason = "missing_merged_into"
        elif not str(name or "").strip():
            reason = "missing_entity_name"
        record = {
            "entity_id": str(entity_id),
            "scope_id": str(scope_id or ""),
            "status": status,
            "merged_into": merged_into,
            "embedding_model": model,
            "embedding_bytes": byte_len,
        }
        (invalid if reason else valid).append({**record, "reason": reason})
    return valid, invalid


def _backup(db: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    path = backup_dir / f"anchors-repair-{stamp}-{uuid.uuid4().hex[:8]}.sqlite"
    with closing(_connect_ro(db)) as connection:
        connection.execute("VACUUM INTO ?", (str(path),))
    return path


def _rollback_sql(backup: Path, entity_ids: list[str]) -> str:
    quoted = ", ".join("'" + item.replace("'", "''") + "'" for item in entity_ids)
    escaped_backup = backup.as_posix().replace("'", "''")
    return (
        f"ATTACH DATABASE '{escaped_backup}' AS bak;\n"
        "UPDATE anchors SET embedding=("
        "SELECT embedding FROM bak.anchors "
        "WHERE bak.anchors.entity_id=main.anchors.entity_id"
        "), embedding_model=("
        "SELECT embedding_model FROM bak.anchors "
        "WHERE bak.anchors.entity_id=main.anchors.entity_id"
        "), updated_at=("
        "SELECT updated_at FROM bak.anchors "
        "WHERE bak.anchors.entity_id=main.anchors.entity_id"
        f") WHERE entity_id IN ({quoted});\n"
        "DETACH DATABASE bak;"
    )


def _surgical_rollback(db: Path, backup: Path, entity_ids: list[str]) -> None:
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("ATTACH DATABASE ? AS bak", (str(backup),))
        try:
            connection.execute(
                "UPDATE anchors SET embedding=("
                "SELECT embedding FROM bak.anchors "
                "WHERE bak.anchors.entity_id=main.anchors.entity_id"
                "), embedding_model=("
                "SELECT embedding_model FROM bak.anchors "
                "WHERE bak.anchors.entity_id=main.anchors.entity_id"
                "), updated_at=("
                "SELECT updated_at FROM bak.anchors "
                "WHERE bak.anchors.entity_id=main.anchors.entity_id"
                ") WHERE entity_id IN (" + ",".join("?" for _ in entity_ids) + ")",
                entity_ids,
            )
        finally:
            connection.commit()
            connection.execute("DETACH DATABASE bak")


def run(
    *,
    db: Path,
    apply: bool = False,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    if not embedder_model_configured():
        raise RuntimeError(
            "embedder model is not explicitly configured; set EMBEDDER_MODEL or GATEWAY_CONFIG"
        )
    layout = StorageLayout.from_config(TenantContext.default_local())
    expected_model = layout.embedder_model
    expected_bytes = layout.embedder_dims * 4
    targets, invalid = _targets(db)
    before = _snapshot(db)
    target_ids = [item["entity_id"] for item in targets]
    report: dict[str, Any] = {
        "dry_run": not apply,
        "db": str(db),
        "embedder_model": expected_model,
        "embedder_dims": layout.embedder_dims,
        "expected_bytes": expected_bytes,
        "legacy_bytes": LEGACY_BYTES,
        "target_count": len(targets),
        "invalid_targets": invalid,
        "targets": targets,
        "other_anchor_count": len(before) - len(targets),
        "backup": None,
        "updated": 0,
        "assertions": {},
        "rollback": None,
        "rollback_hint": "从 VACUUM INTO 备份只还原目标 anchors 的 embedding/model/updated_at，不改 metadata。",
    }
    if not apply:
        return report
    if invalid or not targets:
        raise RuntimeError("invalid or missing 1536-byte anchors; no write performed")
    if expected_bytes <= LEGACY_BYTES:
        raise RuntimeError(f"unexpected embedder dims: {layout.embedder_dims}")
    backup = _backup(db, backup_dir or (db.parent / "backups"))
    report["backup"] = str(backup)
    try:
        for entity_id in target_ids:
            if not anchor_embeddings.refresh_anchor_embedding(
                entity_id, db_path=str(db)
            ):
                raise RuntimeError(
                    f"refresh failed for {entity_id}; backup at {backup}"
                )
    except Exception as exc:
        _surgical_rollback(db, backup, target_ids)
        report["rolled_back"] = True
        raise RuntimeError(f"{exc}; rolled back via {backup}") from exc
    after = _snapshot(db)
    target_ok = all(
        after[item]["bytes"] == expected_bytes
        and after[item]["model"] == expected_model
        for item in target_ids
    )
    metadata_ok = all(
        before[item]["metadata"] == after[item]["metadata"] for item in before
    )
    others_ok = all(
        before[item]["blob_hash"] == after[item]["blob_hash"]
        for item in before
        if item not in target_ids
    )
    report["assertions"] = {
        "targets_3072_jina": target_ok,
        "others_bytes_unchanged": others_ok,
        "metadata_unchanged": metadata_ok,
    }
    if not (target_ok and others_ok and metadata_ok):
        _surgical_rollback(db, backup, target_ids)
        report["rolled_back"] = True
        raise RuntimeError(f"post-update assertion failed; rolled back via {backup}")
    report["updated"] = len(target_ids)
    report["rollback"] = {
        "backup": str(backup),
        "entity_ids": target_ids,
        "surgical_sql": _rollback_sql(backup, target_ids),
        "note": "只还原这 3 条 anchors 的 embedding/model/updated_at，不动 metadata 与其余 262 条。",
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="")
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--report-out", default="")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    db = Path(args.db or _default_db()).expanduser()
    report = run(
        db=db,
        apply=args.apply,
        backup_dir=Path(args.backup_dir).expanduser() if args.backup_dir else None,
    )
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report_out:
        path = Path(args.report_out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
