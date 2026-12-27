"""Tests for memory schema migration and alias backfill."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_gateway.services.memory import entities, store


def _v4_db(path: str) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE entities (
          entity_id TEXT PRIMARY KEY,
          name TEXT NOT NULL UNIQUE,
          type TEXT,
          aliases TEXT,
          metadata TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE entity_mentions (
          entity_id TEXT NOT NULL,
          memory_id TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'mention',
          confidence REAL DEFAULT 1.0,
          created_at TEXT NOT NULL,
          PRIMARY KEY (entity_id, memory_id, role)
        );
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
        PRAGMA user_version=4;
        """
    )
    now = "2026-12-01T00:00:00"
    rows = [
        (entities.entity_id("青禾"), "青禾", "place", '["Qinghe"]', "{}", now, now),
        (entities.entity_id("坏别名"), "坏别名", "concept", "not-json", "{}", now, now),
    ]
    connection.executemany("INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    connection.commit()
    connection.close()


class AnchorMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "memory_graph.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_new_database_has_v5_tables_and_columns(self) -> None:
        with store.connect(self.db):
            pass
        connection = sqlite3.connect(self.db)
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        columns = {row[1] for row in connection.execute("PRAGMA table_info(anchors)")}
        connection.close()
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertIn("anchors", tables)
        self.assertIn("entity_aliases", tables)
        for name in (
            "implicit",
            "embedding",
            "embedding_model",
            "scope_id",
            "owner_user_id",
        ):
            self.assertIn(name, columns)

    def test_v4_upgrade_backups_and_backfills_aliases(self) -> None:
        _v4_db(self.db)
        with store.connect(self.db) as connection:
            count = connection.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            alias_rows = connection.execute(
                "SELECT alias_key, alias, entity_id FROM entity_aliases "
                "ORDER BY alias_key"
            ).fetchall()
        backups = list(Path(self._tmp.name).glob("memory_graph.pre-v5-*.sqlite"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(count, 2)
        self.assertEqual(
            {(row[0], row[1]) for row in alias_rows},
            {("青禾", "青禾"), ("qinghe", "Qinghe"), ("坏别名", "坏别名")},
        )
        with store.connect(self.db) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            again = connection.execute(
                "SELECT COUNT(*) FROM entity_aliases"
            ).fetchone()[0]
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertEqual(again, 3)
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("memory_graph.pre-v5-*.sqlite"))), 1
        )

    def test_backfill_reports_only_new_rows(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at) VALUES (?, ?, '', '[]', '{}', 't', 't')",
                (entities.entity_id("Alice"), "Alice"),
            )
            first = store.backfill_aliases_v5(connection)
            second = store.backfill_aliases_v5(connection)
        self.assertEqual(first, 1)
        self.assertEqual(second, 0)

    def test_v4_upgrade_then_direct_store_facts_after_commit(self) -> None:
        _v4_db(self.db)
        parsed = {
            "m1": {
                "entities": [{"name": "青禾"}],
                "facts": [
                    {
                        "subject": "青禾",
                        "predicate": "label",
                        "object": "Qinghe",
                    }
                ],
            }
        }
        counts = entities.store_facts(parsed, db_path=self.db)
        self.assertEqual(counts["inserted"], 1)
        with store.connect(self.db) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            aliases = connection.execute(
                "SELECT COUNT(*) FROM entity_aliases"
            ).fetchone()[0]
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertGreaterEqual(aliases, 3)


if __name__ == "__main__":
    unittest.main()
