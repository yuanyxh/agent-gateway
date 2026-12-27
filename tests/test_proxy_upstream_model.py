"""Tests for recording the resolved upstream model (billing key)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from tests.test_token_proxy import ProxyTestBase
from agent_gateway.services.proxy import usage_constants


class AliasUpstreamModelTests(ProxyTestBase):
    provider_format = "anthropic"

    def _use_alias_provider(self) -> None:
        providers = [
            {
                "name": "fake",
                "url": f"http://127.0.0.1:{self.upstream_server.port}",
                "api_format": "anthropic",
                "api_key": "",
                "models": ["upstream-a", "upstream-b"],
                "aliases": {"alias-x": "upstream-a", "alias-y": "upstream-b"},
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers_json=json.dumps(providers),
            providers=tuple(providers),
        )

    async def test_alias_records_requested_and_actual_upstream_model(self) -> None:
        self._use_alias_provider()
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "upstream-a",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "alias-x",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.upstream.requests[0]["body"]["model"], "upstream-a")
        import asyncio

        row = None
        for _ in range(40):
            with sqlite3.connect(usage_constants.db_path()) as conn:
                row = conn.execute(
                    "SELECT requested_model, model, upstream_model FROM api_usage "
                    "WHERE requested_model=?",
                    ("alias-x",),
                ).fetchone()
            if row is not None:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(row, ("alias-x", "upstream-a", "upstream-a"))


class UpstreamModelMigrationTests(unittest.TestCase):
    def test_old_rows_backfill_upstream_model(self) -> None:
        from agent_gateway.core.tenant import TenantContext
        from agent_gateway.services.proxy import usage_db
        from agent_gateway.services.proxy.usage_constants import db_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "local"
            root.mkdir()
            ctx = TenantContext("local", "local-user", str(root))
            usage_db.init_db(ctx)
            with sqlite3.connect(db_path(ctx)) as conn:
                conn.execute("DROP INDEX IF EXISTS idx_api_usage_upstream")
                conn.execute("ALTER TABLE api_usage DROP COLUMN upstream_model")
                conn.execute(
                    "INSERT INTO api_usage (timestamp, model, requested_model, route_detail) "
                    "VALUES (?,?,?,?)",
                    (
                        "2026-12-27T01:00:00+00:00",
                        "response-model",
                        "alias-x",
                        "requested=alias-x upstream=real-model",
                    ),
                )
                conn.execute(
                    "INSERT INTO api_usage (timestamp, model, requested_model, route_detail) "
                    "VALUES (?,?,?,?)",
                    (
                        "2026-12-27T02:00:00+00:00",
                        "direct-model",
                        "direct-model",
                        "requested=direct-model",
                    ),
                )
                conn.commit()
            usage_db.init_db(ctx)
            with sqlite3.connect(db_path(ctx)) as conn:
                rows = conn.execute(
                    "SELECT model, requested_model, upstream_model FROM api_usage ORDER BY timestamp"
                ).fetchall()
            self.assertEqual(
                rows,
                [
                    ("response-model", "alias-x", "real-model"),
                    ("direct-model", "direct-model", "direct-model"),
                ],
            )


if __name__ == "__main__":
    unittest.main()
