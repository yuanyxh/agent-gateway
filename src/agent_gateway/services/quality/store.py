"""SQLite-backed cache and event statistics for quality scoring."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar, cast

from agent_gateway.core.db import _tenant_id
from agent_gateway.services.storage.enterprise_sqlite import (
    open_store as durable_connect,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.services.quality.types import status_of as status_of

logger = setup_logging("quality", json_format=True)

_T = TypeVar("_T")

MAX_EVENT_ROWS = 100000
PRUNE_EVERY_WRITES = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_cache (
    cache_key TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    result_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quality_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    trace_id TEXT,
    profile TEXT,
    engine TEXT,
    status TEXT,
    ok INTEGER,
    degraded INTEGER,
    score REAL,
    dimensions_json TEXT,
    signals_json TEXT,
    error_code TEXT,
    chars INTEGER,
    truncated INTEGER,
    cached INTEGER,
    elapsed_ms INTEGER,
    tenant_id TEXT,
    user_id TEXT,
    scope_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_quality_events_created
    ON quality_events(created_at);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class QualityStore:
    def __init__(self, db_path: str, context: Any = None):
        self.db_path = db_path
        self.context = context
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._writes = 0
        self.last_error: str | None = None

    def _connect(self) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        path = Path(self.db_path)
        conn: sqlite3.Connection | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = durable_connect(
                str(path), tenant_id=_tenant_id(), check_same_thread=False, timeout=1.0
            )
            conn.executescript(_SCHEMA)
            event_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(quality_events)").fetchall()
            }
            for column in ("tenant_id", "user_id", "scope_id"):
                if column not in event_columns:
                    conn.execute(f"ALTER TABLE quality_events ADD COLUMN {column} TEXT")
            conn.execute("PRAGMA user_version=1")
            conn.commit()
            self._conn = conn
            return cast("sqlite3.Connection", conn)
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            message = str(exc).lower()
            corrupt_markers = (
                "malformed",
                "not a database",
                "file is encrypted",
                "database disk image is malformed",
            )
            if any(marker in message for marker in corrupt_markers):
                self._move_corrupt(path)
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.QUALITY_WARNING,
                        "component": "store",
                        "operation": "open",
                        "error": str(exc),
                    }
                )
            )
            self.last_error = str(exc)
        except OSError as exc:
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.QUALITY_WARNING,
                        "component": "store",
                        "operation": "open",
                        "error": str(exc),
                    }
                )
            )
            self.last_error = str(exc)
        return None

    def _move_corrupt(self, path: Path) -> None:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{path}{suffix}")
            try:
                if target.exists():
                    os.replace(
                        target,
                        target.with_name(f"{target.name}.corrupt-{stamp}"),
                    )
            except OSError:
                pass

    def _execute(self, fn: Callable[[sqlite3.Connection], _T]) -> _T | None:
        with self._lock:
            try:
                conn = self._connect()
                if conn is None:
                    return None
                result = fn(conn)
                self.last_error = None
                return result
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                logger.warning(
                    json.dumps(
                        {
                            "msg": Event.QUALITY_WARNING,
                            "component": "store",
                            "operation": "operation",
                            "error": str(exc),
                        }
                    )
                )
                self.last_error = str(exc)
                return None

    def healthy(self) -> bool:
        def op(conn: sqlite3.Connection) -> bool:
            return conn.execute("SELECT 1").fetchone() is not None

        return bool(self._execute(op))

    def cache_get(self, key: str) -> dict[str, object] | None:
        now = _now_iso()

        def op(conn: sqlite3.Connection) -> dict[str, object] | None:
            row = conn.execute(
                "SELECT result_json, expires_at FROM quality_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            if str(row[1]) <= now:
                conn.execute("DELETE FROM quality_cache WHERE cache_key = ?", (key,))
                conn.commit()
                return None
            loaded = json.loads(row[0])
            return loaded if isinstance(loaded, dict) else None

        return self._execute(op)

    def cache_put(
        self,
        key: str,
        result: dict[str, Any],
        *,
        ttl_days: int = 30,
        max_entries: int = 20000,
    ) -> None:
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(days=ttl_days)).isoformat()

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO quality_cache"
                " (cache_key, created_at, expires_at, result_json)"
                " VALUES (?, ?, ?, ?)",
                (
                    key,
                    now.isoformat(),
                    expires,
                    json.dumps(result, ensure_ascii=False),
                ),
            )
            count = conn.execute("SELECT COUNT(*) FROM quality_cache").fetchone()[0]
            if count > max_entries:
                drop = max(1, max_entries // 10)
                conn.execute(
                    "DELETE FROM quality_cache WHERE cache_key IN ("
                    "SELECT cache_key FROM quality_cache"
                    " ORDER BY created_at ASC LIMIT ?)",
                    (drop,),
                )
            conn.commit()

        self._execute(op)

    def record_event(
        self, result: dict[str, Any], *, profile: str = "", retention_days: int = 30
    ) -> None:
        from agent_gateway.core.scope import current_scope_ref
        from agent_gateway.core.tenant import current_tenant_context

        ctx = current_tenant_context()
        scope_ref = current_scope_ref()
        tenant_id = (
            str(ctx.tenant_id)
            if ctx is not None
            else (str(scope_ref.tenant_id) if scope_ref is not None else "")
        )
        scope_id = str(scope_ref.scope_id) if scope_ref is not None else ""
        user_id = (
            str(scope_ref.user_id)
            if scope_ref is not None and scope_ref.user_id
            else (str(ctx.user_id) if ctx is not None else "")
        )

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO quality_events"
                " (created_at, trace_id, profile, engine, status, ok, degraded,"
                " score, dimensions_json, signals_json, error_code, chars,"
                " truncated, cached, elapsed_ms, tenant_id, user_id, scope_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _now_iso(),
                    str(result.get("trace_id", "")),
                    profile,
                    str(result.get("engine", "")),
                    status_of(result),
                    1 if result.get("ok") else 0,
                    1 if result.get("degraded") else 0,
                    result.get("score"),
                    json.dumps(result.get("dimensions") or [], ensure_ascii=False),
                    json.dumps(result.get("signals") or [], ensure_ascii=False),
                    str(result.get("error_code", "") or ""),
                    int(result.get("chars", 0) or 0),
                    1 if result.get("truncated") else 0,
                    1 if result.get("cached") else 0,
                    int(result.get("elapsed_ms", 0) or 0),
                    tenant_id,
                    user_id,
                    scope_id,
                ),
            )
            conn.commit()

        self._execute(op)
        self._writes += 1
        if self._writes % PRUNE_EVERY_WRITES == 0:
            self.prune(retention_days=retention_days)

    def prune(self, *, retention_days: int = 30) -> dict[str, int]:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=retention_days)
        ).isoformat()
        now = _now_iso()

        def _archive(
            conn: sqlite3.Connection, cur: sqlite3.Cursor, reason: str
        ) -> bool:
            from agent_gateway.core import config as core_config
            from agent_gateway.core.tenant import (
                TenantContext,
                current_tenant_context,
            )
            from agent_gateway.services.archive.retention import (
                ArchiveManager,
                ArchiveSpec,
            )

            bound = self.context or current_tenant_context()
            db_parent = Path(self.db_path).resolve().parent
            if bound is not None and Path(bound.root).resolve() == db_parent:
                ctx = bound
            elif db_parent == Path(TenantContext.default_local().root).resolve():
                ctx = TenantContext.default_local()
            else:
                logger.warning("quality archive skipped: context not bound to db path")
                return False
            if not core_config.archive_enabled(ctx):
                return True
            columns = [d[0] for d in (cur.description or ())]
            rows = [dict(zip(columns, row)) for row in cur.fetchall()]
            if not rows:
                return True
            result = ArchiveManager(ctx).archive_batch(
                ArchiveSpec(
                    name="quality_events",
                    kind="rows",
                    source="quality.db",
                    scope_id=reason,
                ),
                rows,
                meta={"reason": reason},
            )
            return not result.get("error")

        def op(conn: sqlite3.Connection) -> dict[str, int]:
            cache_deleted = conn.execute(
                "DELETE FROM quality_cache WHERE expires_at <= ?", (now,)
            ).rowcount
            expired = conn.execute(
                "SELECT * FROM quality_events WHERE created_at < ?", (cutoff,)
            )
            events_deleted = 0
            if _archive(conn, expired, "expired"):
                events_deleted = conn.execute(
                    "DELETE FROM quality_events WHERE created_at < ?", (cutoff,)
                ).rowcount
            total = conn.execute("SELECT COUNT(*) FROM quality_events").fetchone()[0]
            if total > MAX_EVENT_ROWS:
                excess = total - MAX_EVENT_ROWS
                oldest = conn.execute(
                    "SELECT * FROM quality_events ORDER BY id ASC LIMIT ?", (excess,)
                )
                if _archive(conn, oldest, "overflow"):
                    cur = conn.execute(
                        "DELETE FROM quality_events WHERE id IN ("
                        "SELECT id FROM quality_events ORDER BY id ASC LIMIT ?)",
                        (excess,),
                    )
                    events_deleted += cur.rowcount
            conn.commit()
            return {
                "cache_deleted": cache_deleted or 0,
                "events_deleted": events_deleted or 0,
            }

        return self._execute(op) or {"cache_deleted": 0, "events_deleted": 0}

    def stats(self, *, days: int = 7, scope_filter: Any = None) -> dict[str, Any]:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=max(1, min(90, days)))
        ).isoformat()
        scope_sql = ""
        scope_params: list[Any] = []
        if scope_filter is not None:
            allowed = list(scope_filter.readable_scope_ids)
            if not allowed:
                scope_sql = " AND 1=0"
            else:
                marks = ",".join("?" for _ in allowed)
                from agent_gateway.core.scope import current_scope_ref
                from agent_gateway.core.tenant import current_tenant_context

                ctx = current_tenant_context()
                scope_ref = current_scope_ref()
                user_id = (
                    str(scope_ref.user_id)
                    if scope_ref is not None and scope_ref.user_id
                    else (str(ctx.user_id) if ctx is not None else "")
                )
                scope_sql = (
                    f" AND tenant_id=? AND (scope_id IN ({marks}) "
                    "OR (COALESCE(scope_id, '') = '' AND user_id=?))"
                )
                scope_params = [
                    str(getattr(ctx, "tenant_id", "") or scope_filter.tenant_id),
                    *allowed,
                    user_id,
                ]

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            rows = conn.execute(
                "SELECT profile, status, ok, degraded, score, dimensions_json,"
                " error_code, elapsed_ms, cached FROM quality_events"
                f" WHERE created_at >= ?{scope_sql}",
                (cutoff, *scope_params),
            ).fetchall()
            total = len(rows)
            ok_count = sum(1 for r in rows if r[2])
            failed = total - ok_count
            cached = sum(1 for r in rows if r[8])
            degraded = sum(1 for r in rows if r[3])
            scores = [float(r[4]) for r in rows if r[4] is not None]
            latencies = sorted(int(r[7] or 0) for r in rows)
            buckets = {
                "0-19": 0,
                "20-39": 0,
                "40-59": 0,
                "60-79": 0,
                "80-100": 0,
            }
            for score in scores:
                if score < 20:
                    buckets["0-19"] += 1
                elif score < 40:
                    buckets["20-39"] += 1
                elif score < 60:
                    buckets["40-59"] += 1
                elif score < 80:
                    buckets["60-79"] += 1
                else:
                    buckets["80-100"] += 1
            errors: dict[str, int] = {}
            profiles: dict[str, int] = {}
            dim_values: dict[str, list[float]] = {}
            for row in rows:
                profile = row[0]
                dims_json = row[5]
                error_code = row[6]
                if error_code:
                    errors[error_code] = errors.get(error_code, 0) + 1
                profiles[profile] = profiles.get(profile, 0) + 1
                try:
                    dims = json.loads(dims_json or "[]")
                except (TypeError, ValueError):
                    dims = []
                for item in dims if isinstance(dims, list) else []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name", ""))
                    value = item.get("score")
                    if name and isinstance(value, (int, float)):
                        dim_values.setdefault(name, []).append(float(value))
            return {
                "days": days,
                "total": total,
                "ok": ok_count,
                "failed": failed,
                "cached": cached,
                "degraded": degraded,
                "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
                "score_buckets": buckets,
                "latency_ms": {
                    "p50": _percentile(latencies, 0.50),
                    "p95": _percentile(latencies, 0.95),
                },
                "error_codes": errors,
                "by_profile": profiles,
                "dimensions": {
                    name: {
                        "avg": round(sum(values) / len(values), 1),
                        "count": len(values),
                    }
                    for name, values in dim_values.items()
                },
            }

        return self._execute(op) or {
            "days": days,
            "total": 0,
            "ok": 0,
            "failed": 0,
            "cached": 0,
            "degraded": 0,
            "avg_score": None,
            "score_buckets": {},
            "latency_ms": {"p50": None, "p95": None},
            "error_codes": {},
            "by_profile": {},
            "dimensions": {},
        }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    index = min(len(values) - 1, max(0, int(round((len(values) - 1) * pct))))
    return values[index]
