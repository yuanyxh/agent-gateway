"""Schema v6: fact columns, partial index, entity_merges and v5 migration."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_gateway.services.memory import store

V5_EDGE_TABLE = """
CREATE TABLE memory_edges (
  edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
  from_id TEXT NOT NULL,
  to_id TEXT NOT NULL,
  type TEXT NOT NULL,
  predicate TEXT NOT NULL DEFAULT '',
  weight REAL DEFAULT 1.0,
  created_at TEXT NOT NULL,
  metadata TEXT,
  valid_from TEXT,
  valid_to TEXT,
  supports INTEGER DEFAULT 1,
  contradicts INTEGER DEFAULT 0,
  UNIQUE(from_id, to_id, type, predicate)
);
"""


def _columns(
    connection: sqlite3.Connection, table: str
) -> dict[str, tuple[object, object, object]]:
    return {
        row[1]: (row[2], row[3], row[4])
        for row in connection.execute(f"PRAGMA table_info({table})")
    }


class SchemaV6Test(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_v5_db(self) -> None:
        connection = sqlite3.connect(self.db)
        connection.executescript(V5_EDGE_TABLE)
        connection.execute(
            "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
            "created_at, metadata, valid_from, supports, contradicts) "
            "VALUES ('u', 'v', 'fact', '拥有', 1.0, 't', '{}', 't', 1, 0)"
        )
        connection.execute("PRAGMA user_version=5")
        connection.commit()
        connection.close()

    def test_new_db_has_v6_schema(self) -> None:
        with store.connect(self.db) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            columns = _columns(connection, "memory_edges")
            tables = store.table_names(connection)
            index_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='idx_edges_fact_profile'"
            ).fetchone()
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertEqual(columns["category"][2], "'other'")
        self.assertEqual(columns["slot"][2], "''")
        self.assertEqual(columns["polarity"][2], "''")
        self.assertIn("confidence", columns)
        self.assertIn("anchor_worthy", columns)
        self.assertIn("anchor_reason", columns)
        self.assertIn("functional", columns)
        self.assertIn("entity_merges", tables)
        self.assertIsNotNone(index_sql)
        self.assertIn("WHERE type='fact'", index_sql[0])

    def test_v5_upgrade_backs_up_and_fills_defaults(self) -> None:
        self._make_v5_db()
        with store.connect(self.db) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            row = connection.execute(
                "SELECT category, slot, polarity, confidence FROM memory_edges"
            ).fetchone()
            columns = _columns(connection, "memory_edges")
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertEqual(row, ("other", "", "", None))
        self.assertIn("category", columns)
        backups = list(Path(self._tmp.name).glob("graph.pre-v6-*.sqlite"))
        self.assertEqual(len(backups), 1)
        with store.connect(self.db):
            pass
        backups = list(Path(self._tmp.name).glob("graph.pre-v6-*.sqlite"))
        self.assertEqual(len(backups), 1)

    def test_old_column_insert_uses_defaults(self) -> None:
        self._make_v5_db()
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                "weight, created_at) VALUES ('旧版本', '对象', 'fact', '拥有', 1.0, 't')"
            )
            connection.commit()
            row = connection.execute(
                "SELECT category, slot, polarity, confidence FROM memory_edges "
                "WHERE from_id='旧版本'"
            ).fetchone()
        self.assertEqual(row, ("other", "", "", None))

    def test_readonly_connection_sees_uncheckpointed_wal_rows(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, "
                "content_hash, title, source_file, created_at, updated_at, metadata) "
                "VALUES ('wal1', 'hot', '', 'active', 'h', 't', '', 't', 't', '{}')"
            )
            connection.commit()
            with store.readonly_connect(self.db) as reader:
                count = reader.execute(
                    "SELECT COUNT(*) FROM memory_nodes WHERE node_id='wal1'"
                ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_readonly_connect_migrates_old_or_missing_database(self) -> None:
        missing = os.path.join(self._tmp.name, "missing.sqlite")
        with store.connect(missing, readonly=True) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(version, store.SCHEMA_VERSION)
            self.assertIsNotNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='memory_nodes'"
                ).fetchone()
            )
        self._make_v5_db()
        with store.connect(self.db, readonly=True) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(version, store.SCHEMA_VERSION)
            self.assertIsNotNone(
                connection.execute("SELECT 1 FROM memory_edges").fetchone()
            )


if __name__ == "__main__":
    unittest.main()
