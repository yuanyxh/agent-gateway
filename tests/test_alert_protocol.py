"""Tests for the alert and notification protocol core."""

from __future__ import annotations

import time
import unittest

from agent_gateway.services.alert.notifier import (
    Notification,
    NotificationAdapter,
    NotificationDispatcher,
)
from agent_gateway.services.alert.protocol import AlertEvent, AlertRegistry, AlertSink


def _note(calls: list[str], value: str) -> bool:
    calls.append(value)
    return True


class AlertProtocolTests(unittest.TestCase):
    def test_dedup_cooldown_and_expiry(self) -> None:
        registry = AlertRegistry(dedup_cooldown_seconds=0.05)
        calls: list[str] = []
        registry.register(AlertSink(name="sink", emit=lambda ev: _note(calls, ev.kind)))
        event = AlertEvent(
            kind="cache_rate_low",
            severity="warning",
            title="t",
            body="b",
            dedup_key="k",
        )
        self.assertEqual(registry.emit(event), 1)
        self.assertEqual(registry.emit(event), 0)
        time.sleep(0.06)
        self.assertEqual(registry.emit(event), 1)
        self.assertEqual(len(calls), 2)

    def test_sink_timeout_and_exception_are_isolated(self) -> None:
        registry = AlertRegistry(sink_timeout_seconds=0.02)
        calls: list[str] = []

        def slow(_: AlertEvent) -> bool:
            time.sleep(0.2)
            return True

        def broken(_: AlertEvent) -> bool:
            raise RuntimeError("boom")

        registry.register(AlertSink(name="slow", emit=slow))
        registry.register(AlertSink(name="broken", emit=broken))
        registry.register(AlertSink(name="ok", emit=lambda ev: _note(calls, ev.kind)))
        delivered = registry.emit(
            AlertEvent(kind="k", severity="warning", title="t", body="b")
        )
        self.assertEqual(delivered, 1)
        self.assertEqual(calls, ["k"])

    def test_registry_limits(self) -> None:
        registry = AlertRegistry(max_sinks=2, history_limit=2)
        for idx in range(4):
            sink = AlertSink(name=f"s{idx}", emit=lambda _: True)
            if idx < 2:
                self.assertTrue(registry.register(sink))
            else:
                self.assertFalse(registry.register(sink))
        for idx in range(3):
            registry.emit(
                AlertEvent(
                    kind="k",
                    severity="warning",
                    title="t",
                    body="b",
                    dedup_key=f"d{idx}",
                )
            )
        self.assertEqual(len(registry.history), 2)

    def test_hanging_sink_does_not_block_emit(self) -> None:
        import threading

        gate = threading.Event()
        registry = AlertRegistry(sink_timeout_seconds=0.05)
        registry.register(AlertSink(name="hang", emit=lambda _: gate.wait(0.5)))
        started = time.monotonic()
        self.assertEqual(
            registry.emit(
                AlertEvent(kind="k", severity="warning", title="t", body="b")
            ),
            0,
        )
        self.assertLess(time.monotonic() - started, 0.2)
        gate.set()

    def test_dispatcher_dedup_and_failure_isolation(self) -> None:
        dispatcher = NotificationDispatcher(dedup_cooldown_seconds=60.0)
        seen: list[str] = []
        dispatcher.register(
            NotificationAdapter(
                name="bad", deliver=lambda _: (_ for _ in ()).throw(RuntimeError("x"))
            )
        )
        dispatcher.register(
            NotificationAdapter(name="good", deliver=lambda n: _note(seen, n.title))
        )
        note = Notification(title="title", body="body", dedup_key="same")
        self.assertEqual(dispatcher.emit(note), 1)
        self.assertEqual(dispatcher.emit(note), 0)
        self.assertEqual(seen, ["title"])


if __name__ == "__main__":
    unittest.main()
