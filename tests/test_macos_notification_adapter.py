"""Tests for the macOS mesh notification adapter and factory."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.alert.adapters.macos import MacOSNotificationAdapter
from agent_gateway.services.alert.factory import (
    default_alert_registry,
    default_notification_dispatcher,
)
from agent_gateway.services.alert.notifier import Notification
from agent_gateway.services.alert.protocol import AlertEvent


class MacOSNotificationAdapterTests(unittest.TestCase):
    def test_delivers_json_into_notifier_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TenantContext("local", "", tmp)
            adapter = MacOSNotificationAdapter(ctx)
            self.assertTrue(
                adapter.deliver(
                    Notification(
                        title="Low cache rate",
                        body="50% <= 90%",
                        dedup_key="cache:local:mhy4-flash:2027-01-02",
                    )
                )
            )
            box = Path(tmp) / "mesh" / "inbox" / "utility-notifier"
            files = list(box.glob("*.json"))
            self.assertEqual(len(files), 1)
            payload = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["recipient"], "utility-notifier")
            self.assertEqual(payload["payload"]["title"], "Low cache rate")
            self.assertEqual(payload["payload"]["body"], "50% <= 90%")

    def test_alert_bridge_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TenantContext("local", "", tmp)
            registry = default_alert_registry(ctx)
            default_notification_dispatcher(ctx, registry)
            event = AlertEvent(
                kind="cache_rate_low",
                severity="warning",
                title="Low cache rate",
                body="50% <= 90%",
                dedup_key="cache:local:mhy4-flash:2027-01-02",
            )
            self.assertEqual(registry.emit(event), 1)
            self.assertEqual(registry.emit(event), 0)
            box = Path(tmp) / "mesh" / "inbox" / "utility-notifier"
            self.assertEqual(len(list(box.glob("*.json"))), 1)

    def test_dispatcher_cooldown_comes_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TenantContext("local", "", tmp)
            with mock.patch(
                "agent_gateway.services.alert.factory.config.proxy_cache_alert_cooldown_minutes",
                return_value=7,
            ):
                dispatcher = default_notification_dispatcher(ctx)
            self.assertEqual(dispatcher._dedup_cooldown, 420.0)

    def test_adapter_honors_mesh_data_dir(self) -> None:
        from agent_gateway.core import config

        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom-mesh"
            ctx = TenantContext("local", "", tmp)
            with mock.patch.object(
                config,
                "_yaml_node",
                side_effect=lambda path, default=None, context=None: (
                    str(custom) if path == "server.mesh.dataDir" else default
                ),
            ):
                adapter = MacOSNotificationAdapter(ctx)
                self.assertTrue(
                    adapter.deliver(Notification(title="t", body="b", dedup_key="k"))
                )
            files = list((custom / "inbox" / "utility-notifier").glob("*.json"))
            self.assertEqual(len(files), 1)

    def test_runtime_reassembles_registry_when_config_changes(self) -> None:
        from agent_gateway.core import config
        from agent_gateway.services.alert import runtime

        with tempfile.TemporaryDirectory() as tmp:
            ctx = TenantContext("local", "", tmp)
            runtime.reset_alert_registries()
            try:
                with (
                    mock.patch.object(
                        config,
                        "proxy_cache_alert_cooldown_minutes",
                        return_value=60,
                    ),
                    mock.patch.object(
                        config, "proxy_notify_macos_enabled", return_value=False
                    ),
                ):
                    first = runtime.get_alert_registry(ctx)
                with (
                    mock.patch.object(
                        config,
                        "proxy_cache_alert_cooldown_minutes",
                        return_value=5,
                    ),
                    mock.patch.object(
                        config, "proxy_notify_macos_enabled", return_value=True
                    ),
                ):
                    second = runtime.get_alert_registry(ctx)
                self.assertIsNot(first, second)
                self.assertEqual(second._dedup_cooldown, 300.0)
            finally:
                runtime.reset_alert_registries()

    def test_unwritable_inbox_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TenantContext("local", "", tmp)
            adapter = MacOSNotificationAdapter(ctx)
            blocker = Path(tmp) / "mesh" / "inbox" / "utility-notifier"
            blocker.parent.mkdir(parents=True)
            blocker.write_text("occupied", encoding="utf-8")
            self.assertFalse(adapter.deliver(Notification(title="t", body="b")))


if __name__ == "__main__":
    unittest.main()
