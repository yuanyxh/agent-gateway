"""Read-only SQLite connections read WAL databases without sidecars."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_gateway.core.db import connect_readonly


class ReadonlyWALTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _make_wal_db(self, name: str = "state.sqlite") -> Path:
        path = self.root / name
        connection = sqlite3.connect(str(path))
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE items(value TEXT)")
        connection.execute("INSERT INTO items VALUES ('kept')")
        connection.commit()
        connection.close()
        return path

    def test_reads_wal_database_without_sidecar_files(self) -> None:
        path = self._make_wal_db()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        with connect_readonly(str(path)) as connection:
            rows = connection.execute("SELECT value FROM items").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("kept",)])
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(f"{path}{suffix}").exists(), suffix)

    def test_connection_is_read_only(self) -> None:
        path = self._make_wal_db()
        Path(f"{path}-wal").unlink(missing_ok=True)
        Path(f"{path}-shm").unlink(missing_ok=True)
        with connect_readonly(str(path)) as connection:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("INSERT INTO items VALUES ('changed')")

    def test_reads_uncheckpointed_wal_frames_while_writer_open(self) -> None:
        path = self._make_wal_db()
        writer = sqlite3.connect(str(path))
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO items VALUES ('pending')")
        writer.commit()
        with connect_readonly(str(path)) as connection:
            values = {
                row[0]
                for row in connection.execute("SELECT value FROM items").fetchall()
            }
        self.assertEqual(values, {"kept", "pending"})

    def test_reads_wal_without_shm_copy(self) -> None:
        source = self._make_wal_db()
        writer = sqlite3.connect(str(source))
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO items VALUES ('pending')")
        writer.commit()
        copy_dir = self.root / "copy"
        copy_dir.mkdir()
        target = copy_dir / "state.sqlite"
        shutil.copy(source, target)
        shutil.copy(f"{source}-wal", f"{target}-wal")
        with connect_readonly(str(target)) as connection:
            values = {
                row[0]
                for row in connection.execute("SELECT value FROM items").fetchall()
            }
        self.assertEqual(values, {"kept", "pending"})

    def test_missing_file_raises_file_not_found(self) -> None:
        with self.assertRaises(FileNotFoundError):
            connect_readonly(str(self.root / "missing.sqlite"))


if __name__ == "__main__":
    unittest.main()
