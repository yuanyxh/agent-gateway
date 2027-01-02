"""Tests for the daily/weekly consolidation stages."""

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config, prompt_loader  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    consolidate,
    graph,
    hot,
    network_build,
    store,
)

NOW = datetime(2026, 11, 1, 3, 0)
NODE_IDS = ("n1", "n2", "n3", "n4")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        for node_id in NODE_IDS:
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                metadata={"episode_id": ""},
                db_path=self.db,
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ComponentsTest(unittest.TestCase):
    def test_pairs_form_connected_groups_within_the_cap(self) -> None:
        pairs = [("a", "b", 0.9), ("b", "c", 0.9), ("d", "e", 0.9)]

        groups = consolidate._components(pairs, 5)

        self.assertEqual(
            {frozenset(group) for group in groups}, {frozenset("abc"), frozenset("de")}
        )

    def test_groups_above_the_cap_are_dropped(self) -> None:
        pairs = [(str(i), str(i + 1), 0.9) for i in range(5)]

        self.assertEqual(consolidate._components(pairs, 3), [])


class BandPairsTest(unittest.TestCase):
    def test_only_pairs_inside_the_band_survive(self) -> None:
        rows = {
            "a": {"vector": [1.0, 0.0]},
            "b": {"vector": [0.7, 0.7]},
            "c": {"vector": [0.0, 1.0]},
        }

        pairs = consolidate._band_pairs(["a", "b", "c"], rows, 0.5, 0.75, 10)

        self.assertEqual(len(pairs), 2)
        self.assertEqual(
            {(left, right) for _, left, right in pairs}, {("a", "b"), ("b", "c")}
        )

    def test_limit_keeps_the_closest_pairs(self) -> None:
        rows = {
            "a": {"vector": [1.0, 0.0]},
            "b": {"vector": [0.7, 0.7]},
            "c": {"vector": [0.6, 0.8]},
        }

        pairs = consolidate._band_pairs(["a", "b", "c"], rows, 0.5, 0.75, 1)

        self.assertEqual(len(pairs), 1)


class SampleRelationsTest(_Base):
    def _rows(self, same_vector: bool = True) -> dict[str, dict[str, Any]]:
        return {
            node_id: {
                "vector": [1.0, 0.0] if same_vector else [float(i), 1.0],
                "payload": {"data": node_id},
            }
            for i, node_id in enumerate(NODE_IDS)
        }

    def test_same_day_rerun_walks_the_same_pairs(self) -> None:
        with (
            mock.patch.object(consolidate, "_hot_rows", return_value=self._rows()),
            mock.patch.object(consolidate, "_similarity_floor", return_value=0.9),
            mock.patch.object(graph, "add_edges", return_value=0),
        ):
            first = consolidate.sample_relations(db_path=self.db, now=NOW)
            second = consolidate.sample_relations(db_path=self.db, now=NOW)

        self.assertEqual(
            {pair[:2] for pair in first["pairs"]},
            {pair[:2] for pair in second["pairs"]},
        )

    def test_generated_summaries_are_excluded_from_sampling(self) -> None:
        rows = {
            "n1": {
                "vector": [1.0, 0.0],
                "payload": {"data": "a", "generated_by": "consolidation"},
            },
            "n2": {"vector": [1.0, 0.0], "payload": {"data": "b"}},
            "n3": {"vector": [1.0, 0.0], "payload": {"data": "c"}},
        }
        with (
            mock.patch.object(consolidate, "_hot_rows", return_value=rows),
            mock.patch.object(
                consolidate,
                "active_hot",
                return_value=[{"node_id": key} for key in rows],
            ),
            mock.patch.object(consolidate, "_similarity_floor", return_value=0.9),
            mock.patch.object(graph, "add_edges", return_value=0),
        ):
            result = consolidate.sample_relations(db_path=self.db, now=NOW)

        sampled = {node for pair in result["pairs"] for node in pair[:2]}
        self.assertNotIn("n1", sampled)

    def test_pairs_below_the_floor_are_not_related(self) -> None:
        rows = {
            "n1": {"vector": [1.0, 0.0], "payload": {"data": "a"}},
            "n2": {"vector": [0.0, 1.0], "payload": {"data": "b"}},
        }
        with (
            mock.patch.object(consolidate, "_hot_rows", return_value=rows),
            mock.patch.object(consolidate, "_similarity_floor", return_value=0.9),
            mock.patch.object(
                consolidate,
                "active_hot",
                return_value=[{"node_id": "n1"}, {"node_id": "n2"}],
            ),
            mock.patch.object(graph, "add_edges", return_value=0),
        ):
            result = consolidate.sample_relations(db_path=self.db, now=NOW)

        self.assertEqual(result["pairs"], [])


class CompressTest(_Base):
    def _rows(self) -> dict[str, dict[str, Any]]:
        return {
            "n1": {"vector": [], "payload": {"data": "fact one"}},
            "n2": {"vector": [], "payload": {"data": "fact two"}},
        }

    def test_summary_is_written_with_derived_from_edges(self) -> None:
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "achat",
                mock.AsyncMock(return_value='{"summary": "merged"}'),
            ),
            mock.patch.object(
                llm_client,
                "parse_json",
                return_value={"summary": "merged", "context": "why"},
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch(
                "agent_gateway.services.memory.hot._write_memory",
                return_value={"memory_id": "new"},
            ) as write,
            mock.patch.object(graph, "add_edges") as add_edges,
        ):
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["n1", "n2"]], self._rows(), db_path=self.db
                )
            )

        self.assertEqual(written, 1)
        item = write.call_args[0][0]
        self.assertEqual(item["generated_by"], "consolidation")
        self.assertEqual(item["content"], "merged")
        self.assertEqual(write.call_args[1]["db_path"], self.db)
        edges = add_edges.call_args[0][0]
        self.assertEqual(
            {(edge[0], edge[1], edge[2]) for edge in edges},
            {("new", "n1", "derived_from"), ("new", "n2", "derived_from")},
        )

    def test_clusters_containing_generated_summaries_are_skipped(self) -> None:
        rows = self._rows()
        rows["n1"]["payload"]["generated_by"] = "consolidation"
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", mock.AsyncMock()) as chat,
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
        ):
            written = asyncio.run(
                consolidate.compress_clusters([["n1", "n2"]], rows, db_path=self.db)
            )

        self.assertEqual(written, 0)
        chat.assert_not_called()

    def test_fully_covered_cluster_is_skipped(self) -> None:
        with (
            mock.patch.object(consolidate, "_uncovered_members", return_value=[]),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", mock.AsyncMock()) as chat,
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
        ):
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["n1", "n2"]], self._rows(), db_path=self.db
                )
            )

        self.assertEqual(written, 0)
        chat.assert_not_called()

    def test_partially_covered_cluster_keeps_only_new_members(self) -> None:
        rows = {
            "n1": {"vector": [], "payload": {"data": "fact one"}},
            "n2": {"vector": [], "payload": {"data": "fact two"}},
            "n3": {"vector": [], "payload": {"data": "fact three"}},
        }
        with (
            mock.patch.object(
                consolidate, "_uncovered_members", return_value=["n2", "n3"]
            ),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "achat",
                mock.AsyncMock(return_value='{"summary": "merged"}'),
            ),
            mock.patch.object(
                llm_client,
                "parse_json",
                return_value={"summary": "merged"},
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch(
                "agent_gateway.services.memory.hot._write_memory",
                return_value={"memory_id": "new"},
            ),
            mock.patch.object(graph, "add_edges") as add_edges,
        ):
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["n1", "n2", "n3"]], rows, db_path=self.db
                )
            )

        self.assertEqual(written, 1)
        edges = add_edges.call_args[0][0]
        self.assertEqual(
            {(edge[0], edge[1]) for edge in edges},
            {("new", "n2"), ("new", "n3")},
        )

    def test_no_llm_means_no_compression(self) -> None:
        with mock.patch.object(llm_client, "is_configured", return_value=False):
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["n1", "n2"]], self._rows(), db_path=self.db
                )
            )

        self.assertEqual(written, 0)

    def test_sync_writes_run_off_event_loop(self) -> None:
        import threading

        loop_thread = threading.get_ident()
        threads: set[int] = set()

        def record() -> None:
            threads.add(threading.get_ident())

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "achat",
                mock.AsyncMock(return_value='{"summary": "merged"}'),
            ),
            mock.patch.object(
                llm_client, "parse_json", return_value={"summary": "merged"}
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(
                consolidate, "_cluster_scope", return_value="personal:alice"
            ) as scope_fn,
            mock.patch.object(
                consolidate, "_uncovered_members", return_value=["n1", "n2"]
            ) as uncovered_fn,
            mock.patch.object(
                hot, "_write_memory", return_value={"memory_id": "new"}
            ) as write_fn,
            mock.patch.object(graph, "add_edges", return_value=2) as edges_fn,
        ):

            def scope_effect(*args: Any, **kwargs: Any) -> str:
                record()
                return "personal:alice"

            def uncovered_effect(*args: Any, **kwargs: Any) -> list[str]:
                record()
                return ["n1", "n2"]

            def write_effect(*args: Any, **kwargs: Any) -> dict[str, str]:
                record()
                return {"memory_id": "new"}

            def edges_effect(*args: Any, **kwargs: Any) -> int:
                record()
                return 2

            scope_fn.side_effect = scope_effect
            uncovered_fn.side_effect = uncovered_effect
            write_fn.side_effect = write_effect
            edges_fn.side_effect = edges_effect
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["n1", "n2"]], self._rows(), db_path=self.db
                )
            )

        self.assertEqual(written, 1)
        self.assertTrue(threads)
        self.assertNotIn(loop_thread, threads)
        self.assertTrue(all(tid != loop_thread for tid in threads))

    def test_batched_compress_stops_at_batch_boundary_with_cursor(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(90)
        }
        clusters = [[f"n{i * 2}", f"n{i * 2 + 1}"] for i in range(45)]
        clock = [0.0]
        calls = 0

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            nonlocal calls
            calls += 1
            if calls == 3:
                clock[0] = 2.0
            return '{"summary": "merged"}'

        with (
            mock.patch.object(consolidate, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", side_effect=achat),
            mock.patch.object(
                llm_client, "parse_json", return_value={"summary": "merged"}
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(
                consolidate, "_cluster_scope", return_value="personal:alice"
            ),
            mock.patch.object(
                consolidate, "_uncovered_members", side_effect=lambda m, _db: m
            ),
            mock.patch(
                "agent_gateway.services.memory.hot._write_memory",
                return_value={"memory_id": "new"},
            ),
            mock.patch.object(graph, "add_edges", return_value=2),
        ):
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=1.0,
                    cluster_timeout_s=15,
                )
            )

        self.assertEqual(result["written"], 3)
        self.assertEqual(result["next_cursor"], "3")
        self.assertTrue(result["truncated"])
        self.assertTrue(result["budget_exceeded"])

    def test_single_cluster_over_timeout_warns_and_stops_batch(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(6)
        }
        clusters = [["n0", "n1"], ["n2", "n3"], ["n4", "n5"]]
        clock = [0.0]

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            clock[0] += 16.0 if calls() == 1 else 0.1
            return '{"summary": "merged"}'

        state = {"calls": 0}

        def calls() -> int:
            return state["calls"]

        async def counted(*_args: Any, **_kwargs: Any) -> str:
            state["calls"] += 1
            return await achat(*_args, **_kwargs)

        with (
            mock.patch.object(consolidate, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", side_effect=counted),
            mock.patch.object(
                llm_client, "parse_json", return_value={"summary": "merged"}
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(
                consolidate, "_cluster_scope", return_value="personal:alice"
            ),
            mock.patch.object(
                consolidate, "_uncovered_members", side_effect=lambda m, _db: m
            ),
            mock.patch(
                "agent_gateway.services.memory.hot._write_memory",
                return_value={"memory_id": "new"},
            ),
            mock.patch.object(graph, "add_edges", return_value=2),
            mock.patch.object(consolidate.logger, "warning") as warn,
        ):
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=None,
                    cluster_timeout_s=15,
                )
            )

        self.assertEqual(result["written"], 1)
        self.assertEqual(result["next_cursor"], "1")
        self.assertTrue(result["truncated"])
        self.assertTrue(warn.called)

    def _compress_patches(self, achat: Any, clock: list[float]) -> Any:
        from contextlib import ExitStack

        stack = ExitStack()
        for patcher in (
            mock.patch.object(consolidate, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", side_effect=achat),
            mock.patch.object(
                llm_client, "parse_json", return_value={"summary": "merged"}
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(
                consolidate, "_cluster_scope", return_value="personal:alice"
            ),
            mock.patch.object(
                consolidate, "_uncovered_members", side_effect=lambda m, _db: m
            ),
            mock.patch(
                "agent_gateway.services.memory.hot._write_memory",
                return_value={"memory_id": "new"},
            ),
            mock.patch.object(graph, "add_edges", return_value=2),
        ):
            stack.enter_context(patcher)
        return stack

    def test_compress_checks_deadline_before_each_cluster(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(6)
        }
        clusters = [["n0", "n1"], ["n2", "n3"], ["n4", "n5"]]
        clock = [0.0]

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            clock[0] += 0.6
            return '{"summary": "merged"}'

        with self._compress_patches(achat, clock):
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=1.0,
                    cluster_timeout_s=15,
                )
            )
        self.assertEqual(result["written"], 2)
        self.assertEqual(result["next_cursor"], "2")
        self.assertTrue(result["truncated"])
        self.assertTrue(result["budget_exceeded"])

    def test_compress_bounds_achat_with_wait_for(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(2)
        }
        clusters = [["n0", "n1"]]
        clock = [0.0]

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            await asyncio.sleep(0.5)
            return '{"summary": "merged"}'

        with self._compress_patches(achat, clock):
            started = __import__("time").monotonic()
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=None,
                    cluster_timeout_s=0.05,
                )
            )
        self.assertLess(__import__("time").monotonic() - started, 0.4)
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["next_cursor"], "0")
        self.assertTrue(result["truncated"])
        self.assertTrue(result["budget_exceeded"])

    def test_compress_expired_deadline_without_progress_requests_budget_skip(
        self,
    ) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(4)
        }
        clusters = [["n0", "n1"], ["n2", "n3"]]
        clock = [1.0]

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            return '{"summary": "merged"}'

        with self._compress_patches(achat, clock):
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=0.0,
                    cluster_timeout_s=15,
                )
            )
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["next_cursor"], "0")
        self.assertTrue(result["budget_exceeded"])
        self.assertFalse(result["truncated"])

    def test_compress_zero_progress_timeout_recomputes_remaining_budget(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(2)
        }
        clusters = [["n0", "n1"]]
        clock = [0.0]

        async def slow_achat(*_args: Any, **_kwargs: Any) -> str:
            clock[0] = 2.0
            await asyncio.sleep(0.5)
            return '{"summary": "merged"}'

        with self._compress_patches(slow_achat, clock):
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=1.0,
                    cluster_timeout_s=0.05,
                )
            )
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["next_cursor"], "0")
        self.assertTrue(result["budget_exceeded"])
        self.assertFalse(result["truncated"])

    def test_compress_nonpositive_timeout_skips_unbounded_llm_call(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(2)
        }
        clusters = [["n0", "n1"]]
        clock = [0.0]
        calls = 0

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            nonlocal calls
            calls += 1
            return '{"summary": "merged"}'

        def uncovered(members: list[str], _db: str | None) -> list[str]:
            clock[0] = 2.0
            return members

        with (
            self._compress_patches(achat, clock),
            mock.patch.object(consolidate, "_uncovered_members", side_effect=uncovered),
        ):
            result = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    deadline=1.0,
                    cluster_timeout_s=15,
                )
            )
        self.assertEqual(calls, 0)
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["next_cursor"], "0")
        self.assertTrue(result["budget_exceeded"])
        self.assertFalse(result["truncated"])

    def test_compress_batch_size_stops_and_resumes_with_cursor(self) -> None:
        rows = {
            f"n{i}": {"vector": [], "payload": {"data": f"fact {i}"}} for i in range(50)
        }
        clusters = [[f"n{i * 2}", f"n{i * 2 + 1}"] for i in range(25)]
        clock = [0.0]

        async def achat(*_args: Any, **_kwargs: Any) -> str:
            return '{"summary": "merged"}'

        with self._compress_patches(achat, clock):
            first = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters, rows, db_path=self.db, batch_size=20
                )
            )
            second = asyncio.run(
                consolidate.compress_clusters_batched(
                    clusters,
                    rows,
                    db_path=self.db,
                    batch_size=20,
                    cursor=int(first["next_cursor"]),
                )
            )
        self.assertEqual(first["written"], 20)
        self.assertEqual(first["next_cursor"], "20")
        self.assertTrue(first["truncated"])
        self.assertFalse(first["budget_exceeded"])
        self.assertEqual(second["written"], 5)
        self.assertEqual(second["next_cursor"], "25")
        self.assertFalse(second["truncated"])


class DailyTest(_Base):
    def test_daily_runs_the_stages_in_order(self) -> None:
        sampled = {
            "pairs": [("n1", "n2", 0.8)],
            "edges": 1,
            "clusters": [["n1", "n2"]],
            "rows": {},
        }
        with (
            mock.patch.object(consolidate, "score_relevance", return_value=4) as score,
            mock.patch.object(consolidate, "sample_relations", return_value=sampled),
            mock.patch.object(
                consolidate,
                "compress_clusters_batched",
                mock.AsyncMock(return_value={"written": 1}),
            ) as compress,
            mock.patch.object(
                consolidate, "merge_summaries", mock.AsyncMock(return_value=0)
            ) as merge,
        ):
            result = asyncio.run(consolidate.run_daily(db_path=self.db, now=NOW))

        score.assert_called_once()
        compress.assert_awaited_once()
        merge.assert_awaited_once()
        self.assertEqual(result["scored"], 4)
        self.assertEqual(result["pairs"], 1)
        self.assertEqual(result["edges"], 1)
        self.assertEqual(result["clusters"], 1)
        self.assertEqual(result["compressed"], {"written": 1})
        self.assertEqual(result["merged"], 0)
        self.assertNotIn("governance", result)
        self.assertIn("network", result)
        self.assertIn("synapses", result)

    def test_build_uses_brain_pair_mode_config(self) -> None:
        built = {
            "pairs": [],
            "decisions": [],
            "calls": 0,
            "budget_exhausted": False,
            "llm_skipped": False,
            "vector_unavailable": False,
        }
        build = mock.AsyncMock(return_value=built)
        with (
            mock.patch.object(consolidate, "score_relevance", return_value=0),
            mock.patch.object(
                consolidate,
                "sample_relations",
                return_value={"pairs": [], "edges": 0, "clusters": [], "rows": {}},
            ),
            mock.patch.object(
                consolidate, "compress_clusters", mock.AsyncMock(return_value=0)
            ),
            mock.patch.object(
                consolidate, "merge_summaries", mock.AsyncMock(return_value=0)
            ),
            mock.patch.object(network_build, "build_synapse_candidates", build),
            mock.patch.object(network_build, "write_bridges", return_value=0),
            mock.patch.object(network_build, "bridge_components", return_value=[]),
        ):
            asyncio.run(consolidate.run_daily(db_path=self.db, now=NOW))
        assert build.await_args is not None
        kwargs = build.await_args.kwargs
        self.assertEqual(kwargs["pair_mode"], "v3")
        self.assertEqual(kwargs["sparse_floor"], 0.0)

    def test_orphan_sweep_prefers_single_member_oldest(self) -> None:
        built = {
            "pairs": [],
            "decisions": [],
            "calls": 0,
            "llm_skipped": False,
        }
        with (
            mock.patch.object(config, "memory_neuron_orphan_sweep", return_value=50),
            mock.patch.object(
                config,
                "memory_neuron_orphan_llm_pairs",
                return_value=40,
            ),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                network_build, "orphan_neurons", return_value=["ep_x"]
            ) as orphans,
            mock.patch.object(
                network_build,
                "build_synapse_candidates",
                mock.AsyncMock(return_value=built),
            ) as build,
            mock.patch.object(network_build, "write_synapses", return_value=2),
        ):
            result = asyncio.run(
                consolidate._sweep_orphans(db_path=self.db, pair_mode="v3")
            )
        orphans.assert_called_once_with(self.db, 50, member_max=1, order="oldest")
        assert build.await_args is not None
        self.assertEqual(build.await_args.kwargs["llm_limit"], 40)
        self.assertEqual(result["llm_pairs"], 40)
        self.assertEqual(result["member_max"], 1)


class MergeBudgetTest(unittest.TestCase):
    def _groups(
        self,
        summaries: list[dict[str, Any]],
        *,
        total: int | None,
        per_episode: int | None,
    ) -> list[list[str]]:
        with (
            mock.patch.object(config, "memory_max_summaries", return_value=total),
            mock.patch.object(
                config,
                "memory_max_summaries_per_episode",
                return_value=per_episode,
            ),
        ):
            return [
                [n["node_id"] for n in group]
                for group in consolidate._merge_groups(summaries)
            ]

    def test_without_budget_nothing_is_folded(self) -> None:
        summaries = [{"node_id": f"s{i}"} for i in range(5)]

        self.assertEqual(self._groups(summaries, total=None, per_episode=None), [])

    def test_global_cap_keeps_the_newest_and_folds_the_rest(self) -> None:
        summaries = [{"node_id": f"s{i}"} for i in range(5)]

        self.assertEqual(
            self._groups(summaries, total=3, per_episode=None),
            [["s2", "s3", "s4"]],
        )

    def test_cap_of_one_folds_everything_into_a_single_summary(self) -> None:
        summaries = [{"node_id": f"s{i}"} for i in range(3)]

        self.assertEqual(
            self._groups(summaries, total=1, per_episode=None), [["s0", "s1", "s2"]]
        )

    def test_each_episode_folds_on_its_own(self) -> None:
        summaries = [
            {"node_id": "a0", "metadata": {"episode_id": "ea"}},
            {"node_id": "a1", "metadata": {"episode_id": "ea"}},
            {"node_id": "a2", "metadata": {"episode_id": "ea"}},
            {"node_id": "b0", "metadata": {"episode_id": "eb"}},
            {"node_id": "b1", "metadata": {"episode_id": "eb"}},
            {"node_id": "b2", "metadata": {"episode_id": "eb"}},
        ]

        self.assertEqual(
            self._groups(summaries, total=None, per_episode=2),
            [["a1", "a2"], ["b1", "b2"]],
        )

    def test_nodes_at_the_level_ceiling_are_not_folded_again(self) -> None:
        summaries = [
            {"node_id": "s0", "metadata": {"level": 3}},
            {"node_id": "s1", "metadata": {"level": 0}},
            {"node_id": "s2", "metadata": {"level": 0}},
        ]

        self.assertEqual(
            self._groups(summaries, total=2, per_episode=None), [["s1", "s2"]]
        )


class _FakeStoreClient:
    def __init__(self, hot: "FakeHot") -> None:
        self._hot = hot

    def set_payload(
        self, collection_name: str, payload: dict[str, Any], points: list[str]
    ) -> None:
        for point in points:
            row = self._hot.rows.get(point)
            if row is not None:
                meta = row.setdefault("metadata", {})
                meta.update(payload)


class _FakeVectorStore:
    collection_name = "hot"

    def __init__(self, hot: "FakeHot") -> None:
        self.client = _FakeStoreClient(hot)
        self._hot = hot

    def get(self, vector_id: str) -> Any:
        return self._hot.rows.get(vector_id)


class FakeHot:
    """Minimal mem0 surface used by the write path."""

    def __init__(
        self,
        rows: dict[str, Any] | None = None,
        similar: list[dict[str, Any]] | None = None,
    ) -> None:
        self.rows: dict[str, Any] = rows or {}
        self.similar: list[dict[str, Any]] = similar or []
        self.added: list[str] = []
        self.vector_store = _FakeVectorStore(self)

    def search(self, _text: str, **_kwargs: Any) -> list[dict[str, Any]]:
        return self.similar

    def get(self, memory_id: str) -> Any:
        return self.rows.get(memory_id)

    def add(self, text: str, **kwargs: Any) -> dict[str, list[dict[str, str]]]:
        memory_id = f"m{len(self.added) + 1}"
        self.added.append(memory_id)
        self.rows[memory_id] = {
            "id": memory_id,
            "memory": text,
            "metadata": dict(kwargs.get("metadata") or {}),
        }
        return {"results": [{"id": memory_id}]}


class MergeRunTest(unittest.TestCase):
    """Runs the real write path: only the vector read and the LLM are stubbed."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # The write path resolves the graph DB from GATEWAY_HOME, so the test store
        # and the production default must be the same file here.
        self._env = mock.patch.dict(os.environ, {"GATEWAY_HOME": self._tmp.name})
        self._env.start()
        for node_id in NODE_IDS:
            store.upsert_node(node_id, layer="hot", status="active")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_over_budget_summaries_fold_into_one_higher_level(self) -> None:
        hot = FakeHot()
        nodes = [{"node_id": node, "metadata": {"level": 0}} for node in NODE_IDS[:3]]
        rows = {node: {"payload": {"data": f"fact {node}"}} for node in NODE_IDS}
        self._run(hot, total=2, rows=rows, nodes=nodes)

        # The graph node, not just the mem0 metadata, must carry the new level.
        self.assertEqual(store.get_nodes(["m1"])["m1"]["metadata"]["level"], 1)
        self.assertEqual(self._archived(), {"n2", "n3"})
        edges = graph.neighbors("m1", types=("derived_from",), direction="down")
        self.assertEqual({edge["to_id"] for edge in edges}, {"n2", "n3"})

    def test_deduped_fold_keeps_the_matched_summary_active(self) -> None:
        hot = FakeHot(
            rows={
                "n2": {
                    "id": "n2",
                    "memory": "fact n2",
                    "metadata": {"status": "active", "level": 0},
                }
            },
            similar=[
                {
                    "id": "n2",
                    "memory": "fact n2",
                    "score": 0.6,
                    "score_details": {"semantic_score": 0.99},
                    "metadata": {"status": "active", "fact": "fact n2"},
                }
            ],
        )
        nodes = [{"node_id": node, "metadata": {"level": 0}} for node in NODE_IDS[:3]]
        rows = {node: {"payload": {"data": f"fact {node}"}} for node in NODE_IDS}
        self._run(hot, total=2, rows=rows, nodes=nodes)

        node = store.get_nodes(["n2"])["n2"]
        self.assertEqual(node["status"], "active")
        self.assertEqual(node["metadata"]["level"], 1)
        self.assertEqual(self._archived(), {"n3"})

    def test_budget_gap_smaller_than_two_writes_nothing(self) -> None:
        hot = FakeHot()
        nodes = [{"node_id": "n1", "metadata": {}}, {"node_id": "n2", "metadata": {}}]
        self._run(hot, total=2, nodes=nodes)

        self.assertEqual(hot.added, [])

    def test_protected_summary_is_left_out_of_the_fold(self) -> None:
        hot = FakeHot()
        nodes: list[dict[str, Any]] = [
            {"node_id": node, "metadata": {"level": 0}} for node in NODE_IDS
        ]
        nodes[1]["metadata"]["protected"] = True
        rows = {node: {"payload": {"data": f"fact {node}"}} for node in NODE_IDS}
        self._run(hot, total=2, rows=rows, nodes=nodes)

        # n1 stays as the newest slot, n2 is protected, so the fold covers n3+n4.
        self.assertEqual(self._archived(), {"n3", "n4"})
        self.assertEqual(store.get_nodes(["n2"])["n2"]["status"], "active")

    def test_fold_writes_the_new_node_to_the_given_graph(self) -> None:
        hot = FakeHot()
        nodes = [{"node_id": node, "metadata": {"level": 0}} for node in NODE_IDS[:3]]
        rows = {node: {"payload": {"data": f"fact {node}"}} for node in NODE_IDS}
        other = os.path.join(self._tmp.name, "other.sqlite")
        self._run(hot, total=2, rows=rows, nodes=nodes, db_path=other)

        self.assertIn("m1", store.get_nodes(["m1"], db_path=other))

    def _archived(self) -> set[str]:
        return {node["node_id"] for node in store.list_nodes(status="archived")}

    def _run(
        self,
        hot: FakeHot,
        *,
        total: int | None,
        per_episode: int | None = None,
        rows: dict[str, Any] | None = None,
        nodes: list[dict[str, Any]] | None = None,
        db_path: str | None = None,
    ) -> int:
        # The lifecycle write needs a live row per victim, as mem0 would have.
        for node_id in NODE_IDS:
            hot.rows.setdefault(
                node_id,
                {
                    "id": node_id,
                    "memory": f"fact {node_id}",
                    "metadata": {"status": "active"},
                },
            )
        patches = self._patch(
            hot, total=total, per_episode=per_episode, rows=rows, nodes=nodes
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            mock.patch(
                "agent_gateway.services.memory.hot.get_hot_memory",
                return_value=hot,
            ),
        ):
            return asyncio.run(consolidate.merge_summaries(db_path=db_path, now=NOW))

    def _patch(
        self,
        hot: FakeHot,
        *,
        total: int | None,
        per_episode: int | None = None,
        rows: dict[str, Any] | None = None,
        nodes: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        stack = [
            mock.patch.object(config, "memory_max_summaries", return_value=total),
            mock.patch.object(
                config,
                "memory_max_summaries_per_episode",
                return_value=per_episode,
            ),
            mock.patch.object(
                config,
                "memory_protect_importance",
                return_value=None,
            ),
            mock.patch.object(consolidate, "_summary_nodes", return_value=nodes or []),
            mock.patch.object(consolidate, "_hot_rows", return_value=rows or {}),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", mock.AsyncMock(return_value="{}")),
            mock.patch.object(
                llm_client, "parse_json", return_value={"summary": "folded"}
            ),
        ]
        return stack


class NearbyPairsTest(unittest.TestCase):
    def test_neighbour_hits_are_band_filtered_and_deduplicated(self) -> None:
        rows = {
            "a": {"vector": [1.0, 0.0]},
            "b": {"vector": [1.0, 0.0]},
            "c": {"vector": [0.0, 1.0]},
        }
        hot = mock.Mock()
        hot.vector_store.collection_name = "mem0"
        hot.vector_store.client.query_batch_points.return_value = [
            mock.Mock(
                points=[mock.Mock(id="b", score=0.6), mock.Mock(id="c", score=0.2)]
            ),
            mock.Mock(points=[mock.Mock(id="a", score=0.6)]),
        ]
        with mock.patch(
            "agent_gateway.core.runtime_state.get_hot_memory", return_value=hot
        ):
            pairs = consolidate._nearby_band_pairs(["a", "b", "c"], rows, 0.4, 0.75, 10)

        self.assertEqual(pairs, [(0.6, "a", "b")])

    def test_missing_hot_layer_falls_back(self) -> None:
        self.assertIsNone(
            consolidate._nearby_band_pairs(
                ["a", "b"], {"a": {}, "b": {}}, 0.4, 0.75, 10
            )
        )


class ProtectedTest(unittest.TestCase):
    def test_protected_flag_wins(self) -> None:
        self.assertTrue(consolidate._is_protected({"protected": True}, None))
        self.assertTrue(consolidate._is_protected({"metadata": {"protected": True}}, 9))

    def test_importance_threshold_is_optional(self) -> None:
        self.assertFalse(consolidate._is_protected({"importance": 10}, None))
        self.assertTrue(consolidate._is_protected({"importance": 10}, 8))
        self.assertFalse(consolidate._is_protected({"importance": 5}, 8))


class DryRunTest(unittest.TestCase):
    def test_dry_run_reports_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            db = os.path.join(root, "graph.sqlite")
            rows = {
                "n1": {"vector": [1.0, 0.0], "payload": {"data": "a"}},
                "n2": {"vector": [1.0, 0.0], "payload": {"data": "b"}},
            }
            with (
                mock.patch.object(llm_client, "is_configured", return_value=True),
                mock.patch.object(
                    consolidate,
                    "active_hot",
                    return_value=[{"node_id": "n1"}, {"node_id": "n2"}],
                ),
                mock.patch.object(consolidate, "_hot_rows", return_value=rows),
                mock.patch.object(
                    consolidate,
                    "_candidate_pairs",
                    mock.AsyncMock(return_value=[(0.6, "n1", "n2")]),
                ),
                mock.patch(
                    "agent_gateway.services.memory.hot._check_consistency",
                    new=mock.AsyncMock(
                        return_value=[
                            {
                                "id": "n2",
                                "relation": "contradiction",
                                "confidence": 1.0,
                                "reason": "x",
                            }
                        ]
                    ),
                ),
                mock.patch.object(graph, "add_edge") as add_edge,
                mock.patch(
                    "agent_gateway.services.memory.hot._supersede_older"
                ) as supersede,
            ):
                result = asyncio.run(
                    consolidate.detect_contradictions(db_path=db, now=NOW, dry_run=True)
                )

        self.assertEqual(result["disputes"], 0)
        self.assertEqual(len(result["review"]), 1)
        add_edge.assert_not_called()
        supersede.assert_not_called()


class UncoveredMembersTest(_Base):
    def test_member_linked_to_a_summary_is_dropped(self) -> None:
        store.upsert_node(
            "sum",
            layer="hot",
            status="active",
            metadata={"generated_by": "consolidation"},
            db_path=self.db,
        )
        graph.add_edge("sum", "n1", "derived_from", db_path=self.db)

        self.assertEqual(consolidate._uncovered_members(["n1", "n2"], self.db), ["n2"])

    def test_plain_memories_are_all_uncovered(self) -> None:
        self.assertEqual(
            consolidate._uncovered_members(["n1", "n2"], self.db), ["n1", "n2"]
        )


class ProtectedCandidateTest(_Base):
    def test_protected_nodes_never_reach_the_judge(self) -> None:
        rows = {
            "n1": {"vector": [1.0, 0.0], "payload": {"data": "a", "protected": True}},
            "n2": {"vector": [1.0, 0.0], "payload": {"data": "b"}},
        }
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                consolidate,
                "active_hot",
                return_value=[{"node_id": "n1"}, {"node_id": "n2"}],
            ),
            mock.patch.object(consolidate, "_hot_rows", return_value=rows),
            mock.patch.object(
                consolidate,
                "_candidate_pairs",
                mock.AsyncMock(return_value=[]),
            ) as candidates,
            mock.patch(
                "agent_gateway.services.memory.hot._check_consistency",
                new=mock.AsyncMock(return_value=[]),
            ) as judge,
        ):
            asyncio.run(consolidate.detect_contradictions(db_path=self.db, now=NOW))

        assert candidates.await_args is not None
        self.assertEqual(candidates.await_args.args[0], ["n2"])
        judge.assert_not_awaited()


class ContradictionSkipTest(_Base):
    def test_pairs_with_a_dispute_edge_are_not_judged_again(self) -> None:
        rows = {
            "n1": {"vector": [1.0, 0.0], "payload": {"data": "fact one"}},
            "n2": {"vector": [0.7, 0.7], "payload": {"data": "fact two"}},
        }
        graph.add_edge("n1", "n2", "disputes", db_path=self.db)
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                consolidate,
                "active_hot",
                return_value=[{"node_id": "n1"}, {"node_id": "n2"}],
            ),
            mock.patch.object(consolidate, "_hot_rows", return_value=rows),
            mock.patch(
                "agent_gateway.services.memory.hot._check_consistency",
                new=mock.AsyncMock(return_value=[]),
            ) as judge,
        ):
            result = asyncio.run(
                consolidate.detect_contradictions(db_path=self.db, now=NOW)
            )

        judge.assert_not_awaited()
        self.assertEqual(result, {"pairs": 1, "disputes": 0, "ltd": 0})


class SupersedeJudgeTest(_Base):
    def _run(
        self, verdict: dict[str, Any] | None, *, dry_run: bool = False
    ) -> tuple[dict[str, Any], mock.Mock, mock.Mock, mock.Mock]:
        rows = {
            "n1": {"vector": [1.0, 0.0], "payload": {"data": "fact one"}},
            "n2": {"vector": [0.7, 0.7], "payload": {"data": "fact two"}},
        }
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                consolidate,
                "active_hot",
                return_value=[{"node_id": "n1"}, {"node_id": "n2"}],
            ),
            mock.patch.object(consolidate, "_hot_rows", return_value=rows),
            mock.patch.object(
                consolidate,
                "_candidate_pairs",
                mock.AsyncMock(return_value=[(0.6, "n1", "n2")]),
            ),
            mock.patch(
                "agent_gateway.services.memory.hot._check_consistency",
                new=mock.AsyncMock(return_value=[verdict] if verdict else []),
            ),
            mock.patch.object(graph, "add_edge") as add_edge,
            mock.patch(
                "agent_gateway.services.memory.hot._supersede_target_ids"
            ) as supersede,
            mock.patch("agent_gateway.services.memory.hot._supersede_older") as older,
            mock.patch("agent_gateway.services.memory.strength.apply_ltd"),
        ):
            result = asyncio.run(
                consolidate.detect_contradictions(
                    db_path=self.db, now=NOW, dry_run=dry_run
                )
            )
        return result, add_edge, supersede, older

    def test_supersedes_retires_right_by_left_without_dispute(self) -> None:
        result, add_edge, supersede, older = self._run(
            {
                "id": "n2",
                "relation": "supersedes",
                "confidence": 1.0,
                "reason": "newer fact replaces older",
            }
        )
        supersede.assert_called_once()
        args = supersede.call_args.args
        self.assertEqual(args[:2], (["n2"], "n1"))
        add_edge.assert_not_called()
        older.assert_not_called()
        self.assertEqual(result, {"pairs": 1, "disputes": 0, "ltd": 0})

    def test_low_or_missing_confidence_supersedes_is_ignored(self) -> None:
        for verdict in (
            {"id": "n2", "relation": "supersedes", "confidence": 0.5},
            {"id": "n2", "relation": "supersedes"},
        ):
            _, add_edge, supersede, older = self._run(verdict)
            supersede.assert_not_called()
            add_edge.assert_not_called()
            older.assert_not_called()

    def test_contradiction_keeps_dispute_and_older_retire_path(
        self,
    ) -> None:
        result, add_edge, supersede, older = self._run(
            {
                "id": "n2",
                "relation": "contradiction",
                "confidence": 1.0,
                "reason": "conflicts",
            }
        )
        add_edge.assert_called_once()
        args = add_edge.call_args.args
        self.assertEqual(args[:3], ("n1", "n2", "disputes"))
        older.assert_called_once()
        supersede.assert_not_called()
        self.assertEqual(result, {"pairs": 1, "disputes": 1, "ltd": 2})


class WeeklyTest(_Base):
    def test_dry_run_skips_forgetting_and_vacuum(self) -> None:
        with (
            mock.patch.object(
                consolidate,
                "detect_contradictions",
                mock.AsyncMock(return_value={"pairs": 0, "disputes": 0}),
            ),
            mock.patch.object(consolidate, "forget_expired") as forget,
            mock.patch.object(store, "vacuum") as vacuum,
        ):
            result = asyncio.run(
                consolidate.run_weekly(db_path=self.db, now=NOW, dry_run=True)
            )

        forget.assert_not_called()
        vacuum.assert_not_called()
        self.assertEqual(result["archived"], 0)

    def test_weekly_combines_disputes_and_forgetting(self) -> None:
        with (
            mock.patch.object(
                consolidate,
                "detect_contradictions",
                mock.AsyncMock(return_value={"pairs": 2, "disputes": 1}),
            ),
            mock.patch.object(consolidate, "forget_expired", return_value=3),
        ):
            result = asyncio.run(consolidate.run_weekly(db_path=self.db, now=NOW))

        self.assertEqual(result["disputes"], {"pairs": 2, "disputes": 1})
        self.assertEqual(result["archived"], 3)
        self.assertIn("network", result)


class OrphanSweepTest(_Base):
    def test_skips_without_llm(self) -> None:
        with mock.patch.object(llm_client, "is_configured", return_value=False):
            result = asyncio.run(
                consolidate._sweep_orphans(db_path=self.db, pair_mode="v3")
            )
        self.assertEqual(result, {"skipped": "llm_unavailable"})

    def test_skips_when_disabled(self) -> None:
        with mock.patch.object(config, "memory_neuron_orphan_sweep", return_value=0):
            result = asyncio.run(
                consolidate._sweep_orphans(db_path=self.db, pair_mode="v3")
            )
        self.assertEqual(result, {"skipped": "disabled"})


if __name__ == "__main__":
    unittest.main()
