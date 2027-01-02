"""Usage/tool-output/gateway-log database initialization and logging."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_gateway.core import trace_context
from agent_gateway.services.storage.enterprise_sqlite import (
    is_enterprise_sqlite,
    open_store as durable_connect,
    store_connection as dbconn,
)
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.proxy.usage_constants import (
    ACTUAL_USER_INPUT_MAX_CHARS,
    ACTUAL_USER_INPUT_STOP_REASON,
    API_USAGE_RETENTION_DAYS,
    db_dir,
    db_path,
    GATEWAY_LOG_RETENTION_DAYS,
    GATEWAY_LOG_SIZE_THRESHOLD,
    INPUT_PREVIEW_MAX_CHARS,
    PREVIEW_TRUNCATION_ELLIPSIS,
    logger,
    tool_output_db_path,
    TOOL_OUTPUT_RETENTION_DAYS,
)


def _archive_before_delete(
    spec_name: str,
    conn: Any,
    table: str,
    cutoff: str,
    context: TenantContext | None,
    *,
    time_column: str = "timestamp",
) -> bool:
    from agent_gateway.core import config as core_config
    from agent_gateway.services.archive.retention import ArchiveManager, ArchiveSpec

    ctx = context if context is not None else TenantContext.default_local()
    if not core_config.archive_enabled(ctx):
        return True
    try:
        result = ArchiveManager(ctx).archive_table_cutoff(
            ArchiveSpec(name=spec_name, kind="rows", source=table),
            conn,
            table,
            cutoff,
            time_column=time_column,
        )
        if result.get("error"):
            return False
        remaining = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {time_column} < ?", (cutoff,)
        ).fetchone()[0]
        return int(remaining) == 0
    except Exception as exc:  # noqa: BLE001 - never delete without a verified archive
        logger.warning(
            json.dumps(
                {"msg": "archive_cleanup_failed", "table": table, "error": str(exc)}
            )
        )
        return False


def _tenant_id(context: TenantContext | None = None) -> str:
    bound = context or current_tenant_context()
    return str(bound.tenant_id if bound is not None else "local")


_ready_lock = threading.Lock()
_ready: set[tuple[str, str]] = set()


def ensure_usage_db(context: TenantContext | None = None) -> None:
    """Initialize one tenant's usage databases once per process."""
    ctx = context if context is not None else TenantContext.default_local()
    key = (ctx.tenant_id, ctx.root)
    with _ready_lock:
        if key in _ready:
            return
        init_db(ctx)
        init_tool_output_db(ctx)
        _ready.add(key)


def init_db(context: TenantContext | None = None) -> None:
    ctx = context if context is not None else TenantContext.default_local()
    os.makedirs(db_dir(ctx), exist_ok=True)
    conn = durable_connect(db_path(ctx), tenant_id=ctx.tenant_id)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS api_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            request_type TEXT,
            context_summary TEXT,
            input_preview TEXT,
            input_message_count INTEGER,
            has_tool_result INTEGER DEFAULT 0,
            output_preview TEXT,
            output_type TEXT,
            stop_reason TEXT,
            response_valid INTEGER DEFAULT 1,
            model TEXT,
            requested_model TEXT,
            upstream_model TEXT,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            latency_ms INTEGER DEFAULT 0,
            api_format TEXT,
            request_level TEXT DEFAULT 'core',
            tool_name TEXT,
            tool_names TEXT,
            parent_id INTEGER,
            actual_user_input TEXT,
            error_message TEXT,
            route_tier TEXT,
            route_reason TEXT,
            trace_id TEXT,
            tenant_id TEXT,
            user_id TEXT,
            scope_id TEXT,
            agent_id TEXT,
            session_key TEXT
        );
        CREATE TABLE IF NOT EXISTS usage_field_cache (
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            input_path TEXT,
            output_path TEXT,
            cache_read_path TEXT,
            cache_write_path TEXT,
            updated_at TEXT,
            PRIMARY KEY (provider, model)
        );
        -- Gateway-layer log: records non-2xx responses and oversized requests (written by middleware).
        -- Distinguished from api_usage: api_usage records token usage of successful requests;
        -- gateway_log records rejected/failed/warning requests, resolving the troubleshooting
        -- blind spot where an aiohttp-layer 413 over-limit etc. prevents the handler from running,
        -- leaving no record at all.
        CREATE TABLE IF NOT EXISTS gateway_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            method TEXT,
            path TEXT,
            content_length INTEGER,
            status_code INTEGER,
            error_type TEXT,
            error_message TEXT,
            upstream TEXT,
            latency_ms INTEGER,
            trace_id TEXT,
            tenant_id TEXT,
            user_id TEXT,
            scope_id TEXT,
            agent_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_gateway_log_timestamp ON gateway_log(timestamp);
        CREATE INDEX IF NOT EXISTS idx_api_usage_timestamp ON api_usage(timestamp);
        CREATE INDEX IF NOT EXISTS idx_api_usage_level ON api_usage(request_level);
    """)

    # Migration: drop the retired routing-profile table from older databases.
    conn.execute("DROP TABLE IF EXISTS router_profile")
    conn.commit()

    # Migration: add new columns to old tables (if absent)
    cursor = conn.execute("PRAGMA table_info(api_usage)")
    columns = [row[1] for row in cursor.fetchall()]
    if "request_level" not in columns:
        conn.execute(
            "ALTER TABLE api_usage ADD COLUMN request_level TEXT DEFAULT 'core'"
        )
        conn.execute("ALTER TABLE api_usage ADD COLUMN tool_name TEXT")
        conn.execute("ALTER TABLE api_usage ADD COLUMN parent_id INTEGER")
        conn.execute("ALTER TABLE api_usage ADD COLUMN actual_user_input TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_usage_level ON api_usage(request_level)"
        )
        # Backfill request_level from stop_reason
        conn.execute(
            "UPDATE api_usage SET request_level = 'process' WHERE stop_reason = 'tool_use'"
        )
        conn.commit()
    if "error_message" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN error_message TEXT")
        conn.commit()
    # Full tool list per response (JSON array). tool_name keeps the first name for
    # compatibility; aggregate stats must use this column or they undercount parallel calls.
    if "tool_names" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN tool_names TEXT")
        conn.commit()

    # Migration: tiered-routing diagnostic columns (route_tier tier / route_reason decision
    # reason). It is the only means to troubleshoot "why did this turn take this model" —
    # the routing decision logs roll off in token_proxy.log, and these columns are the
    # traceable history.
    if "route_tier" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN route_tier TEXT")
        conn.execute("ALTER TABLE api_usage ADD COLUMN route_reason TEXT")
        conn.commit()
    if "requested_model" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN requested_model TEXT")
        conn.commit()
    # Migration: routing decision detail column. When a downgrade is blocked, record the
    # outside tool list; when upgrading, record the triggering signal name. The routing logs
    # roll off in token_proxy.log, and the detail column is the only persistent means to
    # troubleshoot "why was it not downgraded" — without it, the 3 hold_not_readonly return
    # points cannot be distinguished from the data side.
    if "route_detail" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN route_detail TEXT")
        conn.commit()
    if "upstream_model" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN upstream_model TEXT")
        conn.commit()
    # Backfill actual upstream model for old rows: alias_match stores it in route_detail
    # (`... upstream=<model>`), otherwise the recorded response model is the best key.
    conn.execute(
        "UPDATE api_usage SET upstream_model = ("
        " CASE"
        "   WHEN instr(COALESCE(route_detail, ''), 'upstream=') > 0 AND"
        "        substr(COALESCE(route_detail, ''),"
        "               instr(route_detail, 'upstream=') + 9) != ''"
        "   THEN CASE"
        "          WHEN instr(substr(route_detail, instr(route_detail, 'upstream=') + 9), ' ') > 0"
        "          THEN substr(substr(route_detail, instr(route_detail, 'upstream=') + 9), 1,"
        "                      instr(substr(route_detail, instr(route_detail, 'upstream=') + 9), ' ') - 1)"
        "          ELSE substr(route_detail, instr(route_detail, 'upstream=') + 9)"
        "        END"
        "   ELSE model"
        " END)"
        " WHERE upstream_model IS NULL OR upstream_model = ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_api_usage_upstream ON api_usage(upstream_model, timestamp)"
    )
    conn.commit()
    # Request id shared by the proxy log, api_usage and the response header.
    if "trace_id" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN trace_id TEXT")
        conn.commit()
    for tenant_column in ("tenant_id", "user_id"):
        if tenant_column not in columns:
            conn.execute(f"ALTER TABLE api_usage ADD COLUMN {tenant_column} TEXT")
            conn.commit()
    conn.execute(
        "UPDATE api_usage SET tenant_id = ? WHERE COALESCE(tenant_id, '') = ''",
        (ctx.tenant_id,),
    )
    conn.commit()
    for scope_column in ("scope_id", "agent_id"):
        if scope_column not in columns:
            conn.execute(f"ALTER TABLE api_usage ADD COLUMN {scope_column} TEXT")
            conn.commit()
    if "session_key" not in columns:
        conn.execute("ALTER TABLE api_usage ADD COLUMN session_key TEXT")
        conn.commit()

    gateway_columns = [
        row[1] for row in conn.execute("PRAGMA table_info(gateway_log)").fetchall()
    ]
    if "upstream" not in gateway_columns:
        conn.execute("ALTER TABLE gateway_log ADD COLUMN upstream TEXT")
        conn.commit()
    if "trace_id" not in gateway_columns:
        conn.execute("ALTER TABLE gateway_log ADD COLUMN trace_id TEXT")
        conn.commit()
    for tenant_column in ("tenant_id", "user_id"):
        if tenant_column not in gateway_columns:
            conn.execute(f"ALTER TABLE gateway_log ADD COLUMN {tenant_column} TEXT")
            conn.commit()
    for scope_column in ("scope_id", "agent_id"):
        if scope_column not in gateway_columns:
            conn.execute(f"ALTER TABLE gateway_log ADD COLUMN {scope_column} TEXT")
            conn.commit()

    # Migration: remove three deprecated fields (session_id/project_path/estimated_cost_usd)
    # First DROP the indexes referencing the columns, then DROP COLUMN (SQLite constraint)
    if "session_id" in columns:
        conn.execute("DROP INDEX IF EXISTS idx_api_usage_session")
        conn.execute("ALTER TABLE api_usage DROP COLUMN session_id")
    if "project_path" in columns:
        conn.execute("DROP INDEX IF EXISTS idx_api_usage_project")
        conn.execute("ALTER TABLE api_usage DROP COLUMN project_path")
    if "estimated_cost_usd" in columns:
        conn.execute("ALTER TABLE api_usage DROP COLUMN estimated_cost_usd")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_api_usage_session ON api_usage(session_key)"
    )
    conn.commit()

    # Fix history: a first-day interruption (stop_reason empty string '') was backfilled to
    # core by default; correct it to process. The current write logic maps empty stop_reason
    # to process, so new data will not produce this combination; idempotent and harmless.
    conn.execute(
        "UPDATE api_usage SET request_level = 'process' "
        "WHERE request_level = 'core' AND (stop_reason IS NULL OR stop_reason = '')"
    )
    conn.commit()

    # Three-month auto-cleanup: cutoff uses the same ISO format as timestamp, avoiding the
    # datetime('now') space format missing deletions on the boundary day
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=API_USAGE_RETENTION_DAYS)
    ).isoformat()
    if _archive_before_delete("api_usage", conn, "api_usage", cutoff, context):
        conn.execute("DELETE FROM api_usage WHERE timestamp < ?", (cutoff,))
        conn.commit()
    conn.close()


def _api_usage_columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(api_usage)")}


def cleanup_api_usage_history(
    context: TenantContext | None = None,
    *,
    dry_run: bool = False,
    vacuum: bool = True,
) -> dict[str, Any]:
    """Idempotently apply current preview limits to historical usage rows.

    Unlike ``init_db`` (which only drops rows past the 90-day retention window),
    this maintenance entry enforces the current column rules on existing rows:
    ``input_preview`` <= 1000 chars (ellipsis on truncation), ``actual_user_input``
    <= 2000 chars and non-empty only for ``stop_reason='end_turn'``. After the
    update it VACUUMs the tenant database on a separate autocommit connection
    (outside the transaction; a transient lock is reported, never raised).
    """
    ctx = context if context is not None else TenantContext.default_local()
    path = db_path(ctx)
    report: dict[str, Any] = {
        "db": path,
        "dry_run": bool(dry_run),
        "vacuum": bool(vacuum),
        "cleared_rows": 0,
        "input_preview_truncated": 0,
        "actual_user_input_truncated": 0,
        "scanned_rows": 0,
        "freelist_before": 0,
        "freelist_after": 0,
        "vacuumed": False,
    }
    if not is_enterprise_sqlite(path) and not os.path.isfile(path):
        return report
    connection = durable_connect(path, tenant_id=_tenant_id(ctx), timeout=5.0)
    try:
        columns = _api_usage_columns(connection)
        if "timestamp" not in columns:
            return report
        report["scanned_rows"] = int(
            connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0]
        )
        row = connection.execute("PRAGMA freelist_count").fetchone()
        report["freelist_before"] = int(row[0] or 0) if row else 0
        keep_preview = max(
            0, INPUT_PREVIEW_MAX_CHARS - len(PREVIEW_TRUNCATION_ELLIPSIS)
        )
        keep_actual = max(
            0, ACTUAL_USER_INPUT_MAX_CHARS - len(PREVIEW_TRUNCATION_ELLIPSIS)
        )
        has_preview = "input_preview" in columns
        has_actual = "actual_user_input" in columns
        has_stop = "stop_reason" in columns
        clear_where = "actual_user_input IS NOT NULL AND actual_user_input != ''"
        if has_stop:
            clear_where = (
                f"({clear_where}) AND (stop_reason IS NULL OR stop_reason != ?)"
            )
            clear_params: tuple[Any, ...] = (ACTUAL_USER_INPUT_STOP_REASON,)
        else:
            clear_params = ()
        if has_actual:
            if dry_run:
                report["cleared_rows"] = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM api_usage WHERE {clear_where}",
                        clear_params,
                    ).fetchone()[0]
                )
            else:
                cursor = connection.execute(
                    f"UPDATE api_usage SET actual_user_input='' WHERE {clear_where}",
                    clear_params,
                )
                report["cleared_rows"] = int(cursor.rowcount)
        truncate_actual_where = (
            "actual_user_input IS NOT NULL AND length(actual_user_input) > ?"
        )
        truncate_actual_params: tuple[Any, ...] = (ACTUAL_USER_INPUT_MAX_CHARS,)
        if has_stop and has_actual:
            truncate_actual_where = (
                "actual_user_input IS NOT NULL AND length(actual_user_input) > ? "
                "AND stop_reason = ?"
            )
            truncate_actual_params = (
                ACTUAL_USER_INPUT_MAX_CHARS,
                ACTUAL_USER_INPUT_STOP_REASON,
            )
        if has_actual:
            if dry_run:
                report["actual_user_input_truncated"] = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM api_usage WHERE " + truncate_actual_where,
                        truncate_actual_params,
                    ).fetchone()[0]
                )
            else:
                cursor = connection.execute(
                    "UPDATE api_usage SET actual_user_input = substr(actual_user_input, 1, ?) || ? "
                    "WHERE " + truncate_actual_where,
                    (keep_actual, PREVIEW_TRUNCATION_ELLIPSIS, *truncate_actual_params),
                )
                report["actual_user_input_truncated"] = int(cursor.rowcount)
        if has_preview:
            truncate_preview_where = (
                "input_preview IS NOT NULL AND length(input_preview) > ?"
            )
            if dry_run:
                report["input_preview_truncated"] = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM api_usage WHERE "
                        + truncate_preview_where,
                        (INPUT_PREVIEW_MAX_CHARS,),
                    ).fetchone()[0]
                )
            else:
                cursor = connection.execute(
                    "UPDATE api_usage SET input_preview = substr(input_preview, 1, ?) || ? "
                    "WHERE " + truncate_preview_where,
                    (
                        keep_preview,
                        PREVIEW_TRUNCATION_ELLIPSIS,
                        INPUT_PREVIEW_MAX_CHARS,
                    ),
                )
                report["input_preview_truncated"] = int(cursor.rowcount)
        if not dry_run:
            connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    if not dry_run and vacuum:
        report["vacuumed"] = _vacuum_db(path, report, tenant_id=_tenant_id(ctx))
    logger.info(json.dumps({"msg": "usage_history_cleanup", **report}))
    return report


def _vacuum_db(path: str, report: dict[str, Any], tenant_id: str | None = None) -> bool:
    """VACUUM on its own autocommit connection; transient locks are non-fatal."""
    vacuum_connection: sqlite3.Connection | None = None
    try:
        vacuum_connection = durable_connect(
            path,
            tenant_id=tenant_id or _tenant_id(),
            timeout=1.0,
            isolation_level=None,
            wal=False,
        )
        vacuum_connection.execute("VACUUM")
        row = vacuum_connection.execute("PRAGMA freelist_count").fetchone()
        report["freelist_after"] = int(row[0] or 0) if row else 0
        return True
    except sqlite3.Error as exc:
        logger.warning(
            json.dumps(
                {
                    "msg": "usage_vacuum_skipped",
                    "db": path,
                    "reason": str(exc),
                }
            )
        )
        return False
    finally:
        if vacuum_connection is not None:
            vacuum_connection.close()


def init_tool_output_db(context: TenantContext | None = None) -> None:
    """Initialize the independent tool_output_log DB (5-day retention)."""
    os.makedirs(db_dir(context), exist_ok=True)
    conn = durable_connect(tool_output_db_path(context), tenant_id=_tenant_id(context))
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS tool_output_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            api_usage_id INTEGER,
            timestamp TEXT NOT NULL,
            tool_name TEXT,
            tool_call_id TEXT,
            output_text TEXT,
            output_text_raw TEXT,
            output_size INTEGER,
            output_lines INTEGER,
            is_error INTEGER,
            stop_reason TEXT,
            model TEXT,
            route_tier TEXT,
            session_key TEXT,
            tenant_id TEXT,
            user_id TEXT,
            duration_ms INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_tool_output_timestamp ON tool_output_log(timestamp);
        CREATE INDEX IF NOT EXISTS idx_tool_output_tool_name ON tool_output_log(tool_name);
    """)

    # Migration: add new columns to the old DB (idempotent). Column names are hard-coded literals, not external input.
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(tool_output_log)").fetchall()
    }
    for col in ("output_text_raw", "session_key", "tenant_id", "user_id"):
        if col not in existing:
            conn.execute(f"ALTER TABLE tool_output_log ADD COLUMN {col} TEXT")
    if "duration_ms" not in existing:
        conn.execute("ALTER TABLE tool_output_log ADD COLUMN duration_ms INTEGER")

    # The session_key index must be created **after** the migration: the old DB must
    # first gain that column, otherwise "CREATE INDEX referencing a non-existent column"
    # makes initialization raise directly and the proxy fails to start.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tool_output_session ON tool_output_log(session_key)"
    )
    # One row per tool call. The same tool_result can remain the "latest round" across
    # several requests, so it was recorded repeatedly; keep the first row and make future
    # writes idempotent by tool_call_id (empty ids stay exempt from the unique index).
    conn.execute(
        "DELETE FROM tool_output_log WHERE tool_call_id != '' AND rowid NOT IN "
        "(SELECT MIN(rowid) FROM tool_output_log "
        "WHERE tool_call_id != '' GROUP BY tool_call_id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_output_call_id "
        "ON tool_output_log(tool_call_id) WHERE tool_call_id != ''"
    )
    conn.commit()

    # Five-day auto-cleanup
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=TOOL_OUTPUT_RETENTION_DAYS)
    ).isoformat()
    if _archive_before_delete(
        "tool_output_log", conn, "tool_output_log", cutoff, context
    ):
        conn.execute("DELETE FROM tool_output_log WHERE timestamp < ?", (cutoff,))
        conn.commit()
    conn.close()


# Gateway-layer log: middleware uniformly records rejected/failed/oversized requests,
# covering api_usage's troubleshooting blind spot. api_usage only records token usage of
# successful requests; when an aiohttp-layer 413 over-limit etc. prevents the handler from
# running, nothing is persisted.
_gateway_log_write_count = 0


def record_gateway_log(
    method: str,
    path: str,
    content_length: int | None,
    status_code: int,
    error_type: str | None,
    error_message: str | None,
    latency_ms: int,
    upstream: str | None = None,
    context: TenantContext | None = None,
    scope_id: str = "",
    agent_id: str = "",
) -> None:
    """Write the gateway log for non-2xx responses, oversized requests and recorded stream errors."""
    global _gateway_log_write_count
    if (
        status_code < 400
        and (content_length or 0) < GATEWAY_LOG_SIZE_THRESHOLD
        and not error_type
    ):
        return
    ctx = context if context is not None else TenantContext.default_local()
    try:
        with dbconn(db_path(ctx)) as c:
            c.execute(
                "INSERT INTO gateway_log (timestamp, method, path, content_length, status_code, "
                "error_type, error_message, upstream, latency_ms, trace_id, "
                "tenant_id, user_id, scope_id, agent_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    method,
                    path,
                    content_length,
                    status_code,
                    error_type,
                    error_message,
                    upstream,
                    latency_ms,
                    trace_context.current() or None,
                    ctx.tenant_id,
                    ctx.user_id,
                    scope_id,
                    agent_id,
                ),
            )
            _gateway_log_write_count += 1
            if _gateway_log_write_count % 200 == 0:
                cutoff = (
                    datetime.now(timezone.utc)
                    - timedelta(days=GATEWAY_LOG_RETENTION_DAYS)
                ).isoformat()
                if _archive_before_delete("gateway_log", c, "gateway_log", cutoff, ctx):
                    c.execute("DELETE FROM gateway_log WHERE timestamp < ?", (cutoff,))
    except Exception:
        pass
