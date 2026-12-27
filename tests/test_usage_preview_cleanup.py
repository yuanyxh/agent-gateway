"""Preview caps, stop_reason trimming, legacy table drop and usage cleanup."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.proxy import (
    usage_constants,
    usage_db,
    usage_extract,
    usage_record,
)


class PreviewCapsAndStopReasonTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.ctx = TenantContext("local", "u1", self.root)
        self.usage_path = os.path.join(self.root, "token_usage.sqlite")

    def test_input_preview_total_cap_appends_ellipsis(self) -> None:
        messages = [
            {"role": "user", "content": chr(ord("a") + i) * 400} for i in range(8)
        ]
        ctx = usage_extract.extract_request_context(
            {"messages": messages}, context=self.ctx
        )
        preview = ctx["input_preview"]
        self.assertEqual(len(preview), usage_constants.INPUT_PREVIEW_MAX_CHARS)
        self.assertTrue(preview.endswith(usage_constants.PREVIEW_TRUNCATION_ELLIPSIS))
        self.assertTrue(preview.startswith("a" * 200))

    def test_actual_user_input_total_cap_and_per_message_cap(self) -> None:
        messages = [
            {"role": "user", "content": chr(ord("x") + i) * 900} for i in range(5)
        ]
        ctx = usage_extract.extract_request_context(
            {"messages": messages}, context=self.ctx
        )
        actual = ctx["actual_user_input"]
        self.assertEqual(len(actual), usage_constants.ACTUAL_USER_INPUT_MAX_CHARS)
        self.assertTrue(actual.endswith(usage_constants.PREVIEW_TRUNCATION_ELLIPSIS))
        self.assertTrue(
            actual.startswith("x" * usage_constants.ACTUAL_USER_INPUT_MESSAGE_CHARS)
        )
        self.assertIn(" | ", actual)

    def test_actual_user_input_saved_only_for_end_turn(self) -> None:
        usage_db.init_db(self.ctx)
        with mock.patch(
            "agent_gateway.services.proxy.usage_record.resolver.resolve",
            new=mock.AsyncMock(
                return_value={
                    "input_tokens": 1,
                    "output_tokens": 2,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                }
            ),
        ):
            for stop_reason in ("end_turn", "tool_use"):
                asyncio.run(
                    usage_record.record_usage(
                        {
                            "model": "m",
                            "messages": [{"role": "user", "content": "hello"}],
                        },
                        {
                            "model": "m",
                            "stop_reason": stop_reason,
                            "usage": {"input_tokens": 1, "output_tokens": 2},
                        },
                        200,
                        5,
                        context=self.ctx,
                    )
                )
        with sqlite3.connect(self.usage_path) as conn:
            rows = conn.execute(
                "SELECT stop_reason, actual_user_input, input_preview "
                "FROM api_usage ORDER BY id"
            ).fetchall()
        self.assertEqual(rows[0], ("end_turn", "hello", "hello"))
        self.assertEqual(rows[1], ("tool_use", "", "hello"))

    def test_init_db_drops_legacy_router_profile_idempotently(self) -> None:
        conn = sqlite3.connect(self.usage_path)
        conn.execute("CREATE TABLE router_profile (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO router_profile(name) VALUES ('legacy')")
        conn.commit()
        conn.close()

        usage_db.init_db(self.ctx)
        usage_db.init_db(self.ctx)

        with sqlite3.connect(self.usage_path) as conn:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='router_profile'"
            ).fetchone()
        self.assertIsNone(table)


class UsageHistoryCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.ctx = TenantContext("local", "u1", self.root)
        self.usage_path = usage_constants.db_path(self.ctx)
        usage_db.init_db(self.ctx)
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.usage_path) as conn:
            conn.executemany(
                "INSERT INTO api_usage(timestamp, stop_reason, input_preview, "
                "actual_user_input) VALUES (?, ?, ?, ?)",
                [
                    (now, "end_turn", "p" * 1500, "a" * 2500),
                    (now, "tool_use", "q" * 1200, "process-input"),
                    (now, None, "short", "null-stop"),
                    (now, "max_tokens", "ok", "max-stop"),
                    (now, "end_turn", "short", "short-input"),
                ],
            )
            conn.commit()

    def _rows(self) -> list[tuple[object, object, object, object]]:
        with sqlite3.connect(self.usage_path) as conn:
            return conn.execute(
                "SELECT stop_reason, input_preview, actual_user_input FROM api_usage "
                "ORDER BY id"
            ).fetchall()

    def test_dry_run_reports_without_modifying_rows(self) -> None:
        before = self._rows()
        report = usage_db.cleanup_api_usage_history(self.ctx, dry_run=True)
        self.assertEqual(report["scanned_rows"], 5)
        self.assertEqual(report["cleared_rows"], 3)
        self.assertEqual(report["input_preview_truncated"], 2)
        self.assertEqual(report["actual_user_input_truncated"], 1)
        self.assertFalse(report["vacuumed"])
        self.assertEqual(self._rows(), before)

    def test_apply_is_idempotent_and_vacuums(self) -> None:
        report = usage_db.cleanup_api_usage_history(self.ctx)
        self.assertEqual(report["cleared_rows"], 3)
        self.assertEqual(report["input_preview_truncated"], 2)
        self.assertEqual(report["actual_user_input_truncated"], 1)
        self.assertTrue(report["vacuumed"])
        self.assertEqual(report["freelist_after"], 0)
        ellipsis = usage_constants.PREVIEW_TRUNCATION_ELLIPSIS
        rows = self._rows()
        self.assertEqual(rows[0][1], "p" * 999 + ellipsis)
        self.assertEqual(rows[0][2], "a" * 1999 + ellipsis)
        self.assertEqual(rows[1][1], "q" * 999 + ellipsis)
        self.assertEqual(rows[1][2], "")
        self.assertEqual(rows[2], (None, "short", ""))
        self.assertEqual(rows[3], ("max_tokens", "ok", ""))
        self.assertEqual(rows[4], ("end_turn", "short", "short-input"))

        second = usage_db.cleanup_api_usage_history(self.ctx)
        self.assertEqual(second["cleared_rows"], 0)
        self.assertEqual(second["input_preview_truncated"], 0)
        self.assertEqual(second["actual_user_input_truncated"], 0)
        self.assertEqual(self._rows(), rows)

    def test_cleanup_can_skip_vacuum(self) -> None:
        report = usage_db.cleanup_api_usage_history(self.ctx, vacuum=False)
        self.assertFalse(report["vacuumed"])
        self.assertEqual(report["cleared_rows"], 3)

    def test_cleanup_missing_database_is_noop(self) -> None:
        missing = TenantContext("local", "u1", os.path.join(self.root, "missing"))
        report = usage_db.cleanup_api_usage_history(missing)
        self.assertEqual(report["scanned_rows"], 0)
        self.assertFalse(report["vacuumed"])

    def test_cleanup_cli_dry_run_outputs_json(self) -> None:
        from agent_gateway.cli import minod

        with mock.patch.dict(os.environ, {"GATEWAY_HOME": self.root}):
            with mock.patch.object(minod, "_tenant_table", return_value={}):
                code = minod.usage_command(["cleanup", "--dry-run"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
