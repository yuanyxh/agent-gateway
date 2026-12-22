#!/usr/bin/env python3
"""Review, approve or reject entity merge candidates."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.services.memory import entity_merge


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
    target = target_dir / f"{source.stem}.pre-merge-review-{stamp}.sqlite"
    suffix = 1
    while target.exists():
        target = target_dir / f"{source.stem}.pre-merge-review-{stamp}-{suffix}.sqlite"
        suffix += 1
    connection = sqlite3.connect(str(source), timeout=5.0)
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    finally:
        connection.close()
    return str(target)


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Review entity merge candidates")
    parser.add_argument("--db", default="")
    parser.add_argument("--backup-dir", default="")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("summary")
    list_parser = sub.add_parser("list")
    list_parser.add_argument(
        "--kind",
        default="actionable",
        choices=(
            "actionable",
            "all",
            "low_confidence",
            "blocked",
            "judge_unavailable",
            "rejected",
        ),
    )
    list_parser.add_argument("--limit", type=int, default=50)
    list_parser.add_argument("--offset", type=int, default=0)
    list_parser.add_argument("--min-score", type=float, default=None)
    list_parser.add_argument("--max-score", type=float, default=None)
    list_parser.add_argument("--include-resolved", action="store_true")
    approve = sub.add_parser("approve")
    approve.add_argument("merge_id", type=int)
    approve.add_argument("--reason", default="")
    approve.add_argument("--allow-blocked", action="store_true")
    approve.add_argument("--no-refresh-embedding", action="store_true")
    reject = sub.add_parser("reject")
    reject.add_argument("merge_id", type=int)
    reject.add_argument("--note", default="")
    reject_blocked = sub.add_parser("reject-blocked")
    reject_blocked.add_argument("--apply", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    db_path = args.db or _default_db()
    if not Path(db_path).is_file():
        raise SystemExit(f"database not found: {db_path}")
    if args.command == "summary":
        _print(entity_merge.merge_candidate_summary(db_path))
        return 0
    if args.command == "list":
        _print(
            entity_merge.list_merge_candidates(
                db_path,
                kind=args.kind,
                limit=args.limit,
                offset=args.offset,
                min_score=args.min_score,
                max_score=args.max_score,
                include_resolved=args.include_resolved,
            )
        )
        return 0
    if args.command == "approve":
        backup = _backup(db_path, args.backup_dir)
        payload = entity_merge.approve_merge_candidate(
            args.merge_id,
            reason=args.reason,
            allow_blocked=args.allow_blocked,
            refresh_embedding=not args.no_refresh_embedding,
            db_path=db_path,
        )
        payload["backup"] = backup
        _print(payload)
        return 0 if payload.get("ok") else 1
    if args.command == "reject":
        backup = _backup(db_path, args.backup_dir)
        payload = entity_merge.reject_merge_candidate(
            args.merge_id, note=args.note, db_path=db_path
        )
        payload["backup"] = backup
        _print(payload)
        return 0 if payload.get("ok") else 1
    if args.command == "reject-blocked":
        if not args.apply:
            _print(
                entity_merge.reject_blocked_candidates(db_path=db_path, dry_run=True)
            )
            return 0
        preview = entity_merge.reject_blocked_candidates(db_path=db_path, dry_run=True)
        if preview["matched"] == 0:
            payload = preview
            payload["backup"] = None
        else:
            backup = _backup(db_path, args.backup_dir)
            payload = entity_merge.reject_blocked_candidates(
                db_path=db_path, dry_run=False
            )
            payload["backup"] = backup
        _print(payload)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
