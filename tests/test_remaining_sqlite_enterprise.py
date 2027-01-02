"""Tests for unified routing and SQL translation of the eight legacy SQLite stores."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent_gateway.core.db import durable_connect
from agent_gateway.services.storage import enterprise_sqlite as bridge
from agent_gateway.services.storage.enterprise_connection import (
    DRIVER_ENTERPRISE,
    DRIVER_LOCAL,
    EnterpriseConnection,
    EnterpriseDbError,
)


class TranslationTest(unittest.TestCase):
    def test_pragma_translation(self) -> None:
        cases = {
            "PRAGMA journal_mode=WAL": "SELECT 1",
            "PRAGMA busy_timeout=10000": "SELECT 1",
            "PRAGMA freelist_count": "SELECT 0 AS freelist_count",
            "PRAGMA integrity_check": "SELECT 'ok' AS integrity_check",
        }
        for sql, expected in cases.items():
            with self.subTest(sql=sql):
                self.assertEqual(bridge.translate_sql(sql), (expected, ()))

        version, _ = bridge.translate_sql("PRAGMA user_version")
        self.assertIn("FROM gw_meta", version)
        version_set, _ = bridge.translate_sql("PRAGMA user_version=14")
        self.assertIn("'user_version', '14'", version_set)
        self.assertIn("ON CONFLICT (key)", version_set)

        info, _ = bridge.translate_sql("PRAGMA table_info(memory_nodes)")
        self.assertIn("pg_attribute", info)
        self.assertIn("i.indisprimary", info)
        self.assertIn("c.relname='memory_nodes'", info)
        index_list, _ = bridge.translate_sql("PRAGMA index_list(memory_edges)")
        self.assertIn("pg_indexes", index_list)
        self.assertIn("tablename='memory_edges'", index_list)
        index_info, _ = bridge.translate_sql("PRAGMA index_info(UNIQUE_edges)")
        self.assertIn("pg_index", index_info)
        self.assertIn("c.relname='UNIQUE_edges'", index_info)

    def test_sqlite_master_translation(self) -> None:
        tables, _ = bridge.translate_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        self.assertIn("table_name AS name", tables)
        self.assertIn("information_schema.tables", tables)

        exists, _ = bridge.translate_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
        )
        self.assertIn("table_name=%s", exists)

        index, _ = bridge.translate_sql(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?"
        )
        self.assertIn("FROM pg_indexes", index)
        self.assertIn("indexname=%s", index)

        ddl, _ = bridge.translate_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?"
        )
        self.assertEqual(ddl, "SELECT sql FROM gw_sqlite_ddl WHERE table_name=%s")

    def test_insert_or_translation(self) -> None:
        ignore, _ = bridge.translate_sql(
            "INSERT OR IGNORE INTO synced (content, source_file) VALUES (?, ?)"
        )
        self.assertEqual(
            ignore,
            "INSERT INTO synced (content, source_file) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        )

        replace, _ = bridge.translate_sql(
            "INSERT OR REPLACE INTO entity_mentions (entity_id, memory_id, role, confidence) "
            "VALUES (?, ?, ?, ?)"
        )
        self.assertIn("ON CONFLICT (entity_id, memory_id, role) DO UPDATE", replace)
        self.assertNotIn("entity_id=excluded.entity_id", replace)
        self.assertIn("confidence=excluded.confidence", replace)

        cache, _ = bridge.translate_sql(
            "INSERT OR REPLACE INTO quality_cache (cache_key, created_at, expires_at, result_json) "
            "VALUES (?, ?, ?, ?)"
        )
        self.assertIn("ON CONFLICT (cache_key) DO UPDATE", cache)

        dynamic, _ = bridge.translate_sql(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            lambda table: ("key",) if table == "meta" else None,
        )
        self.assertIn("ON CONFLICT (key) DO UPDATE SET value=excluded.value", dynamic)

        select_sql, _ = bridge.translate_sql(
            "INSERT OR IGNORE INTO entity_mentions (entity_id, memory_id, role) "
            "SELECT ?, memory_id, ? FROM entity_mentions WHERE entity_id=?"
        )
        self.assertIn("SELECT", select_sql)
        self.assertIn("ON CONFLICT DO NOTHING", select_sql)

        with self.assertRaises(bridge.EnterpriseSQLiteError) as caught:
            bridge.translate_sql("INSERT OR ABORT INTO synced VALUES (?)")
        self.assertEqual(caught.exception.reason_code, "capability_unsupported")

    def test_sqlite_function_translation(self) -> None:
        sql, _ = bridge.translate_sql(
            "SELECT node_id FROM memory_nodes WHERE json_extract(metadata, '$.point_id')=? "
            "AND json_valid(metadata) AND title LIKE '%?%'"
        )
        self.assertIn("(((metadata)::jsonb ->> 'point_id'))=%s", sql)
        self.assertIn("gw_json_valid(metadata)", sql)
        self.assertIn("title LIKE '%%?%%'", sql)

        numeric, _ = bridge.translate_sql(
            "SELECT COALESCE(json_extract(metadata, '$.importance'), 5) FROM memory_nodes"
        )
        self.assertIn(
            "COALESCE((((metadata)::jsonb ->> 'importance')::DOUBLE PRECISION), 5)",
            numeric,
        )

        percent, _ = bridge.translate_sql(
            "SELECT node_id FROM anchors WHERE name LIKE 'personal:%' AND owner_user_id=?"
        )
        self.assertIn("LIKE 'personal:%%'", percent)
        self.assertIn("owner_user_id=%s", percent)

        patch_sql, _ = bridge.translate_sql(
            "UPDATE memory_nodes SET metadata=json_patch(metadata, ?) WHERE node_id=?"
        )
        self.assertIn("((metadata)::jsonb || (%s)::jsonb)::text", patch_sql)

        each_sql, _ = bridge.translate_sql(
            "SELECT 1 FROM json_each(memory_nodes.metadata, '$.legacy_ids') "
            "WHERE json_each.value=?"
        )
        self.assertIn("gw_json_each(memory_nodes.metadata, '$.legacy_ids')", each_sql)
        self.assertIn("gw_json_each.value=%s", each_sql)

        instr_sql, _ = bridge.translate_sql(
            "SELECT instr(route_detail, 'upstream=') FROM api_usage"
        )
        self.assertIn("strpos(route_detail, 'upstream=')", instr_sql)

    def test_unsupported_statements_fail_closed(self) -> None:
        with self.assertRaises(bridge.EnterpriseSQLiteError):
            bridge.translate_sql("PRAGMA coding=unknown")
        with self.assertRaises(bridge.EnterpriseSQLiteError):
            bridge.translate_sql("INSERT OR REPLACE INTO unknown_table (a) VALUES (?)")
        with self.assertRaises(bridge.EnterpriseSQLiteError):
            bridge.translate_sql("SELECT json_extract(metadata, '$')")
        with self.assertRaises(bridge.EnterpriseSQLiteError):
            bridge.translate_schema(
                "CREATE TABLE t (id INTEGER NOT NULL AUTOINCREMENT, name TEXT);"
            )
        with self.assertRaises(bridge.EnterpriseSQLiteError):
            bridge.translate_sql("SELECT rowid FROM memory_nodes")
        rowid_sql, _ = bridge.translate_sql(
            "SELECT MIN(rowid) FROM tool_output_log WHERE tool_call_id != ''"
        )
        self.assertIn("MIN(id)", rowid_sql)

    def test_schema_translation(self) -> None:
        translated = bridge.translate_schema(
            "CREATE TABLE IF NOT EXISTS memory_edges ("
            "edge_id INTEGER PRIMARY KEY AUTOINCREMENT, centroid BLOB, "
            "weight REAL DEFAULT 1.0, count INTEGER DEFAULT 0);\n"
            "CREATE INDEX IF NOT EXISTS idx_nodes_hash ON memory_nodes("
            "json_extract(metadata, '$.episode_id')) WHERE json_valid(metadata);"
        )
        self.assertIn("CREATE TABLE IF NOT EXISTS gw_meta", translated)
        self.assertIn("CREATE TABLE IF NOT EXISTS gw_sqlite_ddl", translated)
        self.assertIn("BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", translated)
        self.assertIn("centroid BYTEA", translated)
        self.assertIn("weight DOUBLE PRECISION DEFAULT 1.0", translated)
        self.assertIn("count BIGINT DEFAULT 0", translated)
        self.assertNotIn("AUTOINCREMENT", translated)
        self.assertIn("(metadata)::jsonb ->> 'episode_id'", translated)
        self.assertIn("gw_json_valid(metadata)", translated)

    def test_pg_row_matches_sqlite_row_sequence_semantics(self) -> None:
        row = bridge._PgRow({"node_id": "n1", "content": "hello"})
        self.assertEqual(tuple(row), ("n1", "hello"))
        self.assertEqual(dict(row), {"node_id": "n1", "content": "hello"})
        self.assertEqual(row[0], "n1")
        self.assertEqual(row["content"], "hello")
        self.assertEqual(row[:1], ("n1",))
        self.assertEqual(list(row.keys()), ["node_id", "content"])
        self.assertEqual(len(row), 2)
        cursor = bridge._PgCursor([{"node_id": "n1"}, {"node_id": "n2"}], 2, None)
        self.assertEqual([row["node_id"] for row in cursor], ["n1", "n2"])
        self.assertEqual(cursor[0][0], "n1")


class RoutingTest(unittest.TestCase):
    def test_tenant_schema_is_stable_and_isolated(self) -> None:
        schema_a = bridge._tenant_schema("tenant-a")
        schema_b = bridge._tenant_schema("tenant-b")
        self.assertTrue(schema_a.startswith("gw_"))
        self.assertEqual(len(schema_a), 15)
        self.assertNotEqual(schema_a, schema_b)
        self.assertEqual(
            bridge._tenant_schema(bridge._routing_key(None, "tenant-a")),
            "gw_" + hashlib.sha1(b"tenant:tenant-a").hexdigest()[:12],
        )

    def test_project_graph_schema_isolated_per_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = bridge._routing_key(Path(tmp) / "p1" / "graph.sqlite", "t1")
            second = bridge._routing_key(Path(tmp) / "p2" / "graph.sqlite", "t1")
            self.assertNotEqual(
                bridge._tenant_schema(first), bridge._tenant_schema(second)
            )
            self.assertEqual(
                bridge._routing_key(Path(tmp) / "memory_graph.sqlite", "t1"),
                "tenant:t1",
            )

    def test_explicit_timeout_honors_busy_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quality.sqlite"
            connection = durable_connect(str(path), tenant_id="t1", timeout=1.0)
            try:
                self.assertEqual(
                    int(connection.execute("PRAGMA busy_timeout").fetchone()[0]), 1000
                )
            finally:
                connection.close()
            connection = durable_connect(str(path), tenant_id="t1", timeout=10.0)
            try:
                self.assertEqual(
                    int(connection.execute("PRAGMA busy_timeout").fetchone()[0]), 10000
                )
            finally:
                connection.close()

    def test_enterprise_detection(self) -> None:
        root = tempfile.gettempdir()
        config = SimpleNamespace(driver=DRIVER_ENTERPRISE, pg_dsn="", bucket="")
        with patch.object(EnterpriseConnection, "from_config", return_value=config):
            for name in bridge.SQLITE_FILES:
                self.assertTrue(bridge.is_enterprise_sqlite(Path(root) / name))
            self.assertFalse(bridge.is_enterprise_sqlite(Path(root) / "data.sqlite"))
        config = SimpleNamespace(driver=DRIVER_LOCAL, pg_dsn="", bucket="")
        with patch.object(EnterpriseConnection, "from_config", return_value=config):
            self.assertFalse(
                bridge.is_enterprise_sqlite(Path(root) / "memory_graph.sqlite")
            )
        with patch.object(
            EnterpriseConnection,
            "from_config",
            side_effect=EnterpriseDbError("not configured"),
        ):
            self.assertFalse(
                bridge.is_enterprise_sqlite(Path(root) / "memory_graph.sqlite")
            )

    def test_local_mode_routes_to_durable_connect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory_sync.sqlite"
            connection = bridge.open_store(path, tenant_id="tenant-a", trash_root=tmp)
            try:
                self.assertIsInstance(connection, sqlite3.Connection)
                connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
                connection.execute("INSERT INTO t (name) VALUES ('ok')")
                connection.commit()
                self.assertEqual(
                    connection.execute("SELECT name FROM t").fetchone()[0], "ok"
                )
            finally:
                connection.close()
            reopened = durable_connect(str(path), tenant_id="tenant-a")
            try:
                self.assertEqual(
                    reopened.execute("SELECT name FROM t").fetchone()[0], "ok"
                )
            finally:
                reopened.close()

    def test_store_connection_rolls_back_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quality.sqlite"
            with self.assertRaises(RuntimeError):
                with bridge.store_connection(path, tenant_id="tenant-a") as conn:
                    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
                    conn.execute("INSERT INTO t VALUES (1)")
                    raise RuntimeError("fail")
            with bridge.store_connection(path, tenant_id="tenant-a") as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 0
                )


class EnterpriseConnectionTest(unittest.TestCase):
    def _fake_connection(
        self, catalog_schema: str | None = None
    ) -> tuple[bridge.EnterpriseSQLiteConnection, list[Any]]:
        config = SimpleNamespace(
            driver=DRIVER_ENTERPRISE, pg_dsn="postgresql://fake", bucket="bucket"
        )
        executed: list[Any] = []
        state = {"status": 0}

        def run(sql: str, params: object = ()) -> object:
            executed.append((sql, params))
            if sql.startswith("SELECT lastval"):
                return SimpleNamespace(
                    fetchone=lambda: {"lastval": 7}, description=None, rowcount=1
                )
            if "a.attidentity" in sql:
                return SimpleNamespace(
                    fetchone=lambda: {"attname": "id"}, description=None, rowcount=1
                )
            return SimpleNamespace(fetchall=lambda: [], description=None, rowcount=1)

        def commit() -> None:
            executed.append(("COMMIT", ()))
            state["status"] = 0

        def rollback() -> None:
            executed.append(("ROLLBACK", ()))
            state["status"] = 0

        fake = SimpleNamespace(
            execute=run,
            commit=commit,
            rollback=rollback,
            close=lambda: None,
            info=SimpleNamespace(transaction_status=state["status"]),
        )
        fake.info.transaction_status = state["status"]
        with patch.object(EnterpriseConnection, "from_config", return_value=config):
            with patch("psycopg.connect", return_value=fake):
                conn = bridge.EnterpriseSQLiteConnection(
                    "tenant-a", catalog_schema=catalog_schema
                )
        return conn, executed

    def test_init_sets_tenant_schema_and_executes(self) -> None:
        conn, executed = self._fake_connection()
        sqls = [item[0] for item in executed]
        self.assertIn("CREATE SCHEMA IF NOT EXISTS gw_53c8b79063d7", sqls)
        self.assertIn("SET search_path = gw_53c8b79063d7", sqls)
        self.assertTrue(
            any(
                sql.startswith("CREATE OR REPLACE FUNCTION gw_json_valid(value TEXT)")
                for sql in sqls
            )
        )
        self.assertTrue(
            any(
                sql.startswith("CREATE OR REPLACE FUNCTION gw_json_each(doc TEXT")
                for sql in sqls
            )
        )
        cursor = conn.execute(
            "INSERT OR IGNORE INTO synced (content, source_file) VALUES (?, ?)",
            ("abc", "note.md"),
        )
        self.assertEqual(cursor.rowcount, 1)
        self.assertEqual(cursor.lastrowid, 7)
        self.assertIn(
            "INSERT INTO synced (content, source_file) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [item[0] for item in executed],
        )

    def test_catalog_schema_creates_tables_and_records_ddl(self) -> None:
        catalog = (
            "CREATE TABLE IF NOT EXISTS memory_nodes ("
            "node_id TEXT PRIMARY KEY, metadata TEXT);"
        )
        _, executed = self._fake_connection(catalog_schema=catalog)
        sqls = [item[0] for item in executed]
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS memory_nodes (node_id TEXT PRIMARY KEY, metadata TEXT)",
            sqls,
        )
        self.assertTrue(
            any(
                isinstance(item[1], tuple)
                and len(item[1]) > 0
                and item[1][0] == "memory_nodes"
                for item in executed
            )
        )
        self.assertIn(
            (
                "INSERT INTO gw_meta (key, value) VALUES ('user_version', %s) "
                "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                ("14",),
            ),
            executed,
        )

    def test_readonly_connection_binds_tenant_schema(self) -> None:
        config = SimpleNamespace(
            driver=DRIVER_ENTERPRISE, pg_dsn="postgresql://fake", bucket="bucket"
        )
        executed: list[Any] = []
        fake = SimpleNamespace(
            execute=lambda sql, params=(): executed.append(sql),
            commit=lambda: None,
            rollback=lambda: None,
            close=lambda: None,
        )
        with patch.object(EnterpriseConnection, "from_config", return_value=config):
            with patch("psycopg.connect", return_value=fake):
                conn = bridge.EnterpriseSQLiteConnection("tenant-a", readonly=True)
        self.assertEqual(
            executed,
            [
                "SET search_path = gw_53c8b79063d7",
                "SET default_transaction_read_only = on",
            ],
        )
        conn.close()

    def test_transaction_control_uses_real_savepoints(self) -> None:
        conn, executed = self._fake_connection()
        conn.execute("BEGIN IMMEDIATE")
        self.assertFalse(conn.in_transaction)
        conn.execute("SAVEPOINT sp1")
        conn.execute("ROLLBACK TO SAVEPOINT sp1")
        conn.execute("RELEASE SAVEPOINT sp1")
        conn.execute("COMMIT")
        sqls = [item[0] for item in executed]
        self.assertIn(
            "SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':write'))", sqls
        )
        self.assertIn("SAVEPOINT sp1", sqls)
        self.assertIn("ROLLBACK TO SAVEPOINT sp1", sqls)
        self.assertIn("RELEASE SAVEPOINT sp1", sqls)


if __name__ == "__main__":
    unittest.main()
