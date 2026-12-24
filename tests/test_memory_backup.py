"""Tests for shared SQLite backup helpers."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_gateway.services.memory import backup


class MemoryBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        connection = sqlite3.connect(self.db)
        connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO sample (value) VALUES ('kept')")
        connection.commit()
        connection.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_backup_database_creates_unique_files(self) -> None:
        first = backup.backup_database(self.db, "pre-test", stamp_format="%Y%m%d%H%M%S")
        second = backup.backup_database(
            self.db, "pre-test", stamp_format="%Y%m%d%H%M%S"
        )
        self.assertNotEqual(first, second)
        for path in (first, second):
            self.assertTrue(Path(path).is_file())
            connection = sqlite3.connect(path)
            try:
                row = connection.execute("SELECT value FROM sample").fetchone()
            finally:
                connection.close()
            self.assertEqual(row[0], "kept")

    def test_once_skips_existing_prefix(self) -> None:
        connection = sqlite3.connect(self.db)
        try:
            first = backup.backup_via_connection(
                connection, self.db, "pre-v9", once=True
            )
            second = backup.backup_via_connection(
                connection, self.db, "pre-v9", once=True
            )
        finally:
            connection.close()
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_missing_database_is_not_created(self) -> None:
        missing = os.path.join(self._tmp.name, "missing.sqlite")
        with self.assertRaises(RuntimeError):
            backup.backup_database(missing, "pre-test")
        self.assertFalse(Path(missing).exists())

    def test_full_name_uses_source_name_and_respects_once(self) -> None:
        path = backup.backup_database(self.db, "bak", timeout=10.0, full_name=True)
        self.assertTrue(Path(path).name.startswith("graph.sqlite.bak-"))
        self.assertFalse(path.endswith(".sqlite"))
        connection = sqlite3.connect(self.db)
        try:
            first = backup.backup_via_connection(
                connection, self.db, "pre-wide", once=True, full_name=True
            )
            second = backup.backup_via_connection(
                connection, self.db, "pre-wide", once=True, full_name=True
            )
        finally:
            connection.close()
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_backup_dir_receives_copy(self) -> None:
        out = os.path.join(self._tmp.name, "backups")
        path = backup.backup_database(self.db, "pre-dir", backup_dir=out)
        self.assertEqual(Path(path).parent, Path(out))
        self.assertTrue(Path(path).is_file())

    def test_upgrade_backups_run_once_per_version(self) -> None:
        connection = sqlite3.connect(self.db)
        try:
            backup.backup_before_upgrade(connection, self.db, 4)
            first = sorted(os.listdir(self._tmp.name))
            backup.backup_before_upgrade(connection, self.db, 4)
            second = sorted(os.listdir(self._tmp.name))
        finally:
            connection.close()
        self.assertEqual(first, second)
        for version in range(5, 12):
            self.assertTrue(any(f".pre-v{version}-" in name for name in first), version)
        self.assertFalse(any(".pre-v4-" in name for name in first))


if __name__ == "__main__":
    unittest.main()
