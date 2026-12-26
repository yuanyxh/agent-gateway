"""Tests for memory schema v12 scope columns and default-scope backfill."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.principal import personal_scope_id, tenant_public_scope_id
from agent_gateway.core.storage import MEMORY_SCHEMA_VERSION
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import backup, scope_store, store


class SchemaV12MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "memory_graph.sqlite"
        self.context = TenantContext("local", "alice", self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_new_database_has_scope_tables_and_version(self) -> None:
        with store.connect(str(self.db_path)) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            tables = store.table_names(connection)
            self.assertGreaterEqual(version, MEMORY_SCHEMA_VERSION)
            self.assertIn("scopes", tables)
            self.assertIn("networks", tables)
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(memory_nodes)")
            }
            self.assertIn("owner_scope_id", columns)
            self.assertIn("visibility_scope_id", columns)
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id) VALUES "
                "('e1','Same','person','[]','{}','t','t','personal:a')"
            )
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id) VALUES "
                "('e2','Same','person','[]','{}','t','t','personal:b')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at, scope_id) VALUES "
                    "('e3','Same','person','[]','{}','t','t','personal:a')"
                )
            connection.execute(
                "INSERT INTO anchors (entity_id, scope, scope_id, created_at, "
                "updated_at) VALUES ('e1','','personal:a','t','t')"
            )
            connection.execute(
                "INSERT INTO anchors (entity_id, scope, scope_id, created_at, "
                "updated_at) VALUES ('e1','','personal:b','t','t')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO anchors (entity_id, scope, scope_id, created_at, "
                    "updated_at) VALUES ('e1','','personal:a','t','t')"
                )

    def test_backup_failure_aborts_before_schema_changes(self) -> None:
        raw = sqlite3.connect(str(self.db_path))
        raw.execute(
            "CREATE TABLE memory_nodes (node_id TEXT PRIMARY KEY, layer TEXT, "
            "type TEXT, status TEXT, content_hash TEXT, title TEXT, source_file TEXT, "
            "created_at TEXT, updated_at TEXT, metadata TEXT)"
        )
        raw.execute("PRAGMA user_version=11")
        raw.commit()
        raw.close()
        with mock.patch.object(
            backup,
            "backup_via_connection",
            side_effect=sqlite3.OperationalError("disk full"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                with store.connect(str(self.db_path)):
                    pass
        raw = sqlite3.connect(str(self.db_path))
        try:
            columns = {row[1] for row in raw.execute("PRAGMA table_info(memory_nodes)")}
            self.assertNotIn("owner_scope_id", columns)
            self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 11)
        finally:
            raw.close()

    def test_v11_rows_get_default_personal_scope_and_scopes_rows(self) -> None:
        with store.connect(str(self.db_path)):
            pass
        raw = sqlite3.connect(str(self.db_path))
        raw.execute("DELETE FROM scopes")
        raw.execute(
            "INSERT INTO memory_nodes (node_id, layer, type, status, content_hash, "
            "title, source_file, created_at, updated_at, metadata, owner_scope_id, "
            "visibility_scope_id) VALUES ('n1','hot','memory','active','h','t','f',"
            "'2026-01-01','2026-01-01','{}','','')"
        )
        raw.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, created_at, "
            "updated_at, scope_id) VALUES ('e1','Alice','person','[]','{}',"
            "'2026-01-01','2026-01-01','')"
        )
        raw.execute(
            "INSERT INTO anchors (entity_id, kind, scope, priority, status, protected, "
            "implicit, role, use_count, created_at, updated_at, metadata, scope_id) "
            "VALUES ('e1','','','5','active',0,0,'',0,'2026-01-01','2026-01-01','{}','')"
        )
        raw.execute(
            "INSERT INTO memory_edges (from_id, to_id, type, predicate, created_at, "
            "scope_id, cross_scope) VALUES ('n1','n1','episode','','2026-01-01','',0)"
        )
        raw.execute(
            "INSERT INTO anchor_summaries (anchor_id, lang, updated_at, scope_id) "
            "VALUES ('e1','zh-Hans','2026-01-01','')"
        )
        raw.execute("PRAGMA user_version=11")
        raw.commit()
        raw.close()

        with bind_tenant_context(self.context):
            with store.connect(str(self.db_path)) as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(version, MEMORY_SCHEMA_VERSION)
                personal = personal_scope_id("local", "alice")
                node = connection.execute(
                    "SELECT owner_scope_id, visibility_scope_id FROM memory_nodes "
                    "WHERE node_id='n1'"
                ).fetchone()
                self.assertEqual(tuple(node), (personal, personal))
                entity = connection.execute(
                    "SELECT scope_id FROM entities WHERE entity_id='e1'"
                ).fetchone()
                self.assertEqual(entity[0], personal)
                anchor = connection.execute(
                    "SELECT scope_id FROM anchors WHERE entity_id='e1'"
                ).fetchone()
                self.assertEqual(anchor[0], personal)
                edge = connection.execute(
                    "SELECT scope_id FROM memory_edges"
                ).fetchone()
                self.assertEqual(edge[0], personal)
                summary = connection.execute(
                    "SELECT scope_id FROM anchor_summaries"
                ).fetchone()
                self.assertEqual(summary[0], personal)
                scopes = {
                    row[0] for row in connection.execute("SELECT scope_id FROM scopes")
                }
                self.assertIn("tenant:local", scopes)
                self.assertIn(tenant_public_scope_id("local"), scopes)
                self.assertIn(personal, scopes)
                self.assertEqual(scope_store.scope_backfill_status(connection), {})
        backups = list(Path(self.tmp.name).glob("*pre-v12*"))
        self.assertTrue(backups, "expected a pre-v12 backup file")

    def test_cursor_resume_and_idempotency(self) -> None:
        with store.connect(str(self.db_path)):
            pass
        raw = sqlite3.connect(str(self.db_path))
        raw.execute(
            "INSERT INTO memory_nodes (node_id, layer, type, status, content_hash, "
            "title, source_file, created_at, updated_at, metadata, owner_scope_id, "
            "visibility_scope_id) VALUES ('n1','hot','memory','active','h','t','f',"
            "'2026-01-01','2026-01-01','{}','','')"
        )
        raw.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, created_at, "
            "updated_at, scope_id) VALUES ('e1','Alice','person','[]','{}',"
            "'2026-01-01','2026-01-01','')"
        )
        raw.commit()
        raw.close()
        with store.connect(str(self.db_path)) as connection:
            first = scope_store.migrate_scope_v12(connection, "local", "alice", limit=1)
            self.assertTrue(first["truncated"])
            self.assertIsInstance(first["next_cursor"], str)
            cursor = str(first["next_cursor"])
            total = int(first["updated"])
            for _ in range(10):
                result = scope_store.migrate_scope_v12(
                    connection, "local", "alice", limit=1, cursor=cursor
                )
                total += int(result["updated"])
                if not result["truncated"]:
                    break
                cursor = str(result["next_cursor"])
            self.assertFalse(result["truncated"])
            self.assertEqual(total, 2)
            self.assertEqual(scope_store.scope_backfill_status(connection), {})
            rerun = scope_store.migrate_scope_v12(connection, "local", "alice")
            self.assertEqual(int(rerun["updated"]), 0)
            self.assertFalse(rerun["truncated"])

    def test_large_backfill_uses_bounded_chunks_and_resumes(self) -> None:
        with store.connect(str(self.db_path)):
            pass
        raw = sqlite3.connect(str(self.db_path))
        raw.executemany(
            "INSERT INTO memory_nodes (node_id, layer, type, status, content_hash, "
            "title, source_file, created_at, updated_at, metadata, owner_scope_id, "
            "visibility_scope_id) VALUES (?, 'hot','memory','active','h','t','f',"
            "'2026-01-01','2026-01-01','{}','','')",
            [(f"n{i:04d}",) for i in range(502)],
        )
        raw.commit()
        raw.close()
        with store.connect(str(self.db_path)) as connection:
            first = scope_store.migrate_scope_v12(
                connection, "local", "alice", limit=500
            )
            self.assertEqual(int(first["updated"]), 500)
            self.assertTrue(first["truncated"])
            self.assertEqual(first["next_cursor"], "memory_nodes:n0499")
            resumed = scope_store.migrate_scope_v12(
                connection,
                "local",
                "alice",
                limit=500,
                cursor=str(first["next_cursor"]),
            )
            self.assertEqual(int(resumed["updated"]), 2)
            self.assertFalse(resumed["truncated"])
            self.assertEqual(scope_store.scope_backfill_status(connection), {})
            connection.execute(
                "UPDATE memory_nodes SET owner_scope_id = '', visibility_scope_id = ''"
            )
            full = scope_store.migrate_scope_v12(
                connection, "local", "alice", limit=1000
            )
            self.assertEqual(int(full["updated"]), 502)
            self.assertFalse(full["truncated"])

    def test_cli_dry_run_apply_backup_and_idempotency(self) -> None:
        raw = sqlite3.connect(str(self.db_path))
        raw.execute(
            "CREATE TABLE memory_nodes (node_id TEXT PRIMARY KEY, layer TEXT, "
            "type TEXT, status TEXT, content_hash TEXT, title TEXT, source_file TEXT, "
            "created_at TEXT, updated_at TEXT, metadata TEXT)"
        )
        raw.execute(
            "INSERT INTO memory_nodes (node_id, layer, type, status, content_hash, "
            "title, source_file, created_at, updated_at, metadata) VALUES "
            "('n1','hot','memory','active','h','t','f','t','t','{}')"
        )
        raw.execute("PRAGMA user_version=11")
        raw.commit()
        raw.close()
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(root / "src")
        script = str(root / "scripts" / "migrate_memory_scope.py")
        base = [
            sys.executable,
            script,
            "--db",
            str(self.db_path),
            "--tenant-id",
            "local",
            "--user-id",
            "alice",
        ]
        dry = subprocess.run(
            [*base, "--dry-run"], capture_output=True, text=True, env=env, check=False
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_payload = json.loads(dry.stdout)
        self.assertTrue(dry_payload["ok"])
        self.assertTrue(dry_payload["needs_upgrade"])
        applied = subprocess.run(
            [*base, "--apply"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        payload = json.loads(applied.stdout)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["dry_run"])
        backup = Path(payload["backup"])
        self.assertTrue(backup.is_file())
        self.assertIn("memory_graph.pre-scope-", backup.name)
        check = sqlite3.connect(str(self.db_path))
        try:
            columns = {
                row[1] for row in check.execute("PRAGMA table_info(memory_nodes)")
            }
            self.assertIn("owner_scope_id", columns)
            self.assertEqual(
                check.execute("PRAGMA user_version").fetchone()[0],
                MEMORY_SCHEMA_VERSION,
            )
            scopes = {row[0] for row in check.execute("SELECT scope_id FROM scopes")}
        finally:
            check.close()
        self.assertIn(personal_scope_id("local", "alice"), scopes)
        again = subprocess.run(
            [*base, "--apply"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["updated"], 0)


if __name__ == "__main__":
    unittest.main()
