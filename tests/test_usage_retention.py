"""Usage databases drop rows past their retention window on init."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from agent_gateway.services.proxy import usage_db


class UsageRetentionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="usage-retention-")
        self.usage = os.path.join(self.tmp, "token_usage.sqlite")
        self.tool = os.path.join(self.tmp, "tool_output.sqlite")
        self.patches = [mock.patch.dict(os.environ, {"GATEWAY_HOME": self.tmp})]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_api_usage_drops_rows_older_than_90_days(self) -> None:
        usage_db.init_db()
        expired = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
        recent = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(self.usage)
        conn.execute("INSERT INTO api_usage(timestamp) VALUES (?)", (expired,))
        conn.execute("INSERT INTO api_usage(timestamp) VALUES (?)", (recent,))
        conn.commit()
        conn.close()

        usage_db.init_db()

        conn = sqlite3.connect(self.usage)
        stamps = [row[0] for row in conn.execute("SELECT timestamp FROM api_usage")]
        conn.close()
        self.assertEqual(stamps, [recent])

    def test_api_usage_budget_truncation_preserves_unarchived_rows(self) -> None:
        from agent_gateway.core.tenant import TenantContext
        from agent_gateway.services.archive.retention import ArchiveManager

        ctx = TenantContext("local", "", self.tmp)
        usage_db.init_db(ctx)
        expired = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
        with sqlite3.connect(self.usage) as conn:
            conn.executemany(
                "INSERT INTO api_usage(timestamp) VALUES (?)", [(expired,)] * 20
            )
        with mock.patch(
            "agent_gateway.services.archive.retention.config.archive_max_rows",
            return_value=5,
        ):
            usage_db.init_db(ctx)
        with sqlite3.connect(self.usage) as conn:
            remaining = conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0]
        ledger = ArchiveManager(ctx)._load_ledger()
        archived = sum(int(e.get("rows", 0)) for e in ledger["entries"])
        self.assertEqual(archived, 5)
        self.assertEqual(remaining, 15)

    def test_api_usage_migration_adds_requested_model(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.execute(
            """
            CREATE TABLE api_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                model TEXT,
                stop_reason TEXT,
                request_level TEXT,
                route_tier TEXT,
                route_reason TEXT,
                profile_hash TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO api_usage(timestamp, model, profile_hash) VALUES (?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), "m", "legacy"),
        )
        conn.commit()
        conn.close()

        usage_db.init_db()

        conn = sqlite3.connect(self.usage)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(api_usage)")]
        conn.execute(
            "UPDATE api_usage SET requested_model = ? WHERE model = ?",
            ("alias/m", "m"),
        )
        row = conn.execute("SELECT model, requested_model FROM api_usage").fetchone()
        conn.close()
        self.assertIn("requested_model", columns)
        self.assertEqual(row, ("m", "alias/m"))

    def test_tool_output_drops_rows_older_than_5_days(self) -> None:
        usage_db.init_tool_output_db()
        expired = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        recent = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(self.tool)
        conn.execute("INSERT INTO tool_output_log(timestamp) VALUES (?)", (expired,))
        conn.execute("INSERT INTO tool_output_log(timestamp) VALUES (?)", (recent,))
        conn.commit()
        conn.close()

        usage_db.init_tool_output_db()

        conn = sqlite3.connect(self.tool)
        stamps = [
            row[0] for row in conn.execute("SELECT timestamp FROM tool_output_log")
        ]
        conn.close()
        self.assertEqual(stamps, [recent])


if __name__ == "__main__":
    unittest.main()
