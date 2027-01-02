"""Tests for verified tar.gz archiving and restore."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.archive.retention import ArchiveManager, ArchiveSpec
from scripts.restore_archive import main as restore_main


class ArchiveRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("local", "", str(self.root))
        self.manager = ArchiveManager(self.ctx)
        self.spec = ArchiveSpec(
            name="api_usage", kind="rows", source="token_usage.sqlite"
        )
        self.db = self.root / "token_usage.sqlite"
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "CREATE TABLE api_usage (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)"
            )
            conn.executemany(
                "INSERT INTO api_usage VALUES (?, ?, ?)",
                [(i, "2020-01-01T00:00:00+00:00", "m") for i in range(1, 8)],
            )
            conn.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_archive_rows_verifies_before_deleting_and_resumes_by_cursor(self) -> None:
        with mock.patch(
            "agent_gateway.services.archive.retention.config.archive_max_rows",
            return_value=3,
        ):
            with sqlite3.connect(self.db) as conn:
                res = self.manager.archive_rows(
                    self.spec,
                    conn,
                    "SELECT * FROM api_usage WHERE timestamp < '2021-01-01' AND id > ? ORDER BY id LIMIT ?",
                    "DELETE FROM api_usage WHERE timestamp < '2021-01-01' AND id > ? AND id <= ?",
                )
                self.assertEqual(res["archived"], 3)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0], 4
                )
                res2 = self.manager.archive_rows(
                    self.spec,
                    conn,
                    "SELECT * FROM api_usage WHERE timestamp < '2021-01-01' AND id > ? ORDER BY id LIMIT ?",
                    "DELETE FROM api_usage WHERE timestamp < '2021-01-01' AND id > ? AND id <= ?",
                )
                self.assertEqual(res2["archived"], 3)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0], 1
                )
        archives = list((self.root / "archives").rglob("*.tar.gz"))
        self.assertEqual(len(archives), 2)
        ledger = self.manager._load_ledger()
        self.assertEqual(ledger["cursors"]["api_usage:"], 6)
        self.assertTrue(all(entry["sha256"] for entry in ledger["entries"]))

    def test_verify_failure_keeps_source_rows(self) -> None:
        with mock.patch.object(self.manager, "_write_archive", return_value=(None, "")):
            with sqlite3.connect(self.db) as conn:
                res = self.manager.archive_rows(
                    self.spec,
                    conn,
                    "SELECT * FROM api_usage WHERE id > ? ORDER BY id LIMIT ?",
                    "DELETE FROM api_usage WHERE id > ? AND id <= ?",
                )
                self.assertEqual(res["error"], "archive_verify_failed")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0], 7
                )

    def test_archive_file_and_prune_to_trash(self) -> None:
        source = self.root / "old.jsonl"
        source.write_text('{"msg":"x"}\n', encoding="utf-8")
        file_spec = ArchiveSpec(
            name="pipeline_error_log", kind="file", source=str(source)
        )
        with mock.patch(
            "agent_gateway.services.archive.retention.trash_dir",
            return_value=self.root / "trash",
        ):
            res = self.manager.archive_file(file_spec, source)
            self.assertEqual(res["archived"], 1)
            self.assertFalse(source.exists())
            ledger = self.manager._load_ledger()
            ledger["entries"][0]["created_at"] = "2000-01-01T00:00:00+00:00"
            self.manager._save_ledger(ledger)
            pruned = self.manager.prune_archives()
            self.assertEqual(pruned["moved_to_trash"], 1)
            self.assertEqual(len(list((self.root / "trash").glob("*.tar.gz"))), 1)

    def test_ledger_is_written_before_source_delete(self) -> None:
        with mock.patch.object(
            self.manager, "_save_ledger", side_effect=OSError("disk full")
        ):
            with sqlite3.connect(self.db) as conn:
                with self.assertRaises(OSError):
                    self.manager.archive_rows(
                        self.spec,
                        conn,
                        "SELECT * FROM api_usage WHERE id > ? ORDER BY id LIMIT ?",
                        "DELETE FROM api_usage WHERE id > ? AND id <= ?",
                    )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0], 7
                )

    def test_concurrent_archive_batch_updates_ledger(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        def run(index: int) -> None:
            self.manager.archive_batch(
                self.spec, [{"id": index, "timestamp": "2020-01-01"}]
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(run, range(8)))
        ledger = self.manager._load_ledger()
        self.assertEqual(len(ledger["entries"]), 8)

    def test_restore_whitelist_matches_real_table_columns(self) -> None:
        from scripts.restore_archive import ALLOWED_TABLES
        from agent_gateway.services.memory.sync_store import SyncStore
        from agent_gateway.services.proxy.usage_constants import (
            db_path,
            tool_output_db_path,
        )
        from agent_gateway.services.proxy.usage_db import init_db, init_tool_output_db
        from agent_gateway.services.quality.store import QualityStore

        ctx = TenantContext("local", "", str(self.root / "real"))
        init_db(ctx)
        init_tool_output_db(ctx)
        qs = QualityStore(str(self.root / "real" / "quality.sqlite"))
        qs._connect()
        with SyncStore(ctx)._connection():
            pass
        paths = [
            db_path(ctx),
            tool_output_db_path(ctx),
            qs.db_path,
            str(SyncStore(ctx).path),
        ]
        found: dict[str, frozenset[str]] = {}
        for path in paths:
            with sqlite3.connect(path) as conn:
                for (table,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall():
                    if table in ALLOWED_TABLES:
                        found[table] = frozenset(
                            row[1]
                            for row in conn.execute(f"PRAGMA table_info({table})")
                        )
        self.assertEqual(found, ALLOWED_TABLES)

    def test_restore_dry_run_and_whitelist(self) -> None:
        with sqlite3.connect(self.db) as conn:
            self.manager.archive_rows(
                self.spec,
                conn,
                "SELECT * FROM api_usage WHERE id > ? ORDER BY id LIMIT ?",
                "DELETE FROM api_usage WHERE id > ? AND id <= ?",
            )
        archive = next((self.root / "archives").rglob("*.tar.gz"))
        self.assertEqual(restore_main(["--archive", str(archive)]), 0)
        missing = self.root / "nonexistent.tar.gz"
        self.assertEqual(restore_main(["--archive", str(missing)]), 1)
        self.assertEqual(
            restore_main(
                [
                    "--archive",
                    str(archive),
                    "--apply",
                    "--db",
                    str(self.db),
                    "--table",
                    "secret_table",
                ]
            ),
            2,
        )
        self.assertEqual(
            restore_main(["--archive", str(archive), "--apply", "--db", str(self.db)]),
            0,
        )
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0], 7
            )


if __name__ == "__main__":
    unittest.main()
