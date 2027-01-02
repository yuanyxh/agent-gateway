"""Durable SQLite open: corruption recovery must never trash a locked valid DB."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from agent_gateway.core import db


class DurableConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.sqlite"
        self.trash = self.root / "trash"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_corrupt_file_is_archived_and_recreated(self) -> None:
        self.db_path.write_bytes(b"this is not a sqlite database")
        with db.durable_connection(
            str(self.db_path),
            tenant_id="t1",
            schema="CREATE TABLE IF NOT EXISTS items (id INTEGER);",
            trash_root=self.trash,
        ) as connection:
            connection.execute("INSERT INTO items (id) VALUES (1)")
        trashed = list(self.trash.iterdir())
        self.assertEqual(len(trashed), 1)
        self.assertIn("t1.corrupt", trashed[0].name)
        with sqlite3.connect(self.db_path) as check:
            rows = check.execute("SELECT id FROM items").fetchall()
        self.assertEqual(rows, [(1,)])

    def test_locked_database_raises_without_archiving(self) -> None:
        schema = "CREATE TABLE IF NOT EXISTS items (id INTEGER);"
        with db.durable_connection(
            str(self.db_path), tenant_id="t1", schema=schema, trash_root=self.trash
        ) as connection:
            connection.execute("INSERT INTO items (id) VALUES (7)")
        blocker = sqlite3.connect(str(self.db_path), timeout=0)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            with (
                mock.patch.object(db, "DURABLE_BUSY_TIMEOUT_MS", 20),
                mock.patch("time.sleep"),
            ):
                with self.assertRaises(sqlite3.OperationalError):
                    with db.durable_connection(
                        str(self.db_path),
                        tenant_id="t1",
                        schema="CREATE TABLE IF NOT EXISTS other (id INTEGER);",
                        trash_root=self.trash,
                        timeout=0.01,
                    ):
                        pass
            self.assertTrue(self.db_path.exists())
            self.assertFalse(self.trash.exists())
        finally:
            blocker.rollback()
            blocker.close()
        with sqlite3.connect(self.db_path) as check:
            rows = check.execute("SELECT id FROM items").fetchall()
        self.assertEqual(rows, [(7,)])

    def _statements_on_connect(self) -> list[str]:
        statements: list[str] = []
        real_connect = sqlite3.connect

        def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn = cast(sqlite3.Connection, real_connect(*args, **kwargs))
            conn.set_trace_callback(statements.append)
            return conn

        with mock.patch.object(sqlite3, "connect", traced):
            conn = db.durable_connect(str(self.db_path), tenant_id="t1", timeout=1.0)
            conn.close()
        return statements

    def test_wal_database_skips_repeated_journal_mode_switch(self) -> None:
        with sqlite3.connect(self.db_path) as setup:
            self.assertEqual(
                str(setup.execute("PRAGMA journal_mode=WAL").fetchone()[0]), "wal"
            )
            setup.execute("CREATE TABLE items (id INTEGER)")
        statements = self._statements_on_connect()
        self.assertNotIn("PRAGMA journal_mode=WAL", statements)
        self.assertIn("PRAGMA journal_mode", statements)

    def test_non_wal_database_switches_once(self) -> None:
        with sqlite3.connect(self.db_path) as setup:
            setup.execute("CREATE TABLE items (id INTEGER)")
        statements = self._statements_on_connect()
        self.assertEqual(statements.count("PRAGMA journal_mode=WAL"), 1)


if __name__ == "__main__":
    unittest.main()
