"""Scope table helpers and v12 default-scope backfill."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from typing import TypedDict

from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import (
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
    tenant_scope_id,
    validate_scope_id,
)

logger = logging.getLogger("server")


def _event(event: Event, **fields: object) -> None:
    payload: dict[str, object] = {
        "ts": format_utc_timestamp(),
        "msg": str(event),
        "event": str(event),
    }
    payload.update(fields)
    logger.info(json.dumps(payload, ensure_ascii=False))


SCOPE_TYPE_TENANT = "enterprise"
SCOPE_TYPE_PUBLIC = "public"
SCOPE_TYPE_PERSONAL = "personal"


class ScopeMigrationResult(TypedDict):
    tenant_id: str
    default_scope_id: str
    scopes: list[str]
    updated: int
    remaining: int
    truncated: bool
    next_cursor: str | None


_DEFAULT_COLUMN_TABLES: tuple[tuple[str, str, str], ...] = (
    ("memory_nodes", "owner_scope_id", "node_id"),
    ("memory_edges", "scope_id", "edge_id"),
    ("neurons", "scope_id", "neuron_id"),
    ("synapses", "scope_id", "synapse_id"),
    ("memory_activation", "scope_id", "node_id"),
    ("activation_buffer", "scope_id", "neuron_id"),
    ("replay_runs", "scope_id", "run_id"),
    ("entities", "scope_id", "entity_id"),
    ("anchors", "scope_id", "entity_id"),
    ("entity_aliases", "scope_id", "rowid"),
    ("fact_embeddings", "scope_id", "edge_id"),
    ("anchor_summaries", "scope_id", "rowid"),
    ("entity_merges", "scope_id", "merge_id"),
)


def _now() -> str:
    return datetime.now().isoformat()


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _insert_scope(
    connection: sqlite3.Connection,
    *,
    scope_id: str,
    tenant_id: str,
    scope_type: str,
    parent_scope_id: str,
    owner_user_id: str,
    name: str,
) -> None:
    now = _now()
    connection.execute(
        "INSERT INTO scopes (scope_id, tenant_id, scope_type, parent_scope_id, "
        "owner_user_id, name, config_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(scope_id) DO NOTHING",
        (
            scope_id,
            tenant_id,
            scope_type,
            parent_scope_id,
            owner_user_id,
            name,
            json.dumps({}, ensure_ascii=False),
            now,
            now,
        ),
    )


def ensure_default_scopes(
    connection: sqlite3.Connection, tenant_id: str, user_id: str
) -> list[str]:
    """Create the tenant, tenant-public and personal scopes if missing."""
    if "scopes" not in _table_names(connection):
        return []
    tenant = tenant_scope_id(tenant_id)
    public = tenant_public_scope_id(tenant_id)
    personal = personal_scope_id(tenant_id, user_id)
    _insert_scope(
        connection,
        scope_id=tenant,
        tenant_id=tenant_id,
        scope_type=SCOPE_TYPE_TENANT,
        parent_scope_id="",
        owner_user_id="",
        name=tenant_id,
    )
    _insert_scope(
        connection,
        scope_id=public,
        tenant_id=tenant_id,
        scope_type=SCOPE_TYPE_PUBLIC,
        parent_scope_id=tenant,
        owner_user_id="",
        name="public",
    )
    _insert_scope(
        connection,
        scope_id=personal,
        tenant_id=tenant_id,
        scope_type=SCOPE_TYPE_PERSONAL,
        parent_scope_id=tenant,
        owner_user_id=str(user_id),
        name=user_id,
    )
    return [tenant, public, personal]


def _scope_tables(connection: sqlite3.Connection) -> list[tuple[str, str, str]]:
    tables = _table_names(connection)
    found: list[tuple[str, str, str]] = []
    for table, column, key in _DEFAULT_COLUMN_TABLES:
        if table not in tables or column not in _columns(connection, table):
            continue
        found.append((table, column, key))
    return found


def _empty_condition(table: str, column: str) -> str:
    if table == "memory_nodes":
        return (
            f"({column} = '' OR {column} IS NULL "
            "OR visibility_scope_id = '' OR visibility_scope_id IS NULL)"
        )
    return f"({column} = '' OR {column} IS NULL)"


def scope_backfill_status(connection: sqlite3.Connection) -> dict[str, int]:
    pending: dict[str, int] = {}
    for table, column, _key in _scope_tables(connection):
        condition = _empty_condition(table, column)
        row = connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {condition}"
        ).fetchone()
        count = int(row[0]) if row else 0
        if count:
            pending[table] = count
    return pending


_INTEGER_KEYS = frozenset({"rowid", "edge_id", "synapse_id", "merge_id"})


def _cursor_value(key: str, raw: str) -> object:
    if not raw:
        return None
    if key in _INTEGER_KEYS:
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"invalid migration cursor: {raw}") from exc
    return raw


def _pending_for_table(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    key: str,
    cursor_value: object,
) -> int:
    condition = _empty_condition(table, column)
    params: list[object] = []
    if cursor_value is not None:
        condition += f" AND {key} > ?"
        params.append(cursor_value)
    row = connection.execute(
        f"SELECT COUNT(*) FROM {table} WHERE {condition}", params
    ).fetchone()
    return int(row[0]) if row else 0


def migrate_scope_v12(
    connection: sqlite3.Connection,
    tenant_id: str,
    user_id: str,
    *,
    limit: int = 500,
    cursor: str | None = None,
    default_scope_id: str | None = None,
    default_scope_name: str | None = None,
) -> ScopeMigrationResult:
    """Backfill legacy rows with the default personal scope in bounded batches."""
    ensured = ensure_default_scopes(connection, tenant_id, user_id)
    default_scope = (
        validate_scope_id(default_scope_id)
        if default_scope_id
        else personal_scope_id(tenant_id, user_id)
    )
    ScopeRef(tenant_id, default_scope)
    _event(
        Event.MIGRATION_STARTED,
        tenant_id=tenant_id,
        mode="backfill",
        limit=limit,
        cursor=cursor or "",
    )
    if default_scope not in ensured and "scopes" in _table_names(connection):
        _insert_scope(
            connection,
            scope_id=default_scope,
            tenant_id=tenant_id,
            scope_type="custom",
            parent_scope_id=tenant_scope_id(tenant_id),
            owner_user_id=str(user_id),
            name=default_scope_name or default_scope,
        )
        ensured.append(default_scope)
    entries = _scope_tables(connection)
    column_cache: dict[str, set[str]] = {
        table: _columns(connection, table) for table, _column, _key in entries
    }
    cursor_table = ""
    cursor_key = ""
    if cursor:
        cursor_table, _, cursor_key = cursor.partition(":")
    start_index = 0
    if cursor_table:
        names = [table for table, _column, _key in entries]
        if cursor_table in names:
            start_index = names.index(cursor_table)
        else:
            raise ValueError(f"unknown migration cursor table: {cursor_table}")
    updated_total = 0
    remaining_budget = max(0, limit)
    next_cursor: str | None = None
    for index in range(start_index, len(entries)):
        table, column, key = entries[index]
        active_cursor = _cursor_value(key, cursor_key if index == start_index else "")
        while remaining_budget > 0:
            requested = remaining_budget
            params: list[object] = []
            where = _empty_condition(table, column)
            if active_cursor is not None:
                where += f" AND {key} > ?"
                params.append(active_cursor)
            params.append(requested)
            rows = connection.execute(
                f"SELECT {key} FROM {table} WHERE {where} ORDER BY {key} LIMIT ?",
                params,
            ).fetchall()
            keys = [row[0] for row in rows]
            if not keys:
                break
            placeholders = ",".join("?" for _ in keys)
            if table == "memory_nodes" and "visibility_scope_id" in column_cache.get(
                "memory_nodes", set()
            ):
                connection.execute(
                    "UPDATE memory_nodes SET "
                    "owner_scope_id = CASE WHEN owner_scope_id = '' OR "
                    "owner_scope_id IS NULL THEN ? ELSE owner_scope_id END, "
                    "visibility_scope_id = CASE WHEN owner_scope_id IS NOT NULL "
                    "AND owner_scope_id != '' THEN owner_scope_id ELSE ? END "
                    f"WHERE node_id IN ({placeholders}) AND ({where})",
                    [default_scope, default_scope, *keys, *params[:-1]],
                )
            else:
                connection.execute(
                    f"UPDATE {table} SET {column} = ? WHERE {key} IN ({placeholders})",
                    [default_scope, *keys],
                )
            updated_total += len(keys)
            remaining_budget -= len(keys)
            active_cursor = keys[-1]
            if len(keys) < requested:
                break
        if _pending_for_table(connection, table, column, key, active_cursor) > 0:
            next_cursor = (
                f"{table}:{active_cursor if active_cursor is not None else ''}"
            )
            break
    pending = scope_backfill_status(connection)
    remaining = sum(pending.values())
    truncated = remaining > 0
    if truncated and next_cursor is None:
        for table, _column, _key in entries:
            if table in pending:
                next_cursor = f"{table}:"
                break
    if truncated:
        _event(
            Event.MIGRATION_PROGRESS,
            updated=updated_total,
            remaining=remaining,
            truncated=True,
        )
    _event(
        Event.MIGRATION_COMPLETED,
        tenant_id=tenant_id,
        updated=updated_total,
        remaining=remaining,
    )
    return {
        "tenant_id": tenant_id,
        "default_scope_id": default_scope,
        "scopes": ensured,
        "updated": updated_total,
        "remaining": remaining,
        "truncated": truncated,
        "next_cursor": next_cursor if truncated else None,
    }
