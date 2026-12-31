"""Tests for daily usage aggregation and computed cost."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_gateway.core.principal import Principal, personal_scope_id
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.proxy import usage_db
from agent_gateway.services.usage.cost import (
    UsageCostError,
    day_window,
    invalidate_usage_cost_cache,
    model_day_cost,
    usage_cost_for_day,
)
from agent_gateway.services.usage.pricing import pricing_from_payload
from agent_gateway.services.proxy.usage_constants import db_path


def _insert(
    ctx: TenantContext,
    *,
    timestamp: str,
    upstream_model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    requested_model: str = "",
    model: str = "",
    tenant_id: str = "",
    user_id: str = "",
    scope_id: str = "",
    route_reason: str = "",
    route_tier: str = "p",
    request_type: str = "",
    tool_name: str = "",
    tool_names: str = "",
    session_key: str = "",
) -> None:
    with sqlite3.connect(db_path(ctx)) as conn:
        conn.execute(
            "INSERT INTO api_usage "
            "(timestamp, model, requested_model, upstream_model, input_tokens, "
            "output_tokens, cache_read_tokens, cache_write_tokens, tenant_id, "
            "user_id, scope_id, route_reason, route_tier, request_type, tool_name, "
            "tool_names, session_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                timestamp,
                model,
                requested_model,
                upstream_model,
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_write_tokens,
                tenant_id or "local",
                user_id,
                scope_id,
                route_reason or None,
                route_tier or None,
                request_type or None,
                tool_name or None,
                tool_names or None,
                session_key or None,
            ),
        )


class UsageCostTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "local"
        self.root.mkdir()
        self.ctx = TenantContext("local", "local-user", str(self.root))
        usage_db.init_db(self.ctx)
        invalidate_usage_cost_cache()

    def test_day_window_respects_timezone_boundaries(self) -> None:
        row_time = "2026-12-26T16:30:00+00:00"
        shanghai = day_window("2026-12-27", "Asia/Shanghai")
        self.assertTrue(shanghai.start_utc <= row_time < shanghai.end_utc)
        utc = day_window("2026-12-26", "UTC")
        self.assertTrue(utc.start_utc <= row_time < utc.end_utc)
        la = day_window("2026-12-26", "America/Los_Angeles")
        self.assertTrue(la.start_utc <= row_time < la.end_utc)
        with self.assertRaises(UsageCostError):
            day_window("2026-02-30", "UTC")
        with self.assertRaises(UsageCostError):
            day_window("2026-1-1", "UTC")
        with self.assertRaises(UsageCostError):
            day_window("2026-12-27", "Not/AZone")

    def test_default_date_uses_timezone_now(self) -> None:
        now = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
        window = day_window(None, "Asia/Shanghai", now=now)
        self.assertEqual(window.date, "2026-12-27")
        self.assertEqual(day_window(None, "UTC", now=now).date, "2026-12-26")

    def test_groups_by_upstream_model_and_marks_unpriced(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {
                        "provider": "p",
                        "model": "up-a",
                        "formula": "input_tokens * 1 / 1000",
                    }
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="up-a",
            requested_model="alias-x",
            input_tokens=1500,
            output_tokens=300,
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T02:00:00+00:00",
            upstream_model="up-b",
            requested_model="alias-x",
            input_tokens=900,
            output_tokens=100,
        )
        result = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        self.assertEqual(result.currency_symbol, "¥")
        self.assertEqual(result.total_requests, 2)
        self.assertEqual(result.total_input_tokens, 2400)
        by_model = {model.model: model for model in result.models}
        self.assertEqual(set(by_model), {"up-a", "up-b"})
        self.assertTrue(by_model["up-a"].priced)
        self.assertEqual(by_model["up-a"].cost, "1.50")
        self.assertFalse(by_model["up-b"].priced)
        self.assertIsNone(by_model["up-b"].cost)
        self.assertEqual(result.total_cost, "1.50")
        payload = result.to_dict()
        self.assertEqual(payload["totals"]["unpriced_requests"], 1)
        self.assertEqual(payload["models"][1]["cost"], None)

    def test_same_model_on_two_providers_is_grouped_and_priced_separately(
        self,
    ) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {
                        "provider": "p-a",
                        "model": "shared",
                        "formula": "input_tokens * 1 / 1000",
                    },
                    {
                        "provider": "p-b",
                        "model": "shared",
                        "formula": "input_tokens * 3 / 1000",
                    },
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="shared",
            requested_model="alias-a",
            route_tier="p-a",
            input_tokens=1000,
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T02:00:00+00:00",
            upstream_model="shared",
            requested_model="alias-b",
            route_tier="p-b",
            input_tokens=1000,
        )
        result = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        by_key = {(entry.provider, entry.model): entry for entry in result.models}
        self.assertEqual(set(by_key), {("p-a", "shared"), ("p-b", "shared")})
        self.assertEqual(by_key[("p-a", "shared")].cost, "1.00")
        self.assertEqual(by_key[("p-b", "shared")].cost, "3.00")
        self.assertEqual(result.total_cost, "4.00")
        self.assertEqual(result.total_requests, 2)
        payload = result.to_dict()
        self.assertEqual(
            [(m["provider"], m["model"], m["cost"]) for m in payload["models"]],
            [("p-a", "shared", "1.00"), ("p-b", "shared", "3.00")],
        )

    def test_attribution_breaks_requests_down_by_type_tool_and_session(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {"provider": "p", "model": "up-a", "formula": "input_tokens / 1000"}
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="up-a",
            request_type="tool_result",
            tool_name="Read",
            tool_names='["Read"]',
            session_key="sess-a",
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T02:00:00+00:00",
            upstream_model="up-a",
            request_type="tool_use",
            tool_name="Bash",
            tool_names='["Bash", "Read"]',
            session_key="sess-a",
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T03:00:00+00:00",
            upstream_model="up-a",
            request_type="conversation",
            session_key="sess-b",
        )
        payload = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        ).to_dict()
        attribution = payload["attribution"]
        self.assertEqual(
            attribution["request_type"],
            {"tool_result": 1, "tool_use": 1, "conversation": 1},
        )
        self.assertEqual(attribution["tool"], {"Read": 2, "Bash": 1})
        self.assertEqual(
            attribution["session"], {"local||||sess-a": 2, "local||||sess-b": 1}
        )

    def test_days_lookback_includes_from_n_days_ago_through_end_date(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {"provider": "p", "model": "up-a", "formula": "input_tokens / 1000"}
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-26T15:30:00+00:00",
            upstream_model="up-a",
            input_tokens=1000,
        )
        _insert(
            self.ctx,
            timestamp="2026-12-26T16:30:00+00:00",
            upstream_model="up-a",
            input_tokens=2000,
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="up-a",
            input_tokens=3000,
        )
        today = usage_cost_for_day(
            self.ctx,
            "2026-12-27",
            "Asia/Shanghai",
            pricing=pricing,
            use_cache=False,
        )
        self.assertEqual(today.total_input_tokens, 5000)
        self.assertEqual(today.total_cost, "5.00")
        self.assertEqual(today.days, 0)
        self.assertEqual(today.start_date, "2026-12-27")
        today_payload = today.to_dict()
        self.assertEqual(today_payload["days"], 0)
        self.assertEqual(today_payload["startDate"], "2026-12-27")
        self.assertEqual(today_payload["endDate"], "2026-12-27")
        lookback = usage_cost_for_day(
            self.ctx,
            "2026-12-27",
            "Asia/Shanghai",
            pricing=pricing,
            days=1,
            use_cache=False,
        )
        self.assertEqual(lookback.total_input_tokens, 6000)
        self.assertEqual(lookback.total_cost, "6.00")
        payload = lookback.to_dict()
        self.assertEqual(payload["days"], 1)
        self.assertEqual(payload["date"], "2026-12-27")
        self.assertEqual(payload["startDate"], "2026-12-26")
        self.assertEqual(payload["endDate"], "2026-12-27")
        with self.assertRaises(UsageCostError):
            usage_cost_for_day(
                self.ctx,
                "2026-12-27",
                "UTC",
                pricing=pricing,
                days=-1,
                use_cache=False,
            )

    def test_sums_exact_decimal_then_rounds_half_up(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "$",
                "models": [
                    {"provider": "p", "model": "m", "formula": "input_tokens * 0.0005"}
                ],
            }
        )
        for _ in range(2):
            _insert(
                self.ctx,
                timestamp="2026-12-27T03:00:00+00:00",
                upstream_model="m",
                input_tokens=5,
            )
        result = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        # 0.0025 + 0.0025 = 0.005 -> 0.01 (not 0.00 + 0.00)
        self.assertEqual(result.models[0].cost, "0.01")

    def test_formula_failure_marks_model_unpriced_and_does_not_crash(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {
                        "provider": "p",
                        "model": "m",
                        "formula": "input_tokens / (output_tokens - output_tokens)",
                    }
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T03:00:00+00:00",
            upstream_model="m",
            input_tokens=10,
        )
        result = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        self.assertFalse(result.models[0].priced)
        self.assertIsNone(result.models[0].cost)
        self.assertEqual(result.total_cost, "0.00")

    def test_scope_filter_and_missing_db(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {"provider": "p", "model": "m", "formula": "input_tokens / 1000"}
                ],
            }
        )
        alice_scope = personal_scope_id("local", "alice")
        bob_scope = personal_scope_id("local", "bob")
        _insert(
            self.ctx,
            timestamp="2026-12-27T03:00:00+00:00",
            upstream_model="m",
            input_tokens=1000,
            tenant_id="local",
            user_id="alice",
            scope_id=alice_scope,
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T03:00:00+00:00",
            upstream_model="m",
            input_tokens=9000,
            tenant_id="local",
            user_id="bob",
            scope_id=bob_scope,
        )
        principal = Principal(
            tenant_id="local",
            user_id="alice",
            readable_scope_ids=(alice_scope,),
            mode="jwt",
        )
        result = usage_cost_for_day(
            self.ctx,
            "2026-12-27",
            "UTC",
            principal=principal,
            pricing=pricing,
            use_cache=False,
        )
        self.assertEqual(result.total_input_tokens, 1000)
        self.assertEqual(result.total_cost, "1.00")

        missing_root = Path(self._tmp.name) / "missing"
        missing_root.mkdir()
        missing_ctx = TenantContext("local", "local-user", str(missing_root))
        empty = usage_cost_for_day(
            missing_ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        self.assertEqual(empty.models, ())
        self.assertEqual(empty.total_cost, "0.00")

    def test_model_day_cost_requires_rule_and_uses_today(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {
                        "provider": "p",
                        "model": "m",
                        "formula": "output_tokens * 1 / 100",
                    }
                ],
            }
        )
        now = datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="m",
            output_tokens=45,
        )
        self.assertEqual(
            model_day_cost(self.ctx, "p", "m", "UTC", pricing=pricing, now=now),
            ("0.45", "¥"),
        )
        self.assertIsNone(
            model_day_cost(self.ctx, "p", "other", "UTC", pricing=pricing, now=now)
        )
        self.assertIsNone(
            model_day_cost(self.ctx, "other", "m", "UTC", pricing=pricing, now=now)
        )

    def test_local_classifier_rows_are_priced_at_zero_not_unpriced(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {"provider": "p", "model": "up-a", "formula": "input_tokens / 1000"}
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="up-a",
            input_tokens=2000,
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:01:00+00:00",
            model="local-classifier",
            upstream_model="local-classifier",
            route_reason="local_classifier",
        )
        result = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        by_model = {model.model: model for model in result.models}
        self.assertTrue(by_model["local-classifier"].priced)
        self.assertEqual(by_model["local-classifier"].cost, "0.00")
        self.assertEqual(result.total_cost, "2.00")
        payload = result.to_dict()
        self.assertEqual(payload["totals"]["unpriced_requests"], 0)

    def test_local_classifier_mixed_bucket_keeps_other_cost(self) -> None:
        pricing = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {"provider": "p", "model": "up-a", "formula": "input_tokens / 1000"}
                ],
            }
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T01:00:00+00:00",
            upstream_model="up-a",
            input_tokens=1500,
            route_reason="model_match",
        )
        _insert(
            self.ctx,
            timestamp="2026-12-27T02:00:00+00:00",
            upstream_model="up-a",
            input_tokens=0,
            route_reason="local_classifier",
        )
        result = usage_cost_for_day(
            self.ctx, "2026-12-27", "UTC", pricing=pricing, use_cache=False
        )
        by_model = {model.model: model for model in result.models}
        self.assertTrue(by_model["up-a"].priced)
        self.assertEqual(by_model["up-a"].cost, "1.50")
        self.assertEqual(result.total_cost, "1.50")
        self.assertEqual(result.total_requests, 2)


if __name__ == "__main__":
    unittest.main()
