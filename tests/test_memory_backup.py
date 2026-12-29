"""Tests for shared SQLite backup helpers."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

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


class BackupCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _touch(self, name: str, stamp: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("backup")
        mtime = (
            datetime.strptime(stamp[:8], "%Y%m%d")
            .replace(tzinfo=timezone.utc)
            .timestamp()
        )
        os.utime(path, (mtime, mtime))

    def test_moves_program_backups_older_than_five_days(self) -> None:
        self._touch(
            "memory_graph.sqlite.pre-v13-20261220000000.sqlite", "20261220000000"
        )
        self._touch("memory_graph.sqlite.bak-repair-20261224000000", "20261224000000")
        self._touch("graph.sqlite.bak-20261220000000-shm", "20261220000000")
        self._touch(
            "memory_graph.sqlite.pre-v13-20261229000000.sqlite", "20261229000000"
        )
        self._touch("config.yaml.bak", "20261220000000")
        self._touch("graph.sqlite", "20261220000000")
        self._touch(".trash/old.sqlite.pre-v9-20261220000000.sqlite", "20261220000000")

        report = backup.cleanup_old_backups(
            [str(self.root)], now=self.now, trash_root=self.root / ".trash"
        )

        self.assertEqual(report["scanned"], 4)
        self.assertEqual(report["expired"], 3)
        self.assertEqual(report["moved"], 3)
        self.assertEqual(report["failed"], 0)
        self.assertFalse(
            (self.root / "memory_graph.sqlite.pre-v13-20261220000000.sqlite").exists()
        )
        self.assertFalse(
            (self.root / "memory_graph.sqlite.bak-repair-20261224000000").exists()
        )
        self.assertFalse((self.root / "graph.sqlite.bak-20261220000000-shm").exists())
        self.assertTrue(
            (self.root / "memory_graph.sqlite.pre-v13-20261229000000.sqlite").exists()
        )
        self.assertTrue((self.root / "config.yaml.bak").exists())
        self.assertTrue((self.root / "graph.sqlite").exists())
        self.assertTrue(
            (self.root / ".trash/old.sqlite.pre-v9-20261220000000.sqlite").exists()
        )
        trashed = list((self.root / ".trash").glob("backup-cleanup-*"))
        self.assertEqual(len(trashed), 1)
        self.assertEqual(len([p for p in trashed[0].rglob("*") if p.is_file()]), 3)

    def test_custom_retention_days(self) -> None:
        self._touch("graph.sqlite.pre-v2-20261228000000.sqlite", "20261228000000")
        report = backup.cleanup_old_backups(
            [str(self.root)], days=1, now=self.now, trash_root=self.root / ".trash"
        )
        self.assertEqual(report["moved"], 1)

    def test_microsecond_stamp_and_conflict_suffix(self) -> None:
        self._touch(
            "memory_graph.pre-centroids-20261220000000123456.sqlite", "20261220000000"
        )
        self._touch("graph.sqlite.pre-v14-20261220000000.sqlite-1", "20261220000000")
        report = backup.cleanup_old_backups(
            [str(self.root)], now=self.now, trash_root=self.root / ".trash"
        )
        self.assertEqual(report["moved"], 2)

    def test_overlapping_roots_scan_each_file_once(self) -> None:
        self._touch("data/graph.sqlite.pre-v14-20261220000000.sqlite", "20261220000000")
        report = backup.cleanup_old_backups(
            [str(self.root), str(self.root / "data")],
            now=self.now,
            trash_root=self.root / ".trash",
        )
        self.assertEqual(report["scanned"], 1)
        self.assertEqual(report["moved"], 1)
        self.assertEqual(report["failed"], 0)

    def test_failed_move_is_counted(self) -> None:
        from unittest import mock

        self._touch("graph.sqlite.pre-v2-20261220000000.sqlite", "20261220000000")
        with mock.patch("shutil.move", side_effect=OSError("denied")):
            report = backup.cleanup_old_backups(
                [str(self.root)], now=self.now, trash_root=self.root / ".trash"
            )
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["moved"], 0)

    def test_job_registration_and_cleanup_dispatch(self) -> None:
        from agent_gateway.core.tenant import TenantContext
        from agent_gateway.services.ipc import protocol
        from agent_gateway.services.ipc.server import IpcDispatcher
        from agent_gateway.services.memory import worker_rpc
        from agent_gateway.services.scheduler import jobs

        context = TenantContext("t1", "u1", str(self.root))
        self.assertIn("backup_cleanup", jobs.JOB_NAMES)
        specs = {spec.name: spec for spec in jobs.job_specs(context)}
        spec = specs["backup_cleanup"]
        self.assertEqual(spec.method, "maintenance.backup_cleanup")
        self.assertEqual(spec.params, {})
        self.assertEqual(spec.interval_s, 24 * 3600.0)
        self.assertIn("maintenance.backup_cleanup", protocol.LONG_METHOD_PREFIXES)

        root = self.root

        class _Service:
            def active(self) -> AbstractAsyncContextManager[None]:
                @asynccontextmanager
                async def _noop() -> AsyncIterator[None]:
                    yield

                return _noop()

            async def maintenance_backup_cleanup(
                self, days: int | None = None
            ) -> dict[str, int]:
                from agent_gateway.services.memory.backup import cleanup_old_backups

                return cleanup_old_backups(
                    [str(root)], days=days, trash_root=root / ".trash"
                )

        dispatcher = IpcDispatcher()
        worker_rpc.register_memory_methods(
            dispatcher,
            lambda _ctx: cast(Any, _Service()),
            lambda _ctx: {},
            lambda _ctx: {},
        )
        self.assertIn("maintenance.backup_cleanup", dispatcher.method_names())

        self._touch("graph.sqlite.pre-v2-20261220000000.sqlite", "20261220000000")
        result = asyncio.run(
            dispatcher.dispatch(
                "maintenance.backup_cleanup", context, {"days": 5}, lambda *_: None
            )
        )
        self.assertEqual(result["moved"], 1)


if __name__ == "__main__":
    unittest.main()
