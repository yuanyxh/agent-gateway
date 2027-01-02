"""Tests for the CSR graph index and multi-hop expansion."""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.memory import graph_index, network, store  # noqa: E402


class _IndexCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        now = "2026-06-01T00:00:00"
        with store.connect(self.db) as connection:
            for name in ("a", "b", "c", "d"):
                connection.execute(
                    "INSERT OR IGNORE INTO neurons (neuron_id, member_count, tier, "
                    "status, created_at, updated_at) VALUES (?, 1, 'active', "
                    "'active', ?, ?)",
                    (name, now, now),
                )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def edge(
        self, left: str, right: str, weight: float = 0.9, polarity: int = 1
    ) -> None:
        now = "2026-06-01T00:00:00"
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO synapses (from_neuron, to_neuron, weight, "
                "base_weight, relation, polarity, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'same_task', ?, ?, ?)",
                (left, right, weight, weight, polarity, now, now),
            )

    def build(self) -> graph_index.GraphIndex:
        return graph_index.GraphIndex.load(self.db)


class ExpandTests(_IndexCase):
    def test_two_hops_reach_third_node(self) -> None:
        self.edge("a", "b")
        self.edge("b", "c")
        index = self.build()
        result = index.expand("a", hops=2)
        reached = {item["neuron_id"] for item in result["neurons"]}
        self.assertEqual(reached, {"b", "c"})
        self.assertEqual(result["unknown"], False)

    def test_ten_hops_are_fast(self) -> None:
        for left, right in (("a", "b"), ("b", "c"), ("c", "d")):
            self.edge(left, right)
        index = self.build()
        started = __import__("time").perf_counter()
        for _ in range(100):
            index.expand("a", hops=10)
        elapsed = (__import__("time").perf_counter() - started) * 1000 / 100
        self.assertLess(elapsed, 10.0)

    def test_neighbors_match_sql_direction_caps(self) -> None:
        for offset in range(6):
            self.edge("a", f"out{offset}", weight=0.5 + offset / 100)
            self.edge(f"in{offset}", "a", weight=0.6 + offset / 100)
        index = self.build()
        links = index.neighbors("a", limit=8)
        sql = network.synapses_of_many(["a"], limit=8, db_path=self.db)["a"]
        self.assertEqual(
            [link["other"] for link in links], [item["other"] for item in sql]
        )
        self.assertEqual(
            [link["synapse_id"] for link in links],
            [item["synapse_id"] for item in sql],
        )

    def test_unknown_node_is_reported(self) -> None:
        index = self.build()
        result = index.expand("missing")
        self.assertTrue(result["unknown"])
        self.assertEqual(result["neurons"], [])

    def test_budget_truncates(self) -> None:
        self.edge("a", "b")
        self.edge("a", "c")
        self.edge("a", "d")
        index = self.build()
        result = index.expand("a", hops=1, budget=2)
        self.assertTrue(result["budget_exhausted"])

    def test_rebuild_lock_and_ttl_120s(self) -> None:
        from agent_gateway.core.config_schema import CONFIG_KEYS

        self.assertEqual(graph_index.REBUILD_SECONDS, 120.0)
        self.assertEqual(
            CONFIG_KEYS["retrieval.graphIndex.rebuildSeconds"]["default"], 120.0
        )
        self.edge("a", "b")
        graph_index.reset()
        real_load = graph_index.GraphIndex.load
        loads: list[int] = []
        started = threading.Barrier(4)

        def slow_load(*args: Any, **kwargs: Any) -> graph_index.GraphIndex:
            loads.append(1)
            time.sleep(0.03)
            return real_load(*args, **kwargs)

        results: list[graph_index.GraphIndex] = []

        def worker() -> None:
            started.wait()
            results.append(graph_index.current(self.db))

        with (
            mock.patch.object(graph_index, "REBUILD_SECONDS", 0.15),
            mock.patch.object(graph_index.GraphIndex, "load", side_effect=slow_load),
        ):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        graph_index.reset()
        self.assertEqual(len(loads), 1)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(item is results[0] for item in results))

    def test_non_positive_ttl_is_clamped(self) -> None:
        from agent_gateway.core import config
        from agent_gateway.core.config_schema import CONFIG_KEYS

        self.assertEqual(
            CONFIG_KEYS["retrieval.graphIndex.rebuildSeconds"]["constraints"],
            {"min": 1.0},
        )
        graph_index.reset()
        with (
            mock.patch.object(config, "cfg_float", return_value=0.0),
            mock.patch.object(
                graph_index.GraphIndex, "load", wraps=graph_index.GraphIndex.load
            ) as load,
        ):
            first = graph_index.current(self.db)
            second = graph_index.current(self.db)
        graph_index.reset()
        self.assertIs(first, second)
        self.assertEqual(load.call_count, 1)

    def test_inhibitory_edge_is_skipped(self) -> None:
        self.edge("a", "b", polarity=-1)
        self.edge("a", "c", polarity=1)
        index = self.build()
        result = index.expand("a", hops=1)
        reached = {item["neuron_id"] for item in result["neurons"]}
        self.assertIn("c", reached)
        self.assertNotIn("b", reached)


if __name__ == "__main__":
    unittest.main()
