"""Backfill v12 scope columns on an existing memory_graph.sqlite database."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import personal_scope_id
from agent_gateway.core.storage import MEMORY_SCHEMA_VERSION
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import scope_store, store

logger = logging.getLogger("server")


def _event(event: Event, **fields: object) -> None:
    payload: dict[str, object] = {
        "ts": format_utc_timestamp(),
        "msg": str(event),
        "event": str(event),
    }
    payload.update(fields)
    logger.info(json.dumps(payload, ensure_ascii=False))


def _unique_backup_path(db_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    base = db_path.with_name(f"{db_path.stem}.pre-scope-{stamp}.sqlite")
    target = base
    suffix = 1
    while target.exists():
        target = db_path.with_name(f"{db_path.stem}.pre-scope-{stamp}-{suffix}.sqlite")
        suffix += 1
    return target


def _backup(connection: sqlite3.Connection, db_path: Path) -> Path:
    target = _unique_backup_path(db_path)
    connection.commit()
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    except BaseException:
        if target.exists():
            target.unlink()
        raise
    return target


def _needs_upgrade(connection: sqlite3.Connection) -> bool:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version < MEMORY_SCHEMA_VERSION:
        return True
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(memory_nodes)")
    }
    return "owner_scope_id" not in columns


def _default_user(raw: str) -> str:
    return raw.strip() or (os.environ.get("GATEWAY_USER_ID") or "").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--tenant-id", default="local")
    parser.add_argument("--user-id", default="")
    parser.add_argument("--default-scope", default=None)
    parser.add_argument("--default-scope-name", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--cursor", default=None)
    args = parser.parse_args(argv)
    apply = bool(args.apply) and not bool(args.dry_run)
    db_path = Path(args.db).expanduser()
    if not db_path.is_file():
        print(json.dumps({"ok": False, "error_code": "file_not_found"}))
        return 1
    user_id = _default_user(args.user_id)
    connection = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        upgrade = _needs_upgrade(connection)
        pending = scope_store.scope_backfill_status(connection)
        if not apply:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "needs_upgrade": upgrade,
                        "pending": pending,
                        "remaining": sum(pending.values()),
                        "truncated": True,
                        "next_cursor": args.cursor,
                    }
                )
            )
            return 0
        if not user_id and not args.default_scope:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error_code": "scope_required",
                        "error": "specify --user-id, GATEWAY_USER_ID, or --default-scope",
                    }
                )
            )
            return 1
        try:
            backup_path = _backup(connection, db_path)
        except Exception as exc:  # noqa: BLE001 - report backup failure as JSON
            _event(
                Event.MIGRATION_BACKUP_FAILED,
                error=type(exc).__name__,
            )
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error_code": "migration_backup_failed",
                        "error": type(exc).__name__,
                    }
                )
            )
            return 1
        if upgrade:
            connection.commit()
            connection.close()
            context = TenantContext(args.tenant_id, user_id, str(db_path.parent))
            with bind_tenant_context(context):
                with store.connect(
                    str(db_path),
                    default_scope_id=args.default_scope,
                    default_scope_name=args.default_scope_name,
                ):
                    pass
            remaining: dict[str, int] = {}
            check = sqlite3.connect(str(db_path), timeout=10.0)
            try:
                remaining = scope_store.scope_backfill_status(check)
            finally:
                check.close()
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": False,
                        "mode": "full_upgrade",
                        "backup": str(backup_path),
                        "tenant_id": args.tenant_id,
                        "default_scope_id": args.default_scope
                        or personal_scope_id(args.tenant_id, user_id),
                        "updated": 0,
                        "remaining": sum(remaining.values()),
                        "truncated": False,
                        "next_cursor": None,
                    }
                )
            )
            return 0
        result = scope_store.migrate_scope_v12(
            connection,
            args.tenant_id,
            user_id,
            limit=max(1, args.limit),
            cursor=args.cursor,
            default_scope_id=args.default_scope,
            default_scope_name=args.default_scope_name,
        )
        connection.commit()
        payload = {"ok": True, "dry_run": False, "backup": str(backup_path)}
        payload.update(result)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI reports JSON failures
        print(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "migration_failed",
                    "error": type(exc).__name__,
                }
            )
        )
        return 1
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


if __name__ == "__main__":
    sys.exit(main())
