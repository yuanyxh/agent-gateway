"""Tests for FSRS-style forgetting and per-row decay."""

import math
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402
from agent_gateway.services.memory import forgetting, network, strength, store  # noqa: E402


class ForgettingMathTests(unittest.TestCase):
    def test_retrievability_at_stability_is_ninety_percent(self) -> None:
        self.assertAlmostEqual(forgetting.retrievability(30, 30), 0.9, places=6)
        self.assertAlmostEqual(forgetting.retrievability(7, 7), 0.9, places=6)

    def test_low_retrievability_grows_more(self) -> None:
        low = forgetting.next_stability(30, 5, 0.4)
        high = forgetting.next_stability(30, 5, 0.95)
        self.assertGreater(low, high)

    def test_initial_stability_tracks_importance(self) -> None:
        self.assertLess(
            forgetting.initial_stability(1), forgetting.initial_stability(9)
        )

    def test_higher_stability_decays_slower(self) -> None:
        self.assertLess(
            forgetting.retrievability(10, 10), forgetting.retrievability(100, 10)
        )

    def test_days_between_reads_naive_as_local_time(self) -> None:
        aware = datetime(2026, 11, 1, tzinfo=timezone.utc)
        naive = datetime(2026, 11, 11)
        expected = (naive.astimezone(timezone.utc) - aware).total_seconds() / 86400
        self.assertAlmostEqual(
            forgetting.days_between(aware.isoformat(), naive), expected
        )
        self.assertAlmostEqual(forgetting.days_between(naive, aware), 0.0)


class DecayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.now = datetime(2026, 11, 11, 12, 0, 0)
        for node_id in ("short", "long"):
            store.upsert_node(node_id, layer="hot", status="active", db_path=self.db)
        with store.connect(self.db) as connection:
            connection.executemany(
                "INSERT INTO memory_activation (node_id, strength, tier, stability, "
                "last_activated_at) VALUES (?, 1.0, 'active', ?, ?)",
                [
                    ("short", 10.0, (self.now - timedelta(days=10)).isoformat()),
                    ("long", 100.0, (self.now - timedelta(days=10)).isoformat()),
                ],
            )
        network.set_meta(
            "last_decay_at",
            (self.now - timedelta(days=10)).isoformat(),
            db_path=self.db,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def strengths(self) -> dict[str, float]:
        with store.connect(self.db) as connection:
            return dict(
                connection.execute(
                    "SELECT node_id, strength FROM memory_activation"
                ).fetchall()
            )

    def test_decay_persists_utc_aware_timestamp(self) -> None:
        forgetting.apply_decay_v3(now=self.now, db_path=self.db)
        self.assertTrue(
            network.get_meta("last_decay_at", db_path=self.db).endswith("+00:00")
        )

    def test_per_row_decay_uses_stability(self) -> None:
        result = forgetting.apply_decay_v3(now=self.now, db_path=self.db)
        self.assertEqual(result["rows"], 2)
        values = self.strengths()
        self.assertLess(values["short"], values["long"])
        self.assertAlmostEqual(values["short"], 0.9, places=3)

    def test_switch_off_keeps_old_half_life(self) -> None:
        with mock.patch.object(config, "memory_brain_forgetting", return_value=False):
            result = strength.apply_decay(now=self.now, db_path=self.db)
        self.assertEqual(result["memory_rows"], 2)
        tuning = strength.StrengthTuning.from_config(TenantContext.default_local())
        expected = math.exp(-math.log(2) * 10 / tuning.strength_half_life_days)
        self.assertAlmostEqual(self.strengths()["short"], expected, places=3)

    def test_recall_grows_stability(self) -> None:
        before = self._stability("short")
        strength.reinforce_memory("short", now=self.now, db_path=self.db)
        self.assertGreater(self._stability("short"), before)

    def test_recall_with_aware_last_activation(self) -> None:
        aware = self.now.replace(tzinfo=timezone.utc) - timedelta(days=10)
        store.upsert_node("aware", layer="hot", status="active", db_path=self.db)
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_activation (node_id, strength, tier, stability, "
                "last_activated_at) VALUES ('aware', 0.5, 'active', 10.0, ?)",
                (aware.isoformat(),),
            )
        strength.reinforce_memory("aware", db_path=self.db)
        self.assertGreater(self._stability("aware"), 10.0)

    def _stability(self, node_id: str) -> float:
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT stability FROM memory_activation WHERE node_id=?", (node_id,)
            ).fetchone()
        assert row is not None
        return float(row[0])


if __name__ == "__main__":
    unittest.main()
