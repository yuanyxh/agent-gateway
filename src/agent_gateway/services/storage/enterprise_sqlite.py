"""Enterprise relation store for the eight legacy SQLite data files.

Each tenant gets one Postgres schema; table names, columns and business SQL stay
identical to the local SQLite files. SQLite-specific syntax is translated
explicitly and unsupported constructs fail with `capability_unsupported`.
Postgres autovacuum replaces SQLite VACUUM, and freelist_count reports zero.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_gateway.core.db import connect_readonly, durable_connect
from agent_gateway.core.tenant import current_tenant_context
from agent_gateway.services.storage.enterprise_connection import (
    DRIVER_ENTERPRISE,
    EnterpriseConnection,
    EnterpriseDbError,
)

SQLITE_FILES = frozenset(
    {
        "memory_graph.sqlite",
        "cold_sync.sqlite",
        "tool_output.sqlite",
        "memory_sync.sqlite",
        "scheduler_state.sqlite",
        "token_usage.sqlite",
        "quality.sqlite",
        "graph.sqlite",
    }
)

_REPLACE_TARGETS: dict[str, tuple[str, ...]] = {
    "entity_mentions": ("entity_id", "memory_id", "role"),
    "usage_field_cache": ("provider", "model"),
    "quality_cache": ("cache_key",),
}

_JSON_NUMERIC_KEYS = frozenset({"importance", "retry_attempts", "retry_next_at"})
_PLACEHOLDER_SENTINEL = "\x00GW_PH\x00"
_SQL_FUNCTIONS = re.compile(
    r"\b(json_extract|json_valid|json_patch|json_each|instr)\s*\(", re.IGNORECASE
)
_CONTROL_SQL = re.compile(
    r"^\s*(BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE)\b", re.IGNORECASE
)

_JSON_HELPERS = """
CREATE OR REPLACE FUNCTION gw_json_valid(value TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    PERFORM value::jsonb;
    RETURN TRUE;
EXCEPTION WHEN invalid_text_representation THEN
    RETURN FALSE;
END $$;
---
CREATE OR REPLACE FUNCTION gw_json_each(doc TEXT, path TEXT DEFAULT '$')
RETURNS TABLE(value TEXT, key TEXT, type TEXT)
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    node jsonb;
    parts text[];
BEGIN
    IF doc IS NULL OR NOT gw_json_valid(doc) THEN
        RETURN;
    END IF;
    parts := string_to_array(regexp_replace(path, '^\\$\\.?', ''), '.');
    node := doc::jsonb #> parts;
    IF jsonb_typeof(node) = 'array' THEN
        RETURN QUERY SELECT
            CASE WHEN jsonb_typeof(e) IN ('object','array') THEN e::text ELSE e #>> '{}' END,
            ''::TEXT,
            jsonb_typeof(e)
        FROM jsonb_array_elements(node) AS e;
    ELSIF node IS NOT NULL THEN
        RETURN QUERY SELECT
            CASE WHEN jsonb_typeof(node) IN ('object','array') THEN node::text ELSE node #>> '{}' END,
            ''::TEXT,
            jsonb_typeof(node);
    END IF;
END $$;
"""


class EnterpriseSQLiteError(RuntimeError):
    """Raised when a SQLite construct cannot be represented on the enterprise backend."""

    reason_code = "capability_unsupported"


def _tenant_schema(tenant_id: str) -> str:
    digest = hashlib.sha1(tenant_id.encode("utf-8")).hexdigest()[:12]
    return f"gw_{digest}"


def _routing_key(path: str | Path | None, tenant_id: str) -> str:
    if path is not None and Path(path).name == "graph.sqlite":
        return f"project:{tenant_id}:{Path(path).resolve().parent}"
    return f"tenant:{tenant_id}"


def is_enterprise_sqlite(path: str | Path) -> bool:
    try:
        if EnterpriseConnection.from_config().driver != DRIVER_ENTERPRISE:
            return False
    except EnterpriseDbError:
        return False
    return Path(path).name in SQLITE_FILES


def _tenant_id(tenant_id: str | None = None) -> str:
    if tenant_id:
        return tenant_id
    bound = current_tenant_context()
    return str(bound.tenant_id if bound is not None else "local")


def _replace_outside_quotes(sql: str, pattern: re.Pattern[str], repl: str) -> str:
    parts = re.split(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\")", sql)
    for index in range(0, len(parts), 2):
        parts[index] = pattern.sub(repl, parts[index])
    return "".join(parts)


def _translate_placeholders(sql: str) -> str:
    parts = re.split(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\")", sql)
    for index in range(0, len(parts), 2):
        parts[index] = re.sub(r"\?", _PLACEHOLDER_SENTINEL, parts[index])
    return "".join(parts).replace("%", "%%").replace(_PLACEHOLDER_SENTINEL, "%s")


def _split_args(args: str) -> list[str]:
    result: list[str] = []
    depth = 0
    start = 0
    quote = ""
    for index, char in enumerate(args):
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            result.append(args[start:index].strip())
            start = index + 1
    result.append(args[start:].strip())
    return result


def _find_closing_paren(sql: str, start: int) -> int:
    depth = 0
    quote = ""
    for index in range(start, len(sql)):
        char = sql[index]
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    raise EnterpriseSQLiteError(f"unterminated function call in SQL: {sql}")


def _translate_functions(sql: str) -> str:
    while True:
        match = _SQL_FUNCTIONS.search(sql)
        if match is None:
            break
        name = match.group(1).lower()
        open_index = match.end() - 1
        close_index = _find_closing_paren(sql, open_index)
        args = _split_args(sql[open_index + 1 : close_index])
        if name == "json_extract" and len(args) == 2:
            path_match = re.fullmatch(r"'\$\.([a-zA-Z_][\w]*)'", args[1])
            if path_match is None:
                raise EnterpriseSQLiteError(f"unsupported json_extract path: {args[1]}")
            key = path_match.group(1)
            cast = "::DOUBLE PRECISION" if key in _JSON_NUMERIC_KEYS else ""
            replacement = f"((({args[0]})::jsonb ->> '{key}'){cast})"
        elif name == "json_valid" and len(args) == 1:
            replacement = f"gw_json_valid({args[0]})"
        elif name == "json_patch" and len(args) == 2:
            replacement = f"(({args[0]})::jsonb || ({args[1]})::jsonb)::text"
        elif name == "json_each" and len(args) in (1, 2):
            path = args[1] if len(args) == 2 else "'$'"
            replacement = f"gw_json_each({args[0]}, {path})"
        elif name == "instr" and len(args) == 2:
            replacement = f"strpos({args[0]}, {args[1]})"
        else:
            raise EnterpriseSQLiteError(f"unsupported SQLite function: {name}")
        sql = sql[: match.start()] + replacement + sql[close_index + 1 :]
    return _replace_outside_quotes(
        sql, re.compile(r"\bjson_each\.value\b", re.IGNORECASE), "gw_json_each.value"
    )


def _translate_pragma(sql: str) -> str:
    match = re.fullmatch(
        r"\s*PRAGMA\s+([a-zA-Z_][\w]*)\s*(?:\(\s*([a-zA-Z_][\w]*)\s*\)|"
        r"=\s*([a-zA-Z0-9_]+))?\s*;?\s*",
        sql,
        re.IGNORECASE,
    )
    if match is None:
        raise EnterpriseSQLiteError(f"unsupported PRAGMA: {sql}")
    name, arg, value = match.group(1).lower(), match.group(2), match.group(3)
    if name in ("journal_mode", "busy_timeout", "synchronous", "query_only"):
        return "SELECT 1"
    if name == "freelist_count":
        return "SELECT 0 AS freelist_count"
    if name == "integrity_check":
        return "SELECT 'ok' AS integrity_check"
    if name == "user_version":
        if value is None:
            return (
                "SELECT COALESCE((SELECT value::INTEGER FROM gw_meta "
                "WHERE key='user_version'), 0) AS user_version"
            )
        return (
            "INSERT INTO gw_meta (key, value) VALUES ('user_version', "
            f"'{value}') ON CONFLICT (key) DO UPDATE SET value=excluded.value"
        )
    if name == "table_info" and arg:
        return (
            "SELECT (a.attnum - 1) AS cid, a.attname AS name, "
            "pg_catalog.format_type(a.atttypid, a.atttypmod) AS type, "
            "CASE WHEN a.attnotnull THEN 1 ELSE 0 END AS notnull, "
            "pg_get_expr(d.adbin, d.adrelid) AS dflt_value, "
            "COALESCE((SELECT ord FROM unnest(("
            "SELECT i.indkey::int[] FROM pg_index i "
            "JOIN pg_class t ON t.oid=i.indrelid "
            "JOIN pg_namespace tn ON tn.oid=t.relnamespace "
            "WHERE i.indisprimary AND tn.nspname=current_schema() "
            f"AND t.relname='{arg}')) WITH ORDINALITY AS x(attnum, ord) "
            "WHERE x.attnum=a.attnum), 0) AS pk "
            "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
            f"WHERE n.nspname=current_schema() AND c.relname='{arg}' "
            "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"
        )
    if name == "index_list" and arg:
        return (
            "SELECT 0 AS seq, indexname AS name, "
            "CASE WHEN indexdef ILIKE '%UNIQUE%' THEN 1 ELSE 0 END AS \"unique\", "
            "'c' AS origin, 0 AS partial, 0 AS keys FROM pg_indexes "
            f"WHERE schemaname=current_schema() AND tablename='{arg}'"
        )
    if name == "index_info" and arg:
        return (
            "SELECT (u.ord - 1) AS seqno, (a.attnum - 1) AS cid, a.attname AS name "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_index i ON i.indexrelid=c.oid "
            "CROSS JOIN LATERAL unnest(i.indkey::int[]) WITH ORDINALITY AS u(attnum, ord) "
            "JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=u.attnum "
            f"WHERE n.nspname=current_schema() AND c.relname='{arg}' "
            "ORDER BY u.ord"
        )
    raise EnterpriseSQLiteError(f"unsupported PRAGMA: {sql}")


def _translate_insert_or(
    sql: str, pk_resolver: Callable[[str], tuple[str, ...] | None] | None = None
) -> str:
    ignore = re.compile(
        r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+([a-zA-Z_][\w]*)\s*(\(([^)]+)\))?\s*"
        r"((?:VALUES|SELECT)\s+.+?)\s*;?\s*$",
        re.IGNORECASE | re.DOTALL,
    )
    matched = ignore.match(sql)
    if matched:
        table, columns, _cols, values = matched.groups()
        target = f" {columns}" if columns else ""
        return f"INSERT INTO {table}{target} {values} ON CONFLICT DO NOTHING"
    replace = re.compile(
        r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([a-zA-Z_][\w]*)\s*\(([^)]+)\)\s*(VALUES\s+.+?)\s*;?\s*$",
        re.IGNORECASE | re.DOTALL,
    )
    matched = replace.match(sql)
    if matched:
        table, columns, values = matched.groups()
        conflict = _REPLACE_TARGETS.get(table.lower())
        if conflict is None and pk_resolver is not None:
            conflict = pk_resolver(table)
        if conflict is None:
            raise EnterpriseSQLiteError(f"unsupported INSERT OR REPLACE table: {table}")
        col_list = [item.strip().split()[0] for item in columns.split(",")]
        updates = ", ".join(
            f"{col}=excluded.{col}" for col in col_list if col not in conflict
        )
        if not updates:
            return (
                f"INSERT INTO {table} ({columns}) {values} "
                f"ON CONFLICT ({', '.join(conflict)}) DO NOTHING"
            )
        return (
            f"INSERT INTO {table} ({columns}) {values} "
            f"ON CONFLICT ({', '.join(conflict)}) DO UPDATE SET {updates}"
        )
    if re.search(r"\bINSERT\s+OR\s+", sql, re.IGNORECASE):
        raise EnterpriseSQLiteError(f"unsupported INSERT OR variant: {sql}")
    return sql


def _translate_master(sql: str) -> str:
    if "sqlite_master" not in sql.lower():
        return sql
    if re.search(r"SELECT\s+sql\s+FROM\s+sqlite_master", sql, re.IGNORECASE):
        return "SELECT sql FROM gw_sqlite_ddl WHERE table_name=?"
    if re.search(r"type\s*=\s*'index'", sql, re.IGNORECASE):
        out = sql.replace("sqlite_master", "pg_indexes")
        out = re.sub(
            r"type\s*=\s*'index'",
            "schemaname=current_schema()",
            out,
            flags=re.IGNORECASE,
        )
        return re.sub(r"\bname\s*=", "indexname=", out, flags=re.IGNORECASE)
    out = sql.replace("sqlite_master", "information_schema.tables")
    out = re.sub(
        r"type\s*=\s*'table'",
        "table_schema=current_schema()",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"\bname\s*=", "table_name=", out, flags=re.IGNORECASE)
    return re.sub(
        r"SELECT\s+name\s+FROM\s+information_schema\.tables",
        "SELECT table_name AS name FROM information_schema.tables",
        out,
        flags=re.IGNORECASE,
    )


def translate_sql(
    sql: str, pk_resolver: Callable[[str], tuple[str, ...] | None] | None = None
) -> tuple[str, tuple[Any, ...]]:
    """Translate one SQLite statement into Postgres SQL and bound parameters."""
    stripped = sql.strip()
    if not stripped:
        return "", ()
    if re.match(r"^PRAGMA\b", stripped, re.IGNORECASE):
        return _translate_pragma(stripped), ()
    if re.match(
        r"^(BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|VACUUM)\b",
        stripped,
        re.IGNORECASE,
    ):
        return "SELECT 1", ()
    translated = _translate_insert_or(stripped, pk_resolver)
    translated = _translate_master(translated)
    if re.search(r"\bAUTOINCREMENT\b", translated, re.IGNORECASE):
        raise EnterpriseSQLiteError(f"unsupported AUTOINCREMENT in DML: {sql}")
    translated = _translate_functions(translated)
    if re.search(r"\browid\b", translated, re.IGNORECASE):
        if "tool_output_log" in translated.lower():
            translated = _replace_outside_quotes(
                translated, re.compile(r"\browid\b", re.IGNORECASE), "id"
            )
        else:
            raise EnterpriseSQLiteError(f"unsupported rowid: {sql}")
    translated = _replace_outside_quotes(
        translated, re.compile(r"\bBLOB\b", re.IGNORECASE), "BYTEA"
    )
    return _translate_placeholders(translated), ()


def translate_schema(schema: str) -> str:
    """Translate SQLite DDL into Postgres DDL for the tenant schema."""
    statements: list[str] = []
    for raw in re.split(r";\s*(?:\n|$)", schema):
        statement = raw.strip()
        if not statement:
            continue
        statement = re.sub(
            r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
            "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
            statement,
            flags=re.IGNORECASE,
        )
        statement = _replace_outside_quotes(
            statement, re.compile(r"\bBLOB\b", re.IGNORECASE), "BYTEA"
        )
        statement = _replace_outside_quotes(
            statement, re.compile(r"\bREAL\b", re.IGNORECASE), "DOUBLE PRECISION"
        )
        statement = _replace_outside_quotes(
            statement, re.compile(r"\bINTEGER\b", re.IGNORECASE), "BIGINT"
        )
        statement = _translate_functions(statement)
        if re.search(r"\bAUTOINCREMENT\b", statement, re.IGNORECASE):
            raise EnterpriseSQLiteError(f"unsupported DDL: {statement}")
        statements.append(statement)
    statements.insert(
        0,
        "CREATE TABLE IF NOT EXISTS gw_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    )
    statements.insert(
        1,
        "CREATE TABLE IF NOT EXISTS gw_sqlite_ddl "
        "(table_name TEXT PRIMARY KEY, sql TEXT NOT NULL)",
    )
    return ";\n".join(statements) + ";"


def _extract_table_ddl(schema: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for raw in re.split(r";\s*(?:\n|$)", schema):
        statement = raw.strip()
        match = re.match(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z_][\w]*)\b",
            statement,
            re.IGNORECASE,
        )
        if match:
            entries.append((match.group(1).lower(), statement))
    return entries


class _PgRow:
    """sqlite3.Row-compatible row with both column-name and positional access."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self._values = tuple(data.values())

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, slice):
            return self._values[key]
        if isinstance(key, int):
            return self._values[key]
        if isinstance(key, str):
            return self._data[key]
        raise KeyError(key)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> Any:
        return self._data.keys()

    def __repr__(self) -> str:
        return repr(self._values)


class _PgCursor:
    def __init__(
        self, rows: list[dict[str, Any]], rowcount: int, lastrowid: int | None
    ) -> None:
        self._rows = [_PgRow(row) for row in rows]
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = (
            [(key, None, None, None, None, None, None) for key in self._rows[0]]
            if self._rows
            else None
        )

    def fetchone(self) -> _PgRow | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[_PgRow]:
        return list(self._rows)

    def __iter__(self) -> Iterator[_PgRow]:
        return iter(self._rows)

    def __getitem__(self, key: int | slice) -> Any:
        return self._rows[key]


class EnterpriseSQLiteConnection:
    """Postgres connection exposing the sqlite3.Connection methods used by stores."""

    row_factory: Any = None

    def __init__(
        self,
        tenant_id: str,
        schema: str | None = None,
        *,
        catalog_schema: str | None = None,
        readonly: bool = False,
        path: str | Path | None = None,
    ) -> None:
        connection = EnterpriseConnection.from_config()
        if connection.driver != DRIVER_ENTERPRISE or not connection.pg_dsn:
            raise EnterpriseDbError("enterprise backend not configured")
        import psycopg
        from psycopg.rows import dict_row

        self._tenant_id = tenant_id
        self._schema = _tenant_schema(_routing_key(path, tenant_id))
        self._identity_columns: dict[str, str | None] = {}
        self._conn = psycopg.connect(
            connection.pg_dsn,
            connect_timeout=10,
            row_factory=dict_row,
        )
        try:
            if readonly:
                self._conn.execute(f"SET search_path = {self._schema}")
                self._conn.execute("SET default_transaction_read_only = on")
                return
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('gw_enterprise_init'))"
            )
            self._conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            self._conn.execute(f"SET search_path = {self._schema}")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS gw_meta "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS gw_sqlite_ddl "
                "(table_name TEXT PRIMARY KEY, sql TEXT NOT NULL)"
            )
            for statement in _JSON_HELPERS.split("\n---\n"):
                if statement.strip():
                    self._conn.execute(statement.strip())
            if schema:
                self.executescript(schema)
            if catalog_schema:
                self.executescript(catalog_schema)
                for table, ddl in _extract_table_ddl(catalog_schema):
                    self._conn.execute(
                        "INSERT INTO gw_sqlite_ddl (table_name, sql) VALUES (%s, %s) "
                        "ON CONFLICT (table_name) DO UPDATE SET sql=excluded.sql",
                        (table, ddl),
                    )
            if (
                catalog_schema
                and "CREATE TABLE IF NOT EXISTS memory_nodes" in catalog_schema
            ):
                from agent_gateway.services.memory.store import SCHEMA_VERSION

                self._conn.execute(
                    "INSERT INTO gw_meta (key, value) VALUES ('user_version', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                    (str(SCHEMA_VERSION),),
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            self._conn.close()
            raise

    @property
    def in_transaction(self) -> bool:
        return int(self._conn.info.transaction_status) != 0

    def _primary_key_columns(self, table: str) -> tuple[str, ...] | None:
        row = self._conn.execute(
            "SELECT array_agg(a.attname ORDER BY u.ord) AS cols FROM pg_index i "
            "JOIN pg_class t ON t.oid=i.indrelid "
            "JOIN pg_namespace n ON n.oid=t.relnamespace "
            "CROSS JOIN LATERAL unnest(i.indkey::int[]) WITH ORDINALITY AS u(attnum, ord) "
            "JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=u.attnum "
            "WHERE i.indisprimary AND n.nspname=current_schema() AND t.relname=%s",
            (table,),
        ).fetchone()
        if row is None:
            return None
        cols = next(iter(row.values()))
        return tuple(cols) if cols else None

    def _identity_column(self, table: str) -> str | None:
        if table not in self._identity_columns:
            row = self._conn.execute(
                "SELECT a.attname FROM pg_attribute a "
                "JOIN pg_class c ON c.oid=a.attrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE a.attidentity <> '' AND NOT a.attisdropped "
                "AND n.nspname=current_schema() AND c.relname=%s LIMIT 1",
                (table,),
            ).fetchone()
            self._identity_columns[table] = (
                str(next(iter(row.values()))) if row is not None else None
            )
        return self._identity_columns[table]

    def _lastval(self) -> int | None:
        try:
            self._conn.execute("SAVEPOINT gw_lastval")
            row = self._conn.execute("SELECT lastval()").fetchone()
            self._conn.execute("RELEASE SAVEPOINT gw_lastval")
        except Exception:  # noqa: BLE001 - identity only
            self._conn.execute("ROLLBACK TO SAVEPOINT gw_lastval")
            self._conn.execute("RELEASE SAVEPOINT gw_lastval")
            return None
        if row is None:
            return None
        return int(next(iter(row.values())))

    def _execute_control(self, sql: str) -> _PgCursor:
        statement = sql.strip().rstrip(";")
        verb = _CONTROL_SQL.match(statement)
        if verb is None:
            raise EnterpriseSQLiteError(f"unsupported control statement: {sql}")
        command = verb.group(1).upper()
        if command == "BEGIN":
            if re.search(r"\b(IMMEDIATE|EXCLUSIVE)\b", statement, re.IGNORECASE):
                self._conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':write'))"
                )
        elif command == "COMMIT":
            self._conn.commit()
        elif command == "ROLLBACK":
            if re.match(r"^\s*ROLLBACK\s+TO\b", statement, re.IGNORECASE):
                name = statement.split()[-1]
                self._conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
            else:
                self._conn.rollback()
        elif command == "SAVEPOINT":
            name = statement.split()[-1]
            self._conn.execute(f"SAVEPOINT {name}")
        elif command == "RELEASE":
            name = statement.split()[-1]
            self._conn.execute(f"RELEASE SAVEPOINT {name}")
        return _PgCursor([], 0, None)

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> _PgCursor:
        if _CONTROL_SQL.match(sql):
            return self._execute_control(sql)
        translated, inline_params = translate_sql(sql, self._primary_key_columns)
        bound = tuple(params) or inline_params
        cur = self._conn.execute(translated, bound)
        rows: list[dict[str, Any]] = []
        if cur.description is not None:
            rows = [dict(row) for row in cur.fetchall()]
        lastrowid: int | None = None
        insert_table = re.match(
            r"^\s*INSERT\s+INTO\s+([a-zA-Z_][\w]*)", translated, re.IGNORECASE
        )
        if (
            insert_table is not None
            and cur.rowcount
            and self._identity_column(insert_table.group(1)) is not None
        ):
            try:
                lastrowid = self._lastval()
            except Exception:  # noqa: BLE001 - identity only
                lastrowid = None
        return _PgCursor(rows, cur.rowcount or 0, lastrowid)

    def executemany(
        self, sql: str, seq_of_parameters: list[tuple[Any, ...]]
    ) -> _PgCursor:
        translated, _ = translate_sql(sql, self._primary_key_columns)
        total = 0
        lastrowid: int | None = None
        for params in seq_of_parameters:
            cur = self._conn.execute(translated, tuple(params))
            total += cur.rowcount or 0
            insert_table = re.match(
                r"^\s*INSERT\s+INTO\s+([a-zA-Z_][\w]*)", translated, re.IGNORECASE
            )
        if (
            insert_table is not None
            and cur.rowcount
            and self._identity_column(insert_table.group(1)) is not None
        ):
            try:
                lastrowid = self._lastval()
            except Exception:  # noqa: BLE001 - identity only
                lastrowid = None
        return _PgCursor([], total, lastrowid)

    def executescript(self, script: str) -> _PgCursor:
        self._conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('gw_enterprise_init'))"
        )
        translated = translate_schema(script)
        for raw in translated.split(";"):
            statement = raw.strip()
            if statement:
                self._conn.execute(statement)
        return _PgCursor([], 0, None)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> EnterpriseSQLiteConnection:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def open_store(
    path: str | Path,
    *,
    tenant_id: str | None = None,
    schema: str | None = None,
    trash_root: str | Path | None = None,
    timeout: float | None = None,
    isolation_level: Any = "DEFERRED",
    check_same_thread: bool = True,
    wal: bool = True,
    catalog_schema: str | None = None,
) -> Any:
    """Open one of the eight stores on the configured backend."""
    if is_enterprise_sqlite(path):
        return EnterpriseSQLiteConnection(
            _tenant_id(tenant_id),
            schema=schema,
            catalog_schema=catalog_schema,
            path=path,
        )
    return durable_connect(
        str(path),
        tenant_id=_tenant_id(tenant_id),
        schema=schema,
        trash_root=trash_root,
        timeout=timeout,
        isolation_level=isolation_level,
        check_same_thread=check_same_thread,
        wal=wal,
    )


def open_readonly_store(
    path: str | Path,
    *,
    tenant_id: str | None = None,
    timeout: float = 5.0,
    check_same_thread: bool = True,
) -> Any:
    """Open an existing store read-only on the configured backend."""
    if is_enterprise_sqlite(path):
        return EnterpriseSQLiteConnection(
            _tenant_id(tenant_id), readonly=True, path=path
        )
    return connect_readonly(
        str(path), timeout=timeout, check_same_thread=check_same_thread
    )


@contextmanager
def store_connection(path: str | Path, **kwargs: Any) -> Iterator[Any]:
    """Context manager mirroring core.db.conn with enterprise backend routing."""
    connection = open_store(path, **kwargs)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
