"""Tenant-scoped outbox, tombstone, scan, orphan and state store."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from agent_gateway.core import storage
from agent_gateway.services.storage.enterprise_sqlite import (
    is_enterprise_sqlite,
    open_readonly_store,
    open_store as durable_connect,
    store_connection as durable_connection,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext, current_tenant_context

LEASE_SECONDS = 60.0
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 3600.0
MAX_ATTEMPTS = 20
SCAN_LEASE_KEY = "projection.scan_lease"
SCAN_LEASE_SECONDS = 300.0
MAX_RETAINED_COMPLETE_SCANS = 1
PRUNE_MAX_SCANS_PER_BATCH = 50
PRUNE_MAX_ROWS_PER_BATCH = 2000
PRUNE_BATCH_BUDGET_S = 0.2
PRUNE_MAX_BATCHES = 5
PRUNE_CURSOR_KEY = "prune.cursor"
PRUNE_VACUUM_INTERVAL_S = 86400.0
PRUNE_VACUUM_STATE_KEY = "prune.last_vacuum"

logger = setup_logging("server")


def _encode_prune_cursor(completed_at: float, scan_id: str) -> str:
    return f"{completed_at:.6f}:{scan_id}"


def _decode_prune_cursor(cursor: str) -> tuple[float, str]:
    completed_at, scan_id = cursor.split(":", 1)
    return float(completed_at), scan_id


SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_projection_outbox (
  job_id INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  layer TEXT NOT NULL,
  source_id TEXT NOT NULL,
  operation TEXT NOT NULL,
  generation INTEGER NOT NULL DEFAULT 0,
  payload_digest TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  lease_owner TEXT NOT NULL DEFAULT '',
  lease_until REAL,
  last_error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projection_outbox_ready
  ON memory_projection_outbox(state, next_attempt_at, lease_until);
CREATE INDEX IF NOT EXISTS idx_projection_outbox_source
  ON memory_projection_outbox(layer, source_id);

CREATE TABLE IF NOT EXISTS memory_projection_tombstones (
  tombstone_id INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  layer TEXT NOT NULL,
  source_id TEXT NOT NULL,
  node_id TEXT NOT NULL DEFAULT '',
  point_id TEXT NOT NULL DEFAULT '',
  generation INTEGER NOT NULL DEFAULT 0,
  payload_digest TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  primary_deleted INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  confirmed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_projection_tombstones_pending
  ON memory_projection_tombstones(status, layer, source_id);

CREATE TABLE IF NOT EXISTS memory_projection_scans (
  scan_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'running',
  cursor TEXT NOT NULL DEFAULT '',
  page_size INTEGER NOT NULL DEFAULT 256,
  layers TEXT NOT NULL DEFAULT '["hot","cold"]',
  processed INTEGER NOT NULL DEFAULT 0,
  pages INTEGER NOT NULL DEFAULT 0,
  orphan_candidates INTEGER NOT NULL DEFAULT 0,
  isolated_orphans INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  started_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  completed_at REAL
);

CREATE TABLE IF NOT EXISTS memory_projection_scan_seen (
  scan_id TEXT NOT NULL,
  layer TEXT NOT NULL,
  source_id TEXT NOT NULL,
  payload_digest TEXT NOT NULL DEFAULT '',
  first_seen_at REAL NOT NULL,
  last_seen_at REAL NOT NULL,
  PRIMARY KEY (scan_id, layer, source_id)
);

CREATE TABLE IF NOT EXISTS memory_projection_orphans (
  scope_id TEXT NOT NULL DEFAULT '',
  layer TEXT NOT NULL,
  source_id TEXT NOT NULL,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'candidate',
  rounds INTEGER NOT NULL DEFAULT 0,
  first_scan_id TEXT NOT NULL DEFAULT '',
  last_scan_id TEXT NOT NULL DEFAULT '',
  first_missing_at REAL NOT NULL,
  last_missing_at REAL NOT NULL,
  isolated_at REAL,
  metadata TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (scope_id, layer, source_id)
);

CREATE TABLE IF NOT EXISTS memory_projection_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at REAL NOT NULL
);
"""


class SyncStore:
    """SQLite sync state scoped to one tenant root."""

    def __init__(
        self,
        context: TenantContext | None = None,
        path: str | None = None,
        *,
        now_fn: Callable[[], float] = time.time,
        lease_s: float = LEASE_SECONDS,
        trash_root: str | None = None,
    ) -> None:
        if context is not None:
            self.context = context
        else:
            bound = current_tenant_context()
            self.context = bound if bound is not None else TenantContext.default_local()
        self.path = (
            Path(path).expanduser()
            if path
            else Path(self.context.path(storage.MEMORY_SYNC_DB))
        )
        self.tenant_id = self.context.tenant_id
        self.user_id = self.context.user_id
        self.now_fn = now_fn
        self.lease_s = float(lease_s)
        self.trash_root = trash_root

    def _scope_id(self) -> str:
        from agent_gateway.core.principal import personal_scope_id
        from agent_gateway.core.scope import request_scope_id

        bound = request_scope_id(self.context)
        if bound:
            return bound
        return personal_scope_id(self.tenant_id, self.user_id)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with durable_connection(
            str(self.path),
            tenant_id=self.tenant_id,
            schema=SCHEMA,
            catalog_schema=SCHEMA,
            trash_root=self.trash_root,
        ) as connection:
            connection.row_factory = sqlite3.Row
            self._ensure_scope_columns(connection)
            yield connection

    def _legacy_scope_migration_allowed(self) -> bool:
        if self.tenant_id == "local":
            return True
        from agent_gateway.core.scope import current_principal

        principal = current_principal()
        return principal is not None and principal.mode == "local"

    def _ensure_scope_columns(self, connection: sqlite3.Connection) -> None:
        tables = (
            "memory_projection_outbox",
            "memory_projection_tombstones",
            "memory_projection_scans",
        )
        migration_allowed = self._legacy_scope_migration_allowed()
        fallback_scope = self._scope_id() if migration_allowed else ""
        changed = False
        for table in tables:
            columns = {
                str(row[1])
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if columns and "scope_id" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN scope_id TEXT NOT NULL DEFAULT ''"
                )
                changed = True
            if columns and fallback_scope:
                legacy_row = connection.execute(
                    f"SELECT 1 FROM {table} WHERE scope_id='' LIMIT 1"
                ).fetchone()
                if legacy_row is not None:
                    connection.execute(
                        f"UPDATE {table} SET scope_id=? WHERE scope_id=''",
                        (fallback_scope,),
                    )
                    changed = True
        orphan_cols = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(memory_projection_orphans)"
            ).fetchall()
        }
        if orphan_cols and "scope_id" not in orphan_cols:
            connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "ALTER TABLE memory_projection_orphans RENAME TO _orphans_old"
            )
            connection.execute(
                """
                CREATE TABLE memory_projection_orphans (
                  scope_id TEXT NOT NULL DEFAULT '',
                  layer TEXT NOT NULL,
                  source_id TEXT NOT NULL,
                  tenant_id TEXT NOT NULL,
                  user_id TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'candidate',
                  rounds INTEGER NOT NULL DEFAULT 0,
                  first_scan_id TEXT NOT NULL DEFAULT '',
                  last_scan_id TEXT NOT NULL DEFAULT '',
                  first_missing_at REAL NOT NULL,
                  last_missing_at REAL NOT NULL,
                  isolated_at REAL,
                  metadata TEXT NOT NULL DEFAULT '{}',
                  PRIMARY KEY (scope_id, layer, source_id)
                )
                """
            )
            connection.execute(
                "INSERT INTO memory_projection_orphans SELECT ?, layer, source_id, "
                "tenant_id, user_id, status, rounds, first_scan_id, last_scan_id, "
                "first_missing_at, last_missing_at, isolated_at, metadata "
                "FROM _orphans_old",
                (fallback_scope,),
            )
            connection.execute("DROP TABLE _orphans_old")
            changed = True
        elif orphan_cols and fallback_scope:
            legacy_row = connection.execute(
                "SELECT 1 FROM memory_projection_orphans WHERE scope_id='' LIMIT 1"
            ).fetchone()
            if legacy_row is not None:
                cursor = connection.execute(
                    "UPDATE memory_projection_orphans SET scope_id=? WHERE scope_id=''",
                    (fallback_scope,),
                )
                changed = changed or cursor.rowcount > 0
        connection.commit()

    def enqueue_intent(
        self,
        layer: str,
        source_id: str,
        operation: str,
        generation: int,
        payload_digest: str,
    ) -> int:
        layer = str(layer or "").strip().lower()
        source_id = str(source_id or "").strip()
        operation = str(operation or "").strip().lower()
        if not layer or not source_id or not operation:
            raise ValueError("layer, source_id and operation are required")
        now = float(self.now_fn())
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO memory_projection_outbox
                  (tenant_id, user_id, scope_id, layer, source_id, operation,
                   generation, payload_digest, state, attempts, next_attempt_at,
                   created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, ?, ?)
                """,
                (
                    self.tenant_id,
                    self.user_id,
                    self._scope_id(),
                    layer,
                    source_id,
                    operation,
                    int(generation),
                    str(payload_digest or ""),
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid or 0)

    def rekey_job(
        self, job_id: int, source_id: str, payload_digest: str | None = None
    ) -> bool:
        now = float(self.now_fn())
        with self._connection() as connection:
            if payload_digest is None:
                cursor = connection.execute(
                    "UPDATE memory_projection_outbox SET source_id=?, updated_at=? "
                    "WHERE job_id=?",
                    (source_id, now, int(job_id)),
                )
            else:
                cursor = connection.execute(
                    "UPDATE memory_projection_outbox "
                    "SET source_id=?, payload_digest=?, updated_at=? WHERE job_id=?",
                    (source_id, payload_digest, now, int(job_id)),
                )
            return cursor.rowcount > 0

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memory_projection_outbox WHERE job_id=?",
                (int(job_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def claim(
        self,
        limit: int,
        lease_s: float | None = None,
        owner: str = "",
    ) -> list[dict[str, Any]]:
        if int(limit) <= 0:
            return []
        now = float(self.now_fn())
        lease = float(self.lease_s if lease_s is None else lease_s)
        lease_owner = owner or f"pid:{os.getpid()}"
        claimed: list[dict[str, Any]] = []
        legacy_filter = (
            "" if self._legacy_scope_migration_allowed() else "AND scope_id != ''"
        )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE memory_projection_outbox
                SET state='quarantined',
                    lease_owner='', lease_until=NULL, updated_at=?,
                    last_error=CASE WHEN last_error='' THEN 'attempts exhausted'
                                    ELSE last_error END
                WHERE attempts >= ?
                  AND (state='pending'
                       OR (state='leased'
                           AND (lease_until IS NULL OR lease_until <= ?)))
                """,
                (now, MAX_ATTEMPTS, now),
            )
            rows = connection.execute(
                f"""
                SELECT job_id FROM memory_projection_outbox
                WHERE state IN ('pending','leased')
                  AND next_attempt_at <= ?
                  AND (state='pending' OR lease_until IS NULL OR lease_until <= ?)
                  AND attempts < ?
                  {legacy_filter}
                ORDER BY job_id LIMIT ?
                """,
                (now, now, MAX_ATTEMPTS, int(limit)),
            ).fetchall()
            for row in rows:
                job_id = int(row["job_id"])
                connection.execute(
                    """
                    UPDATE memory_projection_outbox
                    SET state='leased', attempts=attempts+1, lease_owner=?,
                        lease_until=?, updated_at=?
                    WHERE job_id=?
                    """,
                    (lease_owner, now + lease, now, job_id),
                )
                updated = connection.execute(
                    "SELECT * FROM memory_projection_outbox WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if updated is not None:
                    claimed.append(dict(updated))
            connection.commit()
        return claimed

    def renew(
        self,
        job_id: int,
        owner: str,
        *,
        lease_s: float | None = None,
    ) -> bool:
        if not owner:
            return False
        now = float(self.now_fn())
        lease = float(self.lease_s if lease_s is None else lease_s)
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE memory_projection_outbox
                SET lease_until=?, updated_at=?
                WHERE job_id=? AND state='leased' AND lease_owner=?
                """,
                (now + lease, now, int(job_id), owner),
            )
            return cursor.rowcount > 0

    def fail(
        self,
        job_id: int,
        error: str,
        backoff: float | None = None,
        *,
        owner: str = "",
        respect_lease: bool = False,
    ) -> bool:
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM memory_projection_outbox WHERE job_id=?",
                (int(job_id),),
            ).fetchone()
            if row is None or str(row["state"]) == "done":
                connection.commit()
                return False
            if owner and str(row["lease_owner"] or "") != owner:
                connection.commit()
                return False
            lease_until = row["lease_until"]
            if (
                respect_lease
                and not owner
                and str(row["state"]) == "leased"
                and (lease_until is None or float(lease_until) > now)
            ):
                connection.commit()
                return False
            attempts = int(row["attempts"] or 0)
            if attempts >= MAX_ATTEMPTS:
                connection.execute(
                    """
                    UPDATE memory_projection_outbox
                    SET state='quarantined', attempts=?, lease_owner='',
                        lease_until=NULL, last_error=?, updated_at=?
                    WHERE job_id=?
                    """,
                    (attempts, str(error or "")[:2000], now, int(job_id)),
                )
            else:
                delay = (
                    max(0.0, float(backoff))
                    if backoff is not None
                    else min(
                        BACKOFF_BASE_SECONDS * (2 ** max(0, max(1, attempts) - 1)),
                        BACKOFF_MAX_SECONDS,
                    )
                )
                connection.execute(
                    """
                    UPDATE memory_projection_outbox
                    SET state='pending', attempts=?, next_attempt_at=?,
                        lease_owner='', lease_until=NULL, last_error=?, updated_at=?
                    WHERE job_id=?
                    """,
                    (
                        attempts,
                        now + delay,
                        str(error or "")[:2000],
                        now,
                        int(job_id),
                    ),
                )
            connection.commit()
        return True

    def ack(self, job_id: int, *, owner: str = "", respect_lease: bool = False) -> bool:
        now = float(self.now_fn())
        with self._connection() as connection:
            row = connection.execute(
                "SELECT state, lease_owner, lease_until FROM memory_projection_outbox "
                "WHERE job_id=?",
                (int(job_id),),
            ).fetchone()
            if row is None:
                return False
            if owner and str(row["lease_owner"] or "") != owner:
                return False
            lease_until = row["lease_until"]
            if (
                respect_lease
                and not owner
                and str(row["state"]) == "leased"
                and (lease_until is None or float(lease_until) > now)
            ):
                return False
            cursor = connection.execute(
                """
                UPDATE memory_projection_outbox
                SET state='done', lease_owner='', lease_until=NULL,
                    last_error='', updated_at=?
                WHERE job_id=?
                """,
                (now, int(job_id)),
            )
            return cursor.rowcount > 0

    def requeue_quarantine(self, limit: int = 100) -> int:
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if int(limit) <= 0:
                cursor = connection.execute(
                    """
                    UPDATE memory_projection_outbox
                    SET state='pending', attempts=0, next_attempt_at=?,
                        lease_owner='', lease_until=NULL, last_error='', updated_at=?
                    WHERE state='quarantined'
                    """,
                    (now, now),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE memory_projection_outbox
                    SET state='pending', attempts=0, next_attempt_at=?,
                        lease_owner='', lease_until=NULL, last_error='', updated_at=?
                    WHERE job_id IN (
                      SELECT job_id FROM memory_projection_outbox
                      WHERE state='quarantined' ORDER BY job_id LIMIT ?
                    )
                    """,
                    (now, now, int(limit)),
                )
            count = cursor.rowcount
            connection.commit()
        return int(count)

    def queue_stats(self, scope_filter: Any = None) -> dict[str, Any]:
        from agent_gateway.core.scope import current_scope_filter

        selected = scope_filter or current_scope_filter()
        with self._connection() as connection:
            return _queue_stats(connection, float(self.now_fn()), selected)

    def record_tombstone(
        self,
        layer: str,
        source_id: str,
        *,
        node_id: str = "",
        point_id: str = "",
        generation: int = 0,
        reason: str = "",
        payload_digest: str = "",
        scope_id: str | None = None,
    ) -> int:
        layer = str(layer or "").strip().lower()
        source_id = str(source_id or "").strip()
        if not layer or not source_id:
            raise ValueError("layer and source_id are required")
        now = float(self.now_fn())
        graph_node = str(node_id or source_id)
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT tombstone_id FROM memory_projection_tombstones
                WHERE scope_id=? AND layer=? AND source_id=? AND status='pending'
                ORDER BY tombstone_id DESC LIMIT 1
                """,
                (resolved_scope, layer, source_id),
            ).fetchone()
            if existing is not None:
                tombstone_id = int(existing["tombstone_id"])
                connection.execute(
                    """
                    UPDATE memory_projection_tombstones
                    SET node_id=CASE WHEN ?!='' THEN ? ELSE node_id END,
                        point_id=CASE WHEN ?!='' THEN ? ELSE point_id END,
                        generation=MAX(generation, ?),
                        reason=CASE WHEN ?!='' THEN ? ELSE reason END,
                        payload_digest=CASE WHEN ?!='' THEN ? ELSE payload_digest END,
                        updated_at=?
                    WHERE tombstone_id=?
                    """,
                    (
                        graph_node,
                        graph_node,
                        point_id,
                        point_id,
                        int(generation),
                        reason,
                        reason,
                        payload_digest,
                        payload_digest,
                        now,
                        tombstone_id,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO memory_projection_tombstones
                      (tenant_id, user_id, scope_id, layer, source_id, node_id,
                       point_id, generation, payload_digest, reason, status,
                       primary_deleted, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
                    """,
                    (
                        self.tenant_id,
                        self.user_id,
                        resolved_scope,
                        layer,
                        source_id,
                        graph_node,
                        point_id,
                        int(generation),
                        payload_digest,
                        reason,
                        now,
                        now,
                    ),
                )
                tombstone_id = int(cursor.lastrowid or 0)
            connection.commit()
        return tombstone_id

    def mark_primary_deleted(self, tombstone_id: int) -> bool:
        now = float(self.now_fn())
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE memory_projection_tombstones SET primary_deleted=1, updated_at=? "
                "WHERE tombstone_id=? AND status='pending'",
                (now, int(tombstone_id)),
            )
            return cursor.rowcount > 0

    def confirm_tombstone(
        self, tombstone_id: int | str | None = None, source_id: str = ""
    ) -> bool:
        now = float(self.now_fn())
        with self._connection() as connection:
            if isinstance(tombstone_id, str) and source_id:
                row = connection.execute(
                    "SELECT tombstone_id FROM memory_projection_tombstones "
                    "WHERE layer=? AND source_id=? AND status='pending' "
                    "ORDER BY tombstone_id DESC LIMIT 1",
                    (tombstone_id, str(source_id)),
                ).fetchone()
                if row is None:
                    return False
                resolved_id = int(row["tombstone_id"])
            elif tombstone_id is None:
                return False
            else:
                resolved_id = int(tombstone_id)
            cursor = connection.execute(
                """
                UPDATE memory_projection_tombstones
                SET status='confirmed', primary_deleted=1, confirmed_at=?, updated_at=?
                WHERE tombstone_id=?
                """,
                (now, now, resolved_id),
            )
            return cursor.rowcount > 0

    def get_tombstone(self, tombstone_id: int) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memory_projection_tombstones WHERE tombstone_id=?",
                (int(tombstone_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def pending_tombstone(
        self, layer: str, source_id: str, *, scope_id: str | None = None
    ) -> dict[str, Any] | None:
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM memory_projection_tombstones
                WHERE scope_id=? AND layer=? AND source_id=? AND status='pending'
                ORDER BY tombstone_id DESC LIMIT 1
                """,
                (resolved_scope, str(layer), str(source_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def has_pending_tombstone(self, layer: str, source_id: str) -> bool:
        return self.pending_tombstone(layer, source_id) is not None

    def latest_tombstone(
        self, layer: str, source_id: str, *, scope_id: str | None = None
    ) -> dict[str, Any] | None:
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memory_projection_tombstones "
                "WHERE scope_id=? AND layer=? AND source_id=? "
                "ORDER BY tombstone_id DESC LIMIT 1",
                (resolved_scope, str(layer), str(source_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def ack_delete_jobs(
        self, layer: str, source_id: str, *, max_generation: int | None = None
    ) -> int:
        now = float(self.now_fn())
        resolved_scope = self._scope_id()
        scope_sql = " AND scope_id=?" if resolved_scope else ""
        params: list[Any] = [
            now,
            str(layer),
            str(source_id),
            max_generation,
            max_generation,
            max_generation,
        ]
        if resolved_scope:
            params.append(resolved_scope)
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE memory_projection_outbox
                SET state='done', lease_owner='', lease_until=NULL,
                    last_error='', updated_at=?
                WHERE layer=? AND source_id=?
                  AND operation IN ('delete','purge','remove')
                  AND state IN ('pending','leased')
                  AND (? IS NULL OR ? <= 0 OR generation <= ?)
                """
                + scope_sql,
                params,
            )
            return int(cursor.rowcount)

    def list_tombstones(
        self,
        *,
        status: str = "pending",
        limit: int = 1000,
        scope_id: str | None = None,
    ) -> list[dict[str, Any]]:
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if resolved_scope:
            clauses.append("scope_id=?")
            params.append(resolved_scope)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(int(limit))
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_projection_tombstones "
                f"{where}ORDER BY tombstone_id LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def create_scan(
        self,
        scan_id: str,
        *,
        layers: tuple[str, ...],
        page_size: int,
    ) -> dict[str, Any]:
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO memory_projection_scans
                  (scan_id, tenant_id, user_id, scope_id, status, cursor, page_size,
                   layers, started_at, updated_at)
                VALUES (?, ?, ?, ?, 'running', '', ?, ?, ?, ?)
                """,
                (
                    scan_id,
                    self.tenant_id,
                    self.user_id,
                    self._scope_id(),
                    int(page_size),
                    ",".join(layers),
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM memory_projection_scans WHERE scan_id=? AND scope_id=?",
                (scan_id, self._scope_id()),
            ).fetchone()
        if row is None:
            raise ValueError("scan_id already exists for another scope")
        return _scan_dict(row)

    def get_scan(self, scan_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memory_projection_scans WHERE scan_id=? AND scope_id=?",
                (scan_id, self._scope_id()),
            ).fetchone()
        return _scan_dict(row) if row is not None else None

    def get_active_scan(self) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memory_projection_scans "
                "WHERE status='running' AND scope_id=? "
                "ORDER BY updated_at DESC, started_at DESC LIMIT 1",
                (self._scope_id(),),
            ).fetchone()
        return _scan_dict(row) if row is not None else None

    def _archive_prune_rows(
        self,
        connection: sqlite3.Connection,
        sql: str,
        params: tuple[Any, ...],
        reason: str,
    ) -> bool:
        from agent_gateway.core import config
        from agent_gateway.services.archive.retention import (
            ArchiveManager,
            ArchiveSpec,
        )

        if not config.archive_enabled(self.context):
            return True
        cur = connection.execute(sql, params)
        columns = [d[0] for d in (cur.description or ())]
        rows = [dict(zip(columns, row)) for row in cur.fetchall()]
        if not rows:
            return True
        result = ArchiveManager(self.context).archive_batch(
            ArchiveSpec(
                name="projection_history",
                kind="rows",
                source=storage.MEMORY_SYNC_DB,
                scope_id=self._scope_id(),
            ),
            rows,
            meta={"reason": reason},
        )
        return not result.get("error")

    def prune_history(
        self,
        *,
        keep_days: float = 5.0,
        cursor: str | None = None,
        max_batches: int = PRUNE_MAX_BATCHES,
        batch_budget_s: float = PRUNE_BATCH_BUDGET_S,
    ) -> dict[str, int | bool | str]:
        now = float(self.now_fn())
        cutoff = now - max(0.0, float(keep_days)) * 86400.0
        scope = self._scope_id()
        legacy = self._legacy_scope_migration_allowed()
        scan_scope = "scope_id=?" + (" OR scope_id=''" if legacy else "")
        outbox_scope = "scope_id=?" + (" OR scope_id=''" if legacy else "")
        cursor_key = f"{PRUNE_CURSOR_KEY}.{scope}"
        vacuum_key = f"{PRUNE_VACUUM_STATE_KEY}.{scope}"
        summary: dict[str, int | bool | str] = {
            "scans": 0,
            "scan_seen": 0,
            "outbox_done": 0,
            "truncated": False,
            "remaining": 0,
        }
        truncated = False
        next_cursor = ""
        remaining = 0
        with self._connection() as connection:
            state_rows = connection.execute(
                "SELECT key, value FROM memory_projection_state WHERE key IN (?, ?)",
                (cursor_key, vacuum_key),
            ).fetchall()
            states = {str(row["key"]): str(row["value"]) for row in state_rows}
            active_cursor = cursor or states.get(cursor_key) or ""
            cursor_at, cursor_id = (
                _decode_prune_cursor(active_cursor) if active_cursor else (0.0, "")
            )
            call_started = time.monotonic()
            for _batch in range(max(1, max_batches)):
                connection.execute("BEGIN IMMEDIATE")
                keep_row = connection.execute(
                    "SELECT scan_id FROM memory_projection_scans "
                    f"WHERE status='complete' AND ({scan_scope}) "
                    "ORDER BY completed_at DESC, scan_id DESC LIMIT 1",
                    (scope,),
                ).fetchone()
                keep_id = str(keep_row["scan_id"]) if keep_row is not None else ""
                rows = connection.execute(
                    "SELECT scan_id, completed_at FROM memory_projection_scans "
                    f"WHERE status='complete' AND completed_at IS NOT NULL AND ({scan_scope}) "
                    "AND scan_id != ? "
                    "AND (completed_at > ? OR (completed_at = ? AND scan_id > ?)) "
                    "ORDER BY completed_at ASC, scan_id ASC LIMIT ?",
                    (
                        scope,
                        keep_id,
                        cursor_at,
                        cursor_at,
                        cursor_id,
                        PRUNE_MAX_SCANS_PER_BATCH,
                    ),
                ).fetchall()
                batch_rows = 0
                partial_scan = ""
                for row in rows:
                    scan_id = str(row["scan_id"])
                    seen_count = int(
                        connection.execute(
                            "SELECT COUNT(*) FROM memory_projection_scan_seen "
                            "WHERE scan_id=?",
                            (scan_id,),
                        ).fetchone()[0]
                    )
                    if batch_rows + seen_count > PRUNE_MAX_ROWS_PER_BATCH:
                        if batch_rows == 0 and seen_count > 0:
                            partial_scan = scan_id
                            limit = min(seen_count, PRUNE_MAX_ROWS_PER_BATCH)
                            segment = connection.execute(
                                "SELECT layer, source_id FROM memory_projection_scan_seen "
                                "WHERE scan_id=? LIMIT ?",
                                (scan_id, limit),
                            ).fetchall()
                            by_layer: dict[str, list[str]] = {}
                            for item in segment:
                                by_layer.setdefault(str(item["layer"]), []).append(
                                    str(item["source_id"])
                                )
                            for layer, source_ids in by_layer.items():
                                placeholders = ",".join("?" for _ in source_ids)
                                if self._archive_prune_rows(
                                    connection,
                                    "SELECT * FROM memory_projection_scan_seen "
                                    f"WHERE scan_id=? AND layer=? "
                                    f"AND source_id IN ({placeholders})",
                                    (scan_id, layer, *source_ids),
                                    "scan_seen_partial",
                                ):
                                    summary["scan_seen"] = int(
                                        summary["scan_seen"]
                                    ) + int(
                                        connection.execute(
                                            "DELETE FROM memory_projection_scan_seen "
                                            f"WHERE scan_id=? AND layer=? "
                                            f"AND source_id IN ({placeholders})",
                                            (scan_id, layer, *source_ids),
                                        ).rowcount
                                    )
                            batch_rows += len(segment)
                        break
                    if seen_count and self._archive_prune_rows(
                        connection,
                        "SELECT * FROM memory_projection_scan_seen WHERE scan_id=?",
                        (scan_id,),
                        "scan_seen",
                    ):
                        summary["scan_seen"] = int(summary["scan_seen"]) + int(
                            connection.execute(
                                "DELETE FROM memory_projection_scan_seen WHERE scan_id=?",
                                (scan_id,),
                            ).rowcount
                        )
                    if self._archive_prune_rows(
                        connection,
                        "SELECT * FROM memory_projection_scans WHERE scan_id=?",
                        (scan_id,),
                        "scan",
                    ):
                        summary["scans"] = int(summary["scans"]) + int(
                            connection.execute(
                                "DELETE FROM memory_projection_scans WHERE scan_id=?",
                                (scan_id,),
                            ).rowcount
                        )
                    batch_rows += seen_count
                    cursor_at = float(row["completed_at"])
                    cursor_id = scan_id
                    if time.monotonic() - call_started >= batch_budget_s:
                        break
                capacity = max(0, PRUNE_MAX_ROWS_PER_BATCH - batch_rows)
                outbox_before = int(summary["outbox_done"])
                if capacity:
                    outbox_sql = (
                        "job_id IN (SELECT job_id FROM memory_projection_outbox "
                        f"WHERE state='done' AND updated_at < ? AND ({outbox_scope}) "
                        "LIMIT ?)"
                    )
                    if self._archive_prune_rows(
                        connection,
                        f"SELECT * FROM memory_projection_outbox WHERE {outbox_sql}",
                        (cutoff, scope, capacity),
                        "outbox_done",
                    ):
                        summary["outbox_done"] = int(summary["outbox_done"]) + int(
                            connection.execute(
                                f"DELETE FROM memory_projection_outbox WHERE {outbox_sql}",
                                (cutoff, scope, capacity),
                            ).rowcount
                        )
                connection.commit()
                remaining_rows = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM memory_projection_scans "
                        f"WHERE status='complete' AND completed_at IS NOT NULL "
                        f"AND ({scan_scope}) AND scan_id != ? "
                        "AND (completed_at > ? OR (completed_at = ? AND scan_id > ?))",
                        (scope, keep_id, cursor_at, cursor_at, cursor_id),
                    ).fetchone()[0]
                )
                remaining_seen = (
                    int(
                        connection.execute(
                            "SELECT COUNT(*) FROM memory_projection_scan_seen "
                            "WHERE scan_id=?",
                            (partial_scan,),
                        ).fetchone()[0]
                    )
                    if partial_scan
                    else 0
                )
                remaining_outbox = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM memory_projection_outbox "
                        f"WHERE state='done' AND updated_at < ? AND ({outbox_scope})",
                        (cutoff, scope),
                    ).fetchone()[0]
                )
                remaining = remaining_rows + remaining_seen + remaining_outbox
                next_cursor = (
                    _encode_prune_cursor(cursor_at, cursor_id) if remaining else ""
                )
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO memory_projection_state (key, value, updated_at) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                    "updated_at=excluded.updated_at",
                    (cursor_key, next_cursor, now),
                )
                connection.commit()
                if remaining <= 0:
                    break
                deleted = batch_rows + int(summary["outbox_done"]) - outbox_before
                if deleted <= 0 or time.monotonic() - call_started >= batch_budget_s:
                    truncated = True
                    break
            if remaining > 0:
                truncated = True
        summary["truncated"] = truncated
        summary["remaining"] = remaining if truncated else 0
        summary["next_cursor"] = next_cursor
        vacuumed = any(
            int(summary[key]) > 0 for key in ("scans", "scan_seen", "outbox_done")
        )
        last_vacuum_raw = states.get(vacuum_key, "")
        last_vacuum: float | None = None
        if last_vacuum_raw:
            try:
                last_vacuum = float(last_vacuum_raw)
            except ValueError:
                last_vacuum = None
        if (
            vacuumed
            and not truncated
            and (last_vacuum is None or now - last_vacuum >= PRUNE_VACUUM_INTERVAL_S)
            and self.vacuum()
        ):
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO memory_projection_state (key, value, updated_at) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                    "updated_at=excluded.updated_at",
                    (vacuum_key, str(now), now),
                )
        return summary

    def vacuum(self) -> bool:
        """Reclaim free pages outside any transaction; safe under concurrent access.

        VACUUM cannot run inside a transaction and fails with "database is locked"
        when another connection holds a conflicting lock. This opens its own
        autocommit connection against the tenant-scoped database path and treats a
        transient lock as a skipped pass (the next prune retries). Never touches
        another tenant's database.
        """
        path = str(self.path)
        if not Path(path).is_file():
            return False
        connection: sqlite3.Connection | None = None
        try:
            connection = durable_connect(
                path,
                tenant_id=self.tenant_id,
                timeout=1.0,
                isolation_level=None,
                wal=False,
            )
            connection.execute("VACUUM")
            return True
        except sqlite3.Error as exc:
            logger.warning(
                json.dumps(
                    {
                        "msg": "memory_sync_vacuum_skipped",
                        "tenant_id": self.tenant_id,
                        "reason": str(exc),
                    }
                )
            )
            return False
        finally:
            if connection is not None:
                connection.close()

    def finalize_scan(
        self,
        scan_id: str,
        *,
        resolve: Sequence[tuple[str, str]] = (),
        upsert: Sequence[tuple[str, str, str, int]] = (),
        orphan_candidates: int = 0,
        isolated_orphans: int = 0,
        scope_id: str | None = None,
    ) -> None:
        now = float(self.now_fn())
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for layer, source_id in resolve:
                connection.execute(
                    "DELETE FROM memory_projection_orphans "
                    "WHERE scope_id=? AND layer=? AND source_id=?",
                    (resolved_scope, layer, source_id),
                )
            for layer, source_id, status, rounds in upsert:
                isolated_at = now if status == "isolated" else None
                connection.execute(
                    """
                    INSERT INTO memory_projection_orphans
                      (scope_id, layer, source_id, tenant_id, user_id, status, rounds,
                       first_scan_id, last_scan_id, first_missing_at, last_missing_at,
                       isolated_at, metadata)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                    ON CONFLICT(scope_id, layer, source_id) DO UPDATE SET
                      status=excluded.status,
                      rounds=excluded.rounds,
                      last_scan_id=excluded.last_scan_id,
                      last_missing_at=excluded.last_missing_at,
                      isolated_at=CASE WHEN excluded.isolated_at IS NOT NULL
                                       THEN excluded.isolated_at ELSE isolated_at END
                    """,
                    (
                        resolved_scope,
                        layer,
                        source_id,
                        self.tenant_id,
                        self.user_id,
                        status,
                        int(rounds),
                        scan_id,
                        scan_id,
                        now,
                        now,
                        isolated_at,
                    ),
                )
            connection.execute(
                "UPDATE memory_projection_scans SET status='complete', cursor='', "
                "orphan_candidates=?, isolated_orphans=?, completed_at=?, updated_at=? "
                "WHERE scan_id=? AND scope_id=?",
                (
                    int(orphan_candidates),
                    int(isolated_orphans),
                    now,
                    now,
                    scan_id,
                    resolved_scope,
                ),
            )
            connection.commit()

    def update_scan(
        self,
        scan_id: str,
        *,
        cursor: str | None = None,
        processed: int | None = None,
        pages: int | None = None,
        status: str | None = None,
        error: str | None = None,
        orphan_candidates: int | None = None,
        isolated_orphans: int | None = None,
    ) -> dict[str, Any] | None:
        now = float(self.now_fn())
        fields: list[str] = ["updated_at=?"]
        params: list[object] = [now]
        if cursor is not None:
            fields.append("cursor=?")
            params.append(cursor)
        if processed is not None:
            fields.append("processed=?")
            params.append(int(processed))
        if pages is not None:
            fields.append("pages=?")
            params.append(int(pages))
        if status is not None:
            fields.append("status=?")
            params.append(status)
            if status == "complete":
                fields.append("completed_at=?")
                params.append(now)
        if error is not None:
            fields.append("error=?")
            params.append(error)
        if orphan_candidates is not None:
            fields.append("orphan_candidates=?")
            params.append(int(orphan_candidates))
        if isolated_orphans is not None:
            fields.append("isolated_orphans=?")
            params.append(int(isolated_orphans))
        params.append(scan_id)
        params.append(self._scope_id())
        with self._connection() as connection:
            connection.execute(
                f"UPDATE memory_projection_scans SET {', '.join(fields)} "
                "WHERE scan_id=? AND scope_id=?",
                params,
            )
            row = connection.execute(
                "SELECT * FROM memory_projection_scans WHERE scan_id=? AND scope_id=?",
                (scan_id, self._scope_id()),
            ).fetchone()
        return _scan_dict(row) if row is not None else None

    def record_scan_seen(
        self,
        scan_id: str,
        layer: str,
        source_id: str,
        payload_digest: str = "",
    ) -> None:
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO memory_projection_scan_seen
                  (scan_id, layer, source_id, payload_digest, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scan_id, layer, source_id) DO UPDATE SET
                  payload_digest=excluded.payload_digest,
                  last_seen_at=excluded.last_seen_at
                """,
                (scan_id, layer, source_id, payload_digest, now, now),
            )

    def record_scan_seen_batch(
        self,
        scan_id: str,
        layer: str,
        records: Sequence[tuple[str, str]],
    ) -> int:
        if not records:
            return 0
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.executemany(
                """
                INSERT INTO memory_projection_scan_seen
                  (scan_id, layer, source_id, payload_digest, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scan_id, layer, source_id) DO UPDATE SET
                  payload_digest=excluded.payload_digest,
                  last_seen_at=excluded.last_seen_at
                """,
                [
                    (scan_id, layer, str(source_id), str(digest), now, now)
                    for source_id, digest in records
                ],
            )
        return len(records)

    def scan_seen(self, scan_id: str) -> set[tuple[str, str]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT layer, source_id FROM memory_projection_scan_seen WHERE scan_id=?",
                (scan_id,),
            ).fetchall()
        return {(str(row["layer"]), str(row["source_id"])) for row in rows}

    def get_orphan(
        self, layer: str, source_id: str, *, scope_id: str | None = None
    ) -> dict[str, Any] | None:
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memory_projection_orphans "
                "WHERE scope_id=? AND layer=? AND source_id=?",
                (resolved_scope, layer, source_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def upsert_orphan(
        self,
        layer: str,
        source_id: str,
        *,
        status: str,
        rounds: int,
        scan_id: str,
        scope_id: str | None = None,
    ) -> dict[str, Any]:
        now = float(self.now_fn())
        isolated_at = now if status == "isolated" else None
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO memory_projection_orphans
                  (scope_id, layer, source_id, tenant_id, user_id, status, rounds,
                   first_scan_id, last_scan_id, first_missing_at, last_missing_at,
                   isolated_at, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                ON CONFLICT(scope_id, layer, source_id) DO UPDATE SET
                  status=excluded.status,
                  rounds=excluded.rounds,
                  last_scan_id=excluded.last_scan_id,
                  last_missing_at=excluded.last_missing_at,
                  isolated_at=CASE WHEN excluded.isolated_at IS NOT NULL
                                   THEN excluded.isolated_at ELSE isolated_at END
                """,
                (
                    resolved_scope,
                    layer,
                    source_id,
                    self.tenant_id,
                    self.user_id,
                    status,
                    int(rounds),
                    scan_id,
                    scan_id,
                    now,
                    now,
                    isolated_at,
                ),
            )
            row = connection.execute(
                "SELECT * FROM memory_projection_orphans "
                "WHERE scope_id=? AND layer=? AND source_id=?",
                (resolved_scope, layer, source_id),
            ).fetchone()
        assert row is not None
        return dict(row)

    def resolve_orphan(
        self, layer: str, source_id: str, *, scope_id: str | None = None
    ) -> bool:
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM memory_projection_orphans "
                "WHERE scope_id=? AND layer=? AND source_id=?",
                (resolved_scope, layer, source_id),
            )
            return cursor.rowcount > 0

    def list_orphans(
        self,
        *,
        status: str = "",
        limit: int = 1000,
        scope_id: str | None = None,
    ) -> list[dict[str, Any]]:
        resolved_scope = self._scope_id() if scope_id is None else scope_id
        with self._connection() as connection:
            if status:
                rows = connection.execute(
                    "SELECT * FROM memory_projection_orphans "
                    "WHERE scope_id=? AND status=? "
                    "ORDER BY layer, source_id LIMIT ?",
                    (resolved_scope, status, int(limit)),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM memory_projection_orphans WHERE scope_id=? "
                    "ORDER BY layer, source_id LIMIT ?",
                    (resolved_scope, int(limit)),
                ).fetchall()
        return [dict(row) for row in rows]

    def get_state(self, key: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM memory_projection_state WHERE key=?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_state(self, key: str, value: str) -> None:
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO memory_projection_state (key, value, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (key, value, now),
            )

    def _scan_lease_row(
        self, connection: sqlite3.Connection, now: float
    ) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT value FROM memory_projection_state WHERE key=?",
            (SCAN_LEASE_KEY,),
        ).fetchone()
        if row is None:
            return None
        try:
            holder = json.loads(str(row["value"]))
        except (TypeError, ValueError):
            return None
        if not isinstance(holder, dict):
            return None
        if float(holder.get("until") or 0) <= now:
            return None
        return holder

    def scan_lease_holder(self) -> dict[str, Any] | None:
        now = float(self.now_fn())
        with self._connection() as connection:
            return self._scan_lease_row(connection, now)

    def acquire_scan_lease(
        self,
        owner: str,
        scan_id: str = "",
        *,
        lease_s: float = SCAN_LEASE_SECONDS,
    ) -> bool:
        if not owner:
            return False
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            holder = self._scan_lease_row(connection, now)
            if holder is not None and str(holder.get("owner") or "") != owner:
                connection.commit()
                return False
            same = holder is not None and str(holder.get("owner") or "") == owner
            payload = {
                "owner": owner,
                "scan_id": scan_id
                or (str(holder.get("scan_id") or "") if same and holder else ""),
                "acquired_at": float(holder.get("acquired_at") or now)
                if same and holder
                else now,
                "until": now + float(lease_s),
            }
            connection.execute(
                "INSERT INTO memory_projection_state (key, value, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (SCAN_LEASE_KEY, json.dumps(payload, separators=(",", ":")), now),
            )
            connection.commit()
            return True

    def renew_scan_lease(
        self,
        owner: str,
        scan_id: str = "",
        *,
        lease_s: float = SCAN_LEASE_SECONDS,
    ) -> bool:
        if not owner:
            return False
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            holder = self._scan_lease_row(connection, now)
            if holder is None or str(holder.get("owner") or "") != owner:
                connection.commit()
                return False
            payload = {
                "owner": owner,
                "scan_id": scan_id or str(holder.get("scan_id") or ""),
                "acquired_at": float(holder.get("acquired_at") or now),
                "until": now + float(lease_s),
            }
            connection.execute(
                "UPDATE memory_projection_state SET value=?, updated_at=? WHERE key=?",
                (json.dumps(payload, separators=(",", ":")), now, SCAN_LEASE_KEY),
            )
            connection.commit()
            return True

    def release_scan_lease(self, owner: str) -> bool:
        if not owner:
            return False
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            holder = self._scan_lease_row(connection, now)
            if holder is None or str(holder.get("owner") or "") != owner:
                connection.commit()
                return False
            connection.execute(
                "DELETE FROM memory_projection_state WHERE key=?",
                (SCAN_LEASE_KEY,),
            )
            connection.commit()
            return True


def _scan_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw_layers = str(data.get("layers") or "hot,cold")
    data["layers"] = tuple(
        item.strip() for item in raw_layers.split(",") if item.strip()
    )
    return data


def _queue_stats(
    connection: sqlite3.Connection, now: float, scope_filter: Any = None
) -> dict[str, Any]:
    scope_sql = ""
    scope_params: list[Any] = []
    if scope_filter is not None:
        from agent_gateway.core.scope import legacy_unscoped_visible

        if not legacy_unscoped_visible():
            scopes = list(scope_filter.readable_scope_ids)
            marks = ",".join("?" for _ in scopes)
            scope_sql = f"scope_id IN ({marks})"
            scope_params = [*scopes]
    where = f" WHERE {scope_sql}" if scope_sql else ""
    rows = connection.execute(
        "SELECT state, COUNT(*) AS count FROM memory_projection_outbox"
        f"{where} GROUP BY state",
        scope_params,
    ).fetchall()
    counts = {str(row["state"]): int(row["count"]) for row in rows}
    pending = counts.get("pending", 0)
    leased = counts.get("leased", 0)
    quarantined = counts.get("quarantined", 0)
    done = counts.get("done", 0)
    remaining = pending + leased
    oldest_where = f"WHERE {scope_sql} AND " if scope_sql else "WHERE "
    oldest_row = connection.execute(
        "SELECT MIN(created_at) FROM memory_projection_outbox "
        f"{oldest_where}state IN ('pending','leased')",
        scope_params,
    ).fetchone()
    oldest = float(oldest_row[0]) if oldest_row and oldest_row[0] is not None else None
    oldest_age = max(0.0, now - oldest) if oldest is not None else 0.0
    total = sum(counts.values())
    return {
        "pending": pending,
        "leased": leased,
        "quarantined": quarantined,
        "quarantine_count": quarantined,
        "done": done,
        "total": total,
        "remaining": remaining,
        "queue_depth": remaining,
        "oldest_age_s": round(oldest_age, 3),
        "oldest_task_age_s": round(oldest_age, 3),
    }


def readonly_connection(path: str) -> sqlite3.Connection | None:
    target = Path(path)
    if not is_enterprise_sqlite(target) and not target.is_file():
        return None
    connection = open_readonly_store(target)
    connection.row_factory = sqlite3.Row
    return cast("sqlite3.Connection", connection)


def readonly_queue_stats(
    path: str, *, now: float | None = None, scope_filter: Any = None
) -> dict[str, Any]:
    connection = readonly_connection(path)
    if connection is None:
        return _queue_stats_empty()
    try:
        from agent_gateway.core.scope import current_scope_filter

        selected = scope_filter or current_scope_filter()
        return _queue_stats(
            connection,
            now if now is not None else time.time(),
            selected,
        )
    finally:
        connection.close()


def _queue_stats_empty() -> dict[str, Any]:
    return {
        "pending": 0,
        "leased": 0,
        "quarantined": 0,
        "quarantine_count": 0,
        "done": 0,
        "total": 0,
        "remaining": 0,
        "queue_depth": 0,
        "oldest_age_s": 0.0,
        "oldest_task_age_s": 0.0,
    }


def tenant_scope_for_id(tenant_id: str | None) -> TenantContext:
    """Resolve only declared tenants; never invent a root from the tenant id."""
    local = TenantContext.default_local()
    requested = str(tenant_id or "").strip()
    if not requested or requested == local.tenant_id:
        return local
    env_tenant = (os.environ.get("GATEWAY_TENANT_ID") or "").strip()
    env_root = (os.environ.get("GATEWAY_TENANT_ROOT") or "").strip()
    if requested == env_tenant and env_root:
        user_id = (os.environ.get("GATEWAY_USER_ID") or requested).strip()
        return TenantContext(requested, user_id, env_root)
    from agent_gateway.core.tenant import TenantError

    raise TenantError(f"unknown tenant: {requested}")
