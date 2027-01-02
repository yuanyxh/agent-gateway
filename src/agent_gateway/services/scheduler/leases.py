"""Tenant-scoped scheduler leases and job state in scheduler_state.sqlite."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_gateway.core import storage
from agent_gateway.services.storage.enterprise_sqlite import (
    store_connection as durable_connection,
)
from agent_gateway.core.tenant import TenantContext, current_tenant_context

DEFAULT_TTL_SECONDS = 60.0
HEARTBEAT_SECONDS = 15.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduler_leases (
  job_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  owner TEXT NOT NULL DEFAULT '',
  lease_until REAL,
  heartbeat_at REAL,
  status TEXT NOT NULL DEFAULT 'idle',
  next_run_at REAL,
  last_run_at REAL,
  last_error TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  result TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scheduler_leases_until
  ON scheduler_leases(lease_until, status);

CREATE TABLE IF NOT EXISTS scheduler_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at REAL NOT NULL
);
"""


class LeaseStore:
    """Atomic lease acquisition and job state for a single tenant."""

    def __init__(
        self,
        context: TenantContext | None = None,
        path: str | None = None,
        *,
        now_fn: Callable[[], float] = time.time,
        ttl_s: float = DEFAULT_TTL_SECONDS,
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
            else Path(self.context.path(storage.SCHEDULER_STATE_DB))
        )
        self.tenant_id = self.context.tenant_id
        self.user_id = self.context.user_id
        self.now_fn = now_fn
        self.ttl_s = float(ttl_s)
        self.trash_root = trash_root

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with durable_connection(
            str(self.path),
            tenant_id=self.tenant_id,
            schema=SCHEMA,
            trash_root=self.trash_root,
        ) as connection:
            connection.row_factory = sqlite3.Row
            yield connection

    def acquire(self, job_id: str, owner: str, *, ttl_s: float | None = None) -> bool:
        job = str(job_id or "").strip()
        if not job or not owner:
            raise ValueError("job_id and owner are required")
        now = float(self.now_fn())
        ttl = float(self.ttl_s if ttl_s is None else ttl_s)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM scheduler_leases WHERE job_id=?", (job,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO scheduler_leases
                      (job_id, tenant_id, user_id, owner, lease_until, heartbeat_at,
                       status, attempts, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'running', 1, ?, ?)
                    """,
                    (
                        job,
                        self.tenant_id,
                        self.user_id,
                        owner,
                        now + ttl,
                        now,
                        now,
                        now,
                    ),
                )
                connection.commit()
                return True
            lease_until = row["lease_until"]
            active = lease_until is not None and float(lease_until) > now
            if active:
                connection.commit()
                return False
            attempts = int(row["attempts"] or 0) + 1
            connection.execute(
                """
                UPDATE scheduler_leases
                SET owner=?, lease_until=?, heartbeat_at=?, status='running',
                    attempts=?, updated_at=?
                WHERE job_id=?
                """,
                (owner, now + ttl, now, attempts, now, job),
            )
            connection.commit()
        return True

    def renew(self, job_id: str, owner: str, *, ttl_s: float | None = None) -> bool:
        now = float(self.now_fn())
        ttl = float(self.ttl_s if ttl_s is None else ttl_s)
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE scheduler_leases
                SET lease_until=?, heartbeat_at=?, updated_at=?
                WHERE job_id=? AND owner=? AND lease_until > ?
                """,
                (now + ttl, now, now, str(job_id), str(owner), now),
            )
            return cursor.rowcount > 0

    def release(self, job_id: str, owner: str) -> bool:
        now = float(self.now_fn())
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE scheduler_leases
                SET owner='', lease_until=NULL, heartbeat_at=NULL,
                    status=CASE WHEN status='running' THEN 'idle' ELSE status END,
                    updated_at=?
                WHERE job_id=? AND owner=?
                """,
                (now, str(job_id), str(owner)),
            )
            return cursor.rowcount > 0

    def record_run(
        self,
        job_id: str,
        status: str,
        *,
        owner: str = "",
        error: str = "",
        next_run_at: float | None = None,
        result: str = "{}",
    ) -> dict[str, Any] | None:
        now = float(self.now_fn())
        job = str(job_id or "").strip()
        if not job:
            raise ValueError("job_id is required")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT job_id FROM scheduler_leases WHERE job_id=?", (job,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO scheduler_leases
                      (job_id, tenant_id, user_id, owner, status, next_run_at,
                       last_run_at, last_error, result, created_at, updated_at)
                    VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job,
                        self.tenant_id,
                        self.user_id,
                        status,
                        next_run_at,
                        now,
                        str(error or "")[:2000],
                        result,
                        now,
                        now,
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE scheduler_leases
                    SET status=?, owner=CASE WHEN ?!='' THEN ? ELSE owner END,
                        lease_until=CASE WHEN ?!='' THEN NULL ELSE lease_until END,
                        next_run_at=?, last_run_at=?, last_error=?, result=?,
                        updated_at=?
                    WHERE job_id=?
                    """,
                    (
                        status,
                        owner,
                        owner,
                        owner,
                        next_run_at,
                        now,
                        str(error or "")[:2000],
                        result,
                        now,
                        job,
                    ),
                )
            updated = connection.execute(
                "SELECT * FROM scheduler_leases WHERE job_id=?", (job,)
            ).fetchone()
            connection.commit()
        return dict(updated) if updated is not None else None

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_leases WHERE job_id=?", (str(job_id),)
            ).fetchone()
        return dict(row) if row is not None else None

    def list_jobs(self, limit: int = 1000) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM scheduler_leases ORDER BY job_id LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_state(self, key: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM scheduler_state WHERE key=?", (str(key),)
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_state(self, key: str, value: str) -> None:
        now = float(self.now_fn())
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO scheduler_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (str(key), str(value), now),
            )
