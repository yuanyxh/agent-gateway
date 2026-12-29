"""Tool round-trip latency and session attribution recording."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.proxy import usage_constants, usage_db, usage_record


class ToolLatencyTests(unittest.TestCase):
    def test_session_key_matches_legacy_content_hash(self) -> None:
        import hashlib

        from agent_gateway.services.proxy.usage_extract import compute_session_key

        body = {
            "model": "m",
            "system": "S",
            "tools": [{"name": "B"}, {"name": "A"}],
            "messages": [{"role": "user", "content": "hi"}],
        }
        expected = hashlib.sha256()
        for part in ("S", "A\x01B", "hi"):
            expected.update(part.encode("utf-8"))
            expected.update(b"\x00")
        self.assertEqual(
            compute_session_key(body, context=self.ctx),
            expected.hexdigest()[:12],
        )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name) / "local"
        root.mkdir()
        self.ctx = TenantContext("local", "local-user", str(root))
        usage_db.init_db(self.ctx)
        usage_db.init_tool_output_db(self.ctx)

    def test_tool_duration_and_session_key_are_recorded(self) -> None:
        usage = {
            "input_tokens": 1,
            "output_tokens": 2,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        }
        first_body = {
            "model": "m",
            "messages": [{"role": "user", "content": "do work"}],
        }
        second_body = {
            "model": "m",
            "messages": [
                {"role": "user", "content": "do work"},
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t1", "name": "Read"}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": "ok",
                        }
                    ],
                },
            ],
        }
        with mock.patch(
            "agent_gateway.services.proxy.usage_record.resolver.resolve",
            new=mock.AsyncMock(return_value=usage),
        ):
            asyncio.run(
                usage_record.record_usage(
                    first_body,
                    {"model": "m", "stop_reason": "tool_use", "usage": {}},
                    200,
                    5,
                    context=self.ctx,
                )
            )
            with sqlite3.connect(usage_constants.db_path(self.ctx)) as conn:
                previous_ts = conn.execute(
                    "SELECT timestamp, session_key FROM api_usage"
                ).fetchone()
            self.assertTrue(previous_ts[1])
            started = datetime.fromisoformat(previous_ts[0]).timestamp() + 1.25
            asyncio.run(
                usage_record.record_usage(
                    second_body,
                    {"model": "m", "stop_reason": "tool_use", "usage": {}},
                    200,
                    5,
                    tool_outputs=[
                        {
                            "tool_name": "Read",
                            "tool_call_id": "t1",
                            "output_text": "ok",
                            "output_size": 2,
                            "output_lines": 1,
                            "is_error": 0,
                        }
                    ],
                    request_started_at=started,
                    context=self.ctx,
                )
            )
        with sqlite3.connect(usage_constants.db_path(self.ctx)) as conn:
            rows = conn.execute(
                "SELECT session_key FROM api_usage ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], rows[1][0])
        with sqlite3.connect(usage_constants.tool_output_db_path(self.ctx)) as conn:
            duration = conn.execute(
                "SELECT duration_ms FROM tool_output_log WHERE tool_call_id='t1'"
            ).fetchone()
        self.assertEqual(duration[0], 1250)

    def test_old_tool_output_db_gains_duration_column(self) -> None:
        path = usage_constants.tool_output_db_path(self.ctx)
        Path(path).unlink()
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE tool_output_log ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, api_usage_id INTEGER, "
                "timestamp TEXT NOT NULL, tool_name TEXT, tool_call_id TEXT, "
                "output_text TEXT, output_text_raw TEXT, output_size INTEGER, "
                "output_lines INTEGER, is_error INTEGER, stop_reason TEXT, "
                "model TEXT, route_tier TEXT, session_key TEXT, tenant_id TEXT, "
                "user_id TEXT)"
            )
        usage_db.init_tool_output_db(self.ctx)
        with sqlite3.connect(path) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(tool_output_log)")
            }
        self.assertIn("duration_ms", columns)

    def test_old_api_usage_db_keeps_session_index(self) -> None:
        path = usage_constants.db_path(self.ctx)
        with sqlite3.connect(path) as conn:
            conn.execute("DROP INDEX IF EXISTS idx_api_usage_session")
            conn.execute("ALTER TABLE api_usage ADD COLUMN session_id TEXT")
            conn.execute("CREATE INDEX idx_api_usage_session ON api_usage(session_id)")
            conn.commit()
        usage_db.init_db(self.ctx)
        with sqlite3.connect(path) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(api_usage)")}
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(api_usage)")}
            index_columns = {
                row[2]
                for row in conn.execute("PRAGMA index_info(idx_api_usage_session)")
            }
        self.assertNotIn("session_id", columns)
        self.assertIn("idx_api_usage_session", indexes)
        self.assertEqual(index_columns, {"session_key"})


if __name__ == "__main__":
    unittest.main()
