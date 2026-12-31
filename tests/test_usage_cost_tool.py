"""Tests for the MCP usage_cost tool."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.edge.routes import EdgeToolDispatcher, _handle_usage_cost
from agent_gateway.services.proxy import usage_db
from agent_gateway.services.proxy.usage_constants import db_path
from agent_gateway.services.usage import cost as usage_cost


class UsageCostToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name) / "local"
        root.mkdir()
        self.ctx = TenantContext("local", "local-user", str(root))
        usage_db.init_db(self.ctx)
        usage_cost.invalidate_usage_cost_cache()
        self.pricing = {
            "currency_symbol": "¥",
            "models": [
                {"provider": "p", "model": "up-a", "formula": "input_tokens * 1 / 100"}
            ],
        }

    def _insert(
        self, timestamp: str, model: str, input_tokens: int, provider: str = "p"
    ) -> None:
        with sqlite3.connect(db_path(self.ctx)) as conn:
            conn.execute(
                "INSERT INTO api_usage (timestamp, model, requested_model, upstream_model, "
                "input_tokens, output_tokens, tenant_id, route_tier) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    timestamp,
                    model,
                    "alias-x",
                    model,
                    input_tokens,
                    0,
                    "local",
                    provider,
                ),
            )
            conn.commit()

    def test_tool_is_registered_as_local_tool(self) -> None:
        handlers = EdgeToolDispatcher(None).handlers()
        self.assertIn("usage_cost", handlers)
        self.assertIn(
            "usage_cost",
            __import__(
                "agent_gateway.services.edge.routes", fromlist=["LOCAL_TOOLS"]
            ).LOCAL_TOOLS,
        )

    def test_explicit_date_and_timezone(self) -> None:
        self._insert("2026-12-26T16:30:00+00:00", "up-a", 100)
        self._insert("2026-12-26T16:31:00+00:00", "up-b", 50)
        with (
            bind_tenant_context(self.ctx),
            mock.patch(
                "agent_gateway.core.config.proxy_pricing",
                return_value=self.pricing,
            ),
        ):
            shanghai = asyncio.run(
                _handle_usage_cost({"date": "2026-12-27", "timezone": "Asia/Shanghai"})
            )[0].text
            utc = asyncio.run(
                _handle_usage_cost({"date": "2026-12-26", "timezone": "UTC"})
            )[0].text
        sh = json.loads(shanghai)
        self.assertEqual(sh["date"], "2026-12-27")
        self.assertEqual(sh["timezone"], "Asia/Shanghai")
        self.assertEqual(sh["currencySymbol"], "¥")
        self.assertEqual(sh["totals"]["requests"], 2)
        self.assertEqual(sh["totals"]["cost"], "1.00")
        by_model = {m["model"]: m for m in sh["models"]}
        self.assertEqual(by_model["up-a"]["provider"], "p")
        self.assertEqual(by_model["up-a"]["cost"], "1.00")
        self.assertTrue(by_model["up-a"]["priced"])
        self.assertIsNone(by_model["up-b"]["cost"])
        self.assertFalse(by_model["up-b"]["priced"])
        self.assertEqual(json.loads(utc)["date"], "2026-12-26")

    def test_default_date_is_today_in_system_timezone(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        self._insert(datetime.now(timezone.utc).isoformat(), "up-a", 250)
        with (
            bind_tenant_context(self.ctx),
            mock.patch(
                "agent_gateway.core.config.proxy_pricing",
                return_value=self.pricing,
            ),
            mock.patch.object(
                usage_cost,
                "_system_timezone",
                return_value=(timezone.utc, "UTC"),
            ),
        ):
            payload = json.loads(asyncio.run(_handle_usage_cost({}))[0].text)
        self.assertEqual(payload["date"], today)
        self.assertEqual(payload["timezone"], "UTC")
        self.assertEqual(payload["totals"]["cost"], "2.50")

    def test_days_lookback_and_validation(self) -> None:
        self._insert("2026-12-26T15:30:00+00:00", "up-a", 100)
        self._insert("2026-12-26T16:30:00+00:00", "up-a", 50)
        self._insert("2026-12-27T01:00:00+00:00", "up-a", 50)
        with (
            bind_tenant_context(self.ctx),
            mock.patch(
                "agent_gateway.core.config.proxy_pricing",
                return_value=self.pricing,
            ),
        ):
            today = json.loads(
                asyncio.run(
                    _handle_usage_cost(
                        {"date": "2026-12-27", "timezone": "Asia/Shanghai", "days": 0}
                    )
                )[0].text
            )
            lookback = json.loads(
                asyncio.run(
                    _handle_usage_cost(
                        {"date": "2026-12-27", "timezone": "Asia/Shanghai", "days": 1}
                    )
                )[0].text
            )
            bad_negative = json.loads(
                asyncio.run(_handle_usage_cost({"days": -1}))[0].text
            )
            bad_type = json.loads(
                asyncio.run(_handle_usage_cost({"days": "1"}))[0].text
            )
            bad_bool = json.loads(
                asyncio.run(_handle_usage_cost({"days": True}))[0].text
            )
        self.assertEqual(today["days"], 0)
        self.assertEqual(today["startDate"], "2026-12-27")
        self.assertEqual(today["endDate"], "2026-12-27")
        self.assertEqual(today["totals"]["requests"], 2)
        self.assertEqual(today["totals"]["cost"], "1.00")
        self.assertEqual(lookback["days"], 1)
        self.assertEqual(lookback["date"], "2026-12-27")
        self.assertEqual(lookback["startDate"], "2026-12-26")
        self.assertEqual(lookback["endDate"], "2026-12-27")
        self.assertEqual(lookback["totals"]["requests"], 3)
        self.assertEqual(lookback["totals"]["cost"], "2.00")
        self.assertIn("error", bad_negative)
        self.assertIn("error", bad_type)
        self.assertIn("error", bad_bool)

    def test_invalid_arguments_return_error(self) -> None:
        with bind_tenant_context(self.ctx):
            bad_date = json.loads(
                asyncio.run(_handle_usage_cost({"date": "2026-13-40"}))[0].text
            )
            bad_tz = json.loads(
                asyncio.run(_handle_usage_cost({"timezone": "No/SuchZone"}))[0].text
            )
            bad_type = json.loads(
                asyncio.run(_handle_usage_cost({"date": 123}))[0].text
            )
        self.assertIn("error", bad_date)
        self.assertIn("error", bad_tz)
        self.assertIn("error", bad_type)


if __name__ == "__main__":
    unittest.main()
