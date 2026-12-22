#!/usr/bin/env python3
"""Reconcile active fact edges against superseded memories and disputes."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store


def _default_db() -> str:
    home = os.environ.get("GATEWAY_HOME")
    if not home:
        raise SystemExit("GATEWAY_HOME is not set; pass --db explicitly")
    return str(Path(home).expanduser() / "memory_graph.sqlite")


def _backup(db_path: str, backup_dir: str = "") -> str:
    source = Path(db_path)
    target_dir = Path(backup_dir).expanduser() if backup_dir else source.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = target_dir / f"{source.stem}.pre-reconcile-{stamp}.sqlite"
    suffix = 1
    while target.exists():
        target = target_dir / f"{source.stem}.pre-reconcile-{stamp}-{suffix}.sqlite"
        suffix += 1
    connection = sqlite3.connect(str(source), timeout=5.0)
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    finally:
        connection.close()
    return str(target)


def _meta(raw: object) -> dict[str, Any]:
    if not isinstance(raw, (str, bytes, bytearray)) or not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _chunks(items: list[str], size: int = 500) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _evidence(meta: dict[str, Any]) -> list[str]:
    items = meta.get("evidence")
    if not isinstance(items, list):
        return []
    return [str(item) for item in items if str(item)]


def _close(
    connection: sqlite3.Connection,
    edge_id: int,
    metadata: dict[str, Any],
    now: str,
    reason: str,
    extra: dict[str, Any] | None = None,
) -> None:
    meta = dict(metadata)
    meta["closed_reason"] = reason
    meta["closed_at"] = now
    if extra:
        meta.update(extra)
    connection.execute(
        "UPDATE memory_edges SET valid_to=?, metadata=? WHERE edge_id=?",
        (now, json.dumps(meta, ensure_ascii=False), edge_id),
    )


def _disputed_older(
    connection: sqlite3.Connection,
) -> tuple[set[str], dict[str, str]]:
    rows = connection.execute(
        "SELECT from_id, to_id FROM memory_edges WHERE type='disputes'"
    ).fetchall()
    node_ids = {str(row[0]) for row in rows} | {str(row[1]) for row in rows}
    created: dict[str, str] = {}
    if node_ids:
        for chunk in _chunks(sorted(node_ids)):
            placeholders = ",".join("?" for _ in chunk)
            for node_id, created_at in connection.execute(
                "SELECT node_id, created_at FROM memory_nodes "
                f"WHERE node_id IN ({placeholders})",
                chunk,
            ).fetchall():
                created[str(node_id)] = str(created_at or "")
    older: set[str] = set()
    for left, right in rows:
        left, right = str(left), str(right)
        left_at = created.get(left, "")
        right_at = created.get(right, "")
        if left_at and right_at:
            older.add(right if left_at >= right_at else left)
    return older, created


def _fact_columns(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[1]) for row in connection.execute("PRAGMA table_info(memory_edges)")
    }


def _resolve_subject_conflicts(
    connection: sqlite3.Connection,
    from_id: str,
    now: str,
    *,
    dry_run: bool = False,
) -> int:
    columns = _fact_columns(connection)
    v6 = {"slot", "confidence"} <= columns
    v7 = {"functional"} <= columns
    slot_expr = "slot" if v6 else "''"
    confidence_expr = "confidence" if v6 else "NULL"
    functional_expr = "functional" if v7 else "NULL"
    rows: list[tuple[Any, ...]] = connection.execute(
        f"SELECT edge_id, to_id, predicate, {slot_expr}, {functional_expr}, "
        f"{confidence_expr}, supports, valid_from, metadata FROM memory_edges "
        "WHERE from_id=? AND type='fact' AND valid_to IS NULL",
        (from_id,),
    ).fetchall()
    groups: dict[tuple[str, str], list[tuple[Any, ...]]] = {}
    for row in rows:
        (
            edge_id,
            to_id,
            predicate,
            slot,
            functional,
            confidence,
            supports,
            valid_from,
            metadata,
        ) = row
        slot_key = fact_rules.normalize_slot(slot)
        if slot_key and fact_rules.is_functional(slot, functional):
            groups.setdefault(("slot", slot_key), []).append(row)
        if fact_rules.is_functional(slot, functional) and predicate:
            groups.setdefault(("predicate", str(predicate)), []).append(row)
    closed: set[int] = set()
    closed_count = 0
    for group in groups.values():
        if len({str(row[1]) for row in group}) < 2:
            continue
        group.sort(
            key=lambda row: (
                row[5] is not None,
                row[5] or 0.0,
                int(row[6] or 0),
                str(row[7] or ""),
                int(row[0]),
            ),
            reverse=True,
        )
        for row in group[1:]:
            edge_id = int(row[0])
            if edge_id in closed:
                continue
            closed.add(edge_id)
            closed_count += 1
            if dry_run:
                continue
            _close(
                connection,
                edge_id,
                _meta(row[8]),
                now,
                "reconciled_conflict",
            )
            connection.execute(
                "UPDATE memory_edges SET contradicts=contradicts+1 WHERE edge_id=?",
                (edge_id,),
            )
    return closed_count


def run(
    db_path: str,
    *,
    dry_run: bool = True,
    limit: int = 200,
    cursor: str = "",
    offset: int = 0,
    backup_dir: str = "",
) -> dict[str, Any]:
    if not Path(db_path).is_file():
        raise ValueError(f"database not found: {db_path}")
    now = datetime.now().isoformat()
    report: dict[str, Any] = {
        "db": db_path,
        "dry_run": dry_run,
        "backup": None,
        "examined": 0,
        "closed": 0,
        "updated_support": 0,
        "conflicts_closed": 0,
        "remaining": 0,
        "truncated": False,
        "cursor": str(cursor or ""),
        "next_cursor": "",
        "offset": int(offset or 0),
        "limit": int(limit or 0),
    }
    if not dry_run:
        report["backup"] = _backup(db_path, backup_dir)
    opener = store.readonly_connect if dry_run else store.connect
    with opener(db_path) as connection:
        cursor_id = 0
        if str(cursor or "").strip():
            try:
                cursor_id = int(str(cursor).strip())
            except ValueError:
                cursor_id = 0
        total_row = connection.execute(
            "SELECT COUNT(*) FROM memory_edges WHERE type='fact' "
            "AND valid_to IS NULL AND edge_id > ?",
            (cursor_id,),
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        query = (
            "SELECT edge_id, from_id, metadata FROM memory_edges WHERE type='fact' "
            "AND valid_to IS NULL AND edge_id > ? ORDER BY edge_id"
        )
        params: list[Any] = [cursor_id]
        if int(limit or 0) > 0:
            query += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset or 0)])
        elif int(offset or 0) > 0:
            query += " LIMIT -1 OFFSET ?"
            params.append(int(offset or 0))
        rows = connection.execute(query, params).fetchall()
        if not rows:
            report["remaining"] = max(0, total - int(offset or 0))
            report["truncated"] = report["remaining"] > 0
            return report
        report["examined"] = len(rows)
        report["remaining"] = max(0, total - int(offset or 0) - len(rows))
        report["truncated"] = report["remaining"] > 0
        report["next_cursor"] = str(rows[-1][0]) if report["truncated"] else ""
        older_disputed, _created = _disputed_older(connection)
        evidence_ids: set[str] = set()
        parsed_rows: list[tuple[int, str, dict[str, Any], list[str]]] = []
        for edge_id, from_id, raw in rows:
            meta = _meta(raw)
            evidence = _evidence(meta)
            evidence_ids.update(evidence)
            parsed_rows.append((int(edge_id), str(from_id), meta, evidence))
        statuses: dict[str, str] = {}
        if evidence_ids:
            for chunk in _chunks(sorted(evidence_ids)):
                placeholders = ",".join("?" for _ in chunk)
                for node_id, status in connection.execute(
                    "SELECT node_id, status FROM memory_nodes "
                    f"WHERE node_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    statuses[str(node_id)] = str(status or "")
        touched_subjects: set[str] = {from_id for _eid, from_id, _m, _ev in parsed_rows}
        for edge_id, from_id, meta, evidence in parsed_rows:
            if not evidence:
                continue
            active: list[str] = []
            removed: list[str] = []
            for item in evidence:
                status = statuses.get(item)
                inactive = status is not None and status != "active"
                if inactive or item in older_disputed:
                    removed.append(item)
                    continue
                if item not in active:
                    active.append(item)
            if not active and len(removed) == len(evidence):
                if not dry_run:
                    _close(
                        connection,
                        edge_id,
                        meta,
                        now,
                        "superseded_evidence",
                        {"superseded_memory_ids": removed},
                    )
                report["closed"] += 1
                continue
            if removed:
                updated = dict(meta)
                updated["evidence"] = active
                updated["superseded_evidence"] = removed
                if not dry_run:
                    connection.execute(
                        "UPDATE memory_edges SET supports=?, metadata=? "
                        "WHERE edge_id=?",
                        (len(active), json.dumps(updated, ensure_ascii=False), edge_id),
                    )
                report["updated_support"] += 1
        for from_id in sorted(touched_subjects):
            report["conflicts_closed"] += _resolve_subject_conflicts(
                connection, from_id, now, dry_run=dry_run
            )
        if not dry_run:
            connection.commit()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--backup-dir", default="")
    args = parser.parse_args()
    db_path = args.db or _default_db()
    report = run(
        str(Path(db_path).expanduser()),
        dry_run=args.dry_run,
        limit=max(0, args.limit),
        cursor=args.cursor,
        offset=max(0, args.offset),
        backup_dir=args.backup_dir,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
