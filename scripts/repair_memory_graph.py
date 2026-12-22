#!/usr/bin/env python3
"""One-shot repair: drop dangling edges and backfill metadata provenance."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

TITLE_CHARS = 120


def connect(db_path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def ensure_tables(connection: sqlite3.Connection) -> None:
    names = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing = {"memory_nodes", "entities", "memory_edges"} - names
    if missing:
        raise SystemExit(f"not a memory graph database: missing {sorted(missing)}")


def default_db() -> str:
    home = os.environ.get("GATEWAY_HOME")
    if not home:
        raise SystemExit("GATEWAY_HOME is not set; pass --db explicitly")
    return str(Path(home).expanduser() / "memory_graph.sqlite")


def dangling_count(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT COUNT(*) FROM memory_edges e WHERE "
        "(NOT EXISTS (SELECT 1 FROM memory_nodes n WHERE n.node_id=e.from_id) AND "
        "NOT EXISTS (SELECT 1 FROM entities x WHERE x.entity_id=e.from_id)) OR "
        "(NOT EXISTS (SELECT 1 FROM memory_nodes n WHERE n.node_id=e.to_id) AND "
        "NOT EXISTS (SELECT 1 FROM entities x WHERE x.entity_id=e.to_id))"
    ).fetchone()
    return int(row[0])


def delete_dangling(connection: sqlite3.Connection) -> int:
    cursor = connection.execute(
        "DELETE FROM memory_edges WHERE edge_id IN ("
        "SELECT e.edge_id FROM memory_edges e WHERE "
        "(NOT EXISTS (SELECT 1 FROM memory_nodes n WHERE n.node_id=e.from_id) AND "
        "NOT EXISTS (SELECT 1 FROM entities x WHERE x.entity_id=e.from_id)) OR "
        "(NOT EXISTS (SELECT 1 FROM memory_nodes n WHERE n.node_id=e.to_id) AND "
        "NOT EXISTS (SELECT 1 FROM entities x WHERE x.entity_id=e.to_id)))"
    )
    return cursor.rowcount


def backfill_metadata(connection: sqlite3.Connection) -> tuple[int, int]:
    importance = 0
    title = 0
    updates: list[tuple[str, str]] = []
    for node_id, title_value, raw in connection.execute(
        "SELECT node_id, title, metadata FROM memory_nodes"
    ):
        try:
            meta = json.loads(raw or "{}")
        except ValueError:
            continue
        if not isinstance(meta, dict):
            continue
        changed = False
        if "importance_source" not in meta:
            meta["importance_source"] = (
                "scored" if meta.get("importance") not in (None, 5) else "default"
            )
            importance += 1
            changed = True
        if "title_truncated" not in meta:
            fact_len = len(str(meta.get("fact") or ""))
            meta["title_truncated"] = (
                fact_len > TITLE_CHARS
                if fact_len
                else len(title_value or "") >= TITLE_CHARS
            )
            title += 1
            changed = True
        if changed:
            updates.append((json.dumps(meta, ensure_ascii=False), node_id))
    connection.executemany(
        "UPDATE memory_nodes SET metadata=? WHERE node_id=?", updates
    )
    return importance, title


def missing_metadata(connection: sqlite3.Connection) -> tuple[int, int]:
    importance = 0
    title = 0
    for _node_id, _title_value, raw in connection.execute(
        "SELECT node_id, title, metadata FROM memory_nodes"
    ):
        try:
            meta = json.loads(raw or "{}")
        except ValueError:
            continue
        if not isinstance(meta, dict):
            continue
        if "importance_source" not in meta:
            importance += 1
        if "title_truncated" not in meta:
            title += 1
    return importance, title


def backup_path(db_path: Path, trash_dir: Path) -> Path:
    trash_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = trash_dir / f"{db_path.stem}-{stamp}.sqlite"
    suffix = 1
    while target.exists():
        target = trash_dir / f"{db_path.stem}-{stamp}-{suffix}.sqlite"
        suffix += 1
    return target


def run(db_path: Path, *, apply: bool, trash_dir: Path) -> dict[str, Any]:
    connection = connect(str(db_path))
    try:
        ensure_tables(connection)
        report: dict[str, Any] = {
            "db": str(db_path),
            "apply": apply,
            "dangling_edges": dangling_count(connection),
        }
        if not apply:
            importance, titles = missing_metadata(connection)
            report.update(
                {
                    "metadata_importance_missing": importance,
                    "metadata_title_missing": titles,
                }
            )
            return report
        backup = backup_path(db_path, trash_dir)
        connection.execute("VACUUM INTO ?", (str(backup),))
        report["backup"] = str(backup)
        connection.execute("BEGIN IMMEDIATE")
        report["deleted_edges"] = delete_dangling(connection)
        importance, title = backfill_metadata(connection)
        connection.commit()
        report["backfilled_importance_source"] = importance
        report["backfilled_title_truncated"] = title
        report["dangling_after"] = dangling_count(connection)
        return report
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=default_db())
    parser.add_argument("--trash-dir", default=str(Path.home() / ".Trash"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    report = run(
        Path(args.db).expanduser(),
        apply=args.apply and not args.dry_run,
        trash_dir=Path(args.trash_dir).expanduser(),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
