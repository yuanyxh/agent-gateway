"""Tests for daily per-model cache rate statistics and alerting."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from agent_gateway.core import config
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.alert import cache_rate
from agent_gateway.services.alert.protocol import AlertEvent, AlertRegistry, AlertSink
from agent_gateway.services.proxy.usage_db import init_db
from agent_gateway.services.proxy.usage_constants import db_path


def _config_values(path: str, default: object = None, context: object = None) -> object:
    values = {
        "server.proxy.cacheAlert.enabled": True,
        "server.proxy.cacheAlert.thresholdPct": 90.0,
        "server.proxy.cacheAlert.minRequests": 20,
        "server.proxy.cacheAlert.warmupMinutes": 30,
        "server.proxy.cacheAlert.cooldownMinutes": 60,
    }
    return values.get(path, default)


def _node_values(path: str, default: object = None, context: object = None) -> object:
    return _config_values(path, default)


class CacheRateAlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("local", "", str(self.root))
        init_db(self.ctx)
        cache_rate.clear_cache()
        self._patch_cfg = mock.patch.object(
            config, "yaml_value", side_effect=_config_values
        )
        self._patch_node = mock.patch.object(
            config, "_yaml_node", side_effect=_node_values
        )
        self._patch_cfg.start()
        self._patch_node.start()

    def tearDown(self) -> None:
        self._patch_node.stop()
        self._patch_cfg.stop()
        cache_rate.clear_cache()
        self._tmp.cleanup()

    def _insert(self, count: int, *, cache_ratio: float, minutes_ago: int = 0) -> None:
        now = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        total = 1000
        cached = int(total * cache_ratio)
        with sqlite3.connect(db_path(self.ctx)) as conn:
            conn.executemany(
                "INSERT INTO api_usage "
                "(timestamp, model, input_tokens, cache_read_tokens, cache_write_tokens) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (now.isoformat(), "mhy4-flash", total - cached, cached, 0)
                    for _ in range(count)
                ],
            )

    def test_initial_window_is_not_stable(self) -> None:
        self._insert(5, cache_ratio=0.2)
        stats = cache_rate.daily_cache_stats(self.ctx, "mhy4-flash")
        self.assertFalse(stats["stable"])
        self.assertIsNone(cache_rate.cache_warning_text(self.ctx, "mhy4-flash"))
        self._insert(20, cache_ratio=0.2, minutes_ago=45)
        cache_rate.clear_cache()
        stats = cache_rate.daily_cache_stats(self.ctx, "mhy4-flash")
        self.assertTrue(stats["stable"])
        self.assertEqual(stats["rate"], 20.0)
        self.assertEqual(
            cache_rate.cache_warning_text(self.ctx, "mhy4-flash"), "(缓存率<=90%)"
        )

    def test_monitor_emits_once_per_dedup_key(self) -> None:
        self._insert(25, cache_ratio=0.5, minutes_ago=45)
        registry = AlertRegistry()
        seen: list[str] = []

        def _record(ev: AlertEvent) -> bool:
            seen.append(ev.kind)
            return True

        registry.register(AlertSink(name="test", emit=_record))
        monitor = cache_rate.CacheRateMonitor(registry)
        self.assertIsNotNone(monitor.on_usage(self.ctx, "mhy4-flash"))
        self.assertIsNone(monitor.on_usage(self.ctx, "mhy4-flash"))
        self.assertEqual(seen, ["cache_rate_low"])

    def test_threshold_change_takes_effect_without_cache_clear(self) -> None:
        self._insert(25, cache_ratio=0.8, minutes_ago=45)
        cache_rate.daily_cache_stats(self.ctx, "mhy4-flash")
        self.assertEqual(
            cache_rate.cache_warning_text(self.ctx, "mhy4-flash"), "(缓存率<=90%)"
        )
        lowered = lambda path, default=None, context=None: (  # noqa: E731
            50.0
            if path.endswith("thresholdPct")
            else _config_values(path, default, context)
        )
        with (
            mock.patch.object(config, "yaml_value", side_effect=lowered),
            mock.patch.object(config, "_yaml_node", side_effect=lowered),
        ):
            self.assertIsNone(cache_rate.cache_warning_text(self.ctx, "mhy4-flash"))

    def test_threshold_is_clamped_and_configurable(self) -> None:
        with mock.patch.object(
            config,
            "_yaml_node",
            side_effect=lambda path, default=None, context=None: (
                150.0 if path.endswith("thresholdPct") else default
            ),
        ):
            self.assertEqual(config.proxy_cache_alert_threshold_pct(self.ctx), 100.0)
        with mock.patch.object(
            config,
            "_yaml_node",
            side_effect=lambda path, default=None, context=None: (
                50.0 if path.endswith("thresholdPct") else default
            ),
        ):
            self.assertEqual(config.proxy_cache_alert_threshold_pct(self.ctx), 50.0)


if __name__ == "__main__":
    unittest.main()
