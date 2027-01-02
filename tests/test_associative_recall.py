"""Tests for associative recall: spreading, scoring, reinforcement and output."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Protocol
from unittest import mock

import numpy as np

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    buffer,
    network,
    network_build,
    store,
    strength,
)
from agent_gateway.services.retrieval import tuning  # noqa: E402
from agent_gateway.services.retrieval.arms import associative  # noqa: E402
from agent_gateway.services.retrieval.types import RetrievedItem  # noqa: E402

VECTORS = {
    "a1": [1.0, 0.0],
    "b1": [0.95, 0.05],
    "b2": [0.9, 0.1],
    "c1": [0.95, 0.05],
    "c2": [0.9, 0.1],
    "d1": [0.0, 1.0],
}


class _Point:
    def __init__(
        self, point_id: str, vector: list[float], payload: dict[str, Any]
    ) -> None:
        self.id = point_id
        self.vector = vector
        self.payload = payload


class _Client:
    def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        with_payload: bool,
        with_vectors: bool,
    ) -> list[_Point]:
        return [
            _Point(point_id, VECTORS[point_id], {"data": point_id})
            for point_id in ids
            if point_id in VECTORS
        ]


class _RetrieverClient(Protocol):
    def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        with_payload: bool,
        with_vectors: bool,
    ) -> list[_Point]: ...


class _VectorStore:
    def __init__(self) -> None:
        self.client: _RetrieverClient = _Client()
        self.collection_name = "mem0"


class _Hot:
    def __init__(self) -> None:
        self.vector_store = _VectorStore()


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        for node_id, episode in (
            ("a1", "ep_a"),
            ("b1", "ep_b"),
            ("b2", "ep_b"),
            ("c1", "ep_c"),
            ("c2", "ep_c"),
            ("d1", "ep_d"),
        ):
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                title=node_id,
                metadata={"episode_id": episode, "fact": node_id},
                db_path=self.db,
            )
        network_build.migrate_network(db_path=self.db, apply=True)
        network.upsert_synapse(
            {"from_neuron": "ep_a", "to_neuron": "ep_b", "weight": 0.9},
            db_path=self.db,
        )
        network.upsert_synapse(
            {"from_neuron": "ep_b", "to_neuron": "ep_c", "weight": 0.9},
            db_path=self.db,
        )
        network.upsert_synapse(
            {"from_neuron": "ep_a", "to_neuron": "ep_d", "weight": 0.2},
            db_path=self.db,
        )
        self.hot = _Hot()

    def tearDown(self) -> None:
        self._tmp.cleanup()


class SpreadTest(_Base):
    def test_strong_chain_reaches_and_weak_chain_fades(self) -> None:
        result = associative.spread(
            [
                {
                    "memory_id": "a1",
                    "neuron_id": "ep_a",
                    "activation": 0.6,
                }
            ],
            db_path=self.db,
            depth=3,
            beam=5,
            floor=0.15,
        )
        by_id = {item["neuron_id"]: item for item in result["activated"]}
        self.assertGreater(by_id["ep_b"]["activation"], by_id["ep_c"]["activation"])
        self.assertNotIn("ep_d", by_id)
        self.assertEqual(len(by_id["ep_c"]["path"]), 3)
        self.assertFalse(result["truncated"])

    def test_stronger_second_path_wins_over_first_reach(self) -> None:
        network.upsert_synapse(
            {"from_neuron": "x", "to_neuron": "z", "weight": 0.3},
            db_path=self.db,
        )
        network.upsert_synapse(
            {"from_neuron": "x", "to_neuron": "y", "weight": 1.0},
            db_path=self.db,
        )
        network.upsert_synapse(
            {"from_neuron": "y", "to_neuron": "z", "weight": 1.0},
            db_path=self.db,
        )
        result = associative.spread(
            [{"neuron_id": "x", "activation": 1.0}],
            db_path=self.db,
            depth=2,
            beam=5,
            floor=0.0,
        )
        by_id = {item["neuron_id"]: item["activation"] for item in result["activated"]}
        hop = associative.hop_decay() * associative.neighbor_heat_factor()
        self.assertAlmostEqual(by_id["z"], hop**2, places=4)

    def test_visited_cap_truncates(self) -> None:
        result = associative.spread(
            [{"neuron_id": "ep_a", "activation": 1.0}],
            db_path=self.db,
            depth=3,
            beam=5,
            floor=0.0,
            visited_cap=2,
        )
        self.assertTrue(result["truncated"])
        self.assertLessEqual(result["visited"], 2)


class ScoreTest(_Base):
    def test_tier_penalty_and_archive_filter(self) -> None:
        network.upsert_activation(
            "b1", {"tier": "warm", "strength": 0.3}, db_path=self.db
        )
        network.upsert_activation(
            "c1", {"tier": "archive", "strength": 0.1}, db_path=self.db
        )
        activated = [
            {"neuron_id": "ep_b", "activation": 0.4, "path": [{"neuron": "ep_a"}]},
            {"neuron_id": "ep_c", "activation": 0.4, "path": [{"neuron": "ep_a"}]},
        ]
        items = associative.score_members(
            activated,
            np.asarray([1.0, 0.0]),
            min_score=0.1,
            hot=self.hot,
            db_path=self.db,
        )
        by_id = {item.id: item for item in items}
        self.assertIn("b1", by_id)
        self.assertNotIn("c1", by_id)
        warm = by_id["b1"]
        self.assertGreater(warm.score, 0.1)
        self.assertEqual(warm.match_kind, "associated")
        self.assertEqual(warm.extra["neuron_id"], "ep_b")
        self.assertEqual(warm.extra["hops"], 0)

        included = associative.score_members(
            activated,
            np.asarray([1.0, 0.0]),
            min_score=0.1,
            hot=self.hot,
            include_archived=True,
            db_path=self.db,
        )
        self.assertIn("c1", {item.id for item in included})

    def test_exclude_drops_already_returned_members(self) -> None:
        activated = [
            {"neuron_id": "ep_a", "activation": 0.6, "path": [{"neuron": "ep_a"}]},
        ]
        items = associative.score_members(
            activated,
            np.asarray([1.0, 0.0]),
            min_score=0.1,
            hot=self.hot,
            exclude={"a1"},
            db_path=self.db,
        )
        self.assertNotIn("a1", {item.id for item in items})


class ReinforceTest(_Base):
    def test_reinforce_after_recall_updates_memory_and_path(self) -> None:
        network.upsert_activation(
            "a1", {"strength": 0.2, "tier": "active"}, db_path=self.db
        )
        link = network.synapses_of("ep_a", db_path=self.db)[0]
        before = link["weight"]
        items = [
            {
                "id": "a1",
                "path": [
                    {"memory": "a1", "neuron": "ep_a"},
                    {
                        "synapse_id": link["synapse_id"],
                        "from": "ep_a",
                        "to": "ep_b",
                        "weight": before,
                    },
                ],
            }
        ]
        result = strength.reinforce_after_recall(items, db_path=self.db)
        self.assertEqual(result, {"memories": 1, "synapses": 1})
        activation = network.get_activation("a1", db_path=self.db)
        assert activation is not None
        self.assertGreater(activation["strength"], 0.2)
        after = network.synapses_of("ep_a", db_path=self.db)[0]["weight"]
        self.assertGreater(after, before)

    def test_disabled_skips_reinforcement(self) -> None:
        before = network.get_activation("a1", db_path=self.db)
        with mock.patch.object(config, "memory_neuron_enabled", return_value=False):
            result = strength.reinforce_after_recall([{"id": "a1"}], db_path=self.db)
        self.assertEqual(result, {"memories": 0, "synapses": 0})
        self.assertEqual(network.get_activation("a1", db_path=self.db), before)


class OutputTest(unittest.TestCase):
    def test_result_exposes_path_and_hops(self) -> None:
        item = RetrievedItem(
            id="m1",
            kind="memory",
            score=0.8,
            score_kind="dense",
            content="x",
            layer="hot",
            match_kind="associated",
            extra={
                "path": [{"neuron": "ep_a"}, {"neuron": "ep_b"}],
                "hops": 1,
                "neuron_id": "ep_b",
                "activation": 0.4,
            },
        )
        result = item.to_result()
        self.assertEqual(result["neuron_id"], "ep_b")
        self.assertEqual(result["hops"], 1)
        self.assertEqual(len(result["path"]), 2)


class SwitchTest(_Base):
    def test_disabled_returns_empty(self) -> None:
        with mock.patch.object(config, "memory_neuron_enabled", return_value=False):
            result = associative.associative_expand(
                mock.Mock(text="query", root_text="query"),
                [],
                {},
                hot=self.hot,
                db_path=self.db,
            )
        self.assertEqual(result, [])


class SoftSeedDbPathTest(_Base):
    def test_soft_seeds_resolve_in_given_db(self) -> None:
        default_db = os.path.join(self._tmp.name, "default.sqlite")

        class Hot:
            def search(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
                return [{"id": "a1", "score": 0.9}]

        with mock.patch.object(store, "graph_db_path", return_value=Path(default_db)):
            seeds = associative.soft_seeds(
                mock.Mock(text="x"), hot=Hot(), exclude=set(), db_path=self.db
            )
        self.assertEqual(seeds[0]["neuron_id"], "ep_a")


class PruningTest(_Base):
    def test_score_members_caps_activated_neurons(self) -> None:
        activated = [
            {"neuron_id": f"ep_{i}", "activation": 0.9, "path": []} for i in range(40)
        ]
        seen: list[list[str]] = []

        def _members(ids: list[str], **_kwargs: Any) -> dict[str, Any]:
            seen.append(ids)
            return {nid: [] for nid in ids}

        with (
            mock.patch.object(network, "members_of_many", side_effect=_members),
            mock.patch.object(associative, "_points", return_value={}),
            mock.patch.object(network, "activations", return_value={}),
        ):
            associative.score_members(
                activated,
                np.asarray([1.0, 0.0]),
                min_score=0.1,
                hot=self.hot,
                db_path=self.db,
            )
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 30)
        self.assertEqual(seen[0], [f"ep_{i}" for i in range(30)])

        with (
            mock.patch.object(
                tuning,
                "int_value",
                side_effect=lambda key, default, **kw: (
                    5 if key == "associative.maxActivatedNeurons" else default
                ),
            ),
            mock.patch.object(network, "members_of_many", side_effect=_members),
            mock.patch.object(associative, "_points", return_value={}),
            mock.patch.object(network, "activations", return_value={}),
        ):
            associative.score_members(
                activated,
                np.asarray([1.0, 0.0]),
                min_score=0.1,
                hot=self.hot,
                db_path=self.db,
            )
        self.assertEqual(len(seen[-1]), 5)


class TwoPhaseRetrieveTest(_Base):
    def test_payload_first_then_vector_for_survivors_only(self) -> None:
        calls: list[tuple[bool, bool, list[str]]] = []
        payloads: dict[str, dict[str, Any]] = {
            "a1": {"data": "a1", "status": "active"},
            "b1": {"data": "b1", "status": "active", "archived": True},
            "b2": {"data": "b2", "status": "archived"},
            "c1": {"data": "c1", "status": "active"},
        }

        class _Client:
            def retrieve(
                self,
                collection_name: str,
                ids: list[str],
                with_payload: bool,
                with_vectors: bool,
            ) -> list[_Point]:
                calls.append((with_payload, with_vectors, list(ids)))
                if with_vectors:
                    return [
                        _Point(point_id, VECTORS[point_id], payloads[point_id])
                        for point_id in ids
                        if point_id in VECTORS
                    ]
                return [
                    _Point(point_id, [], payloads[point_id])
                    for point_id in ids
                    if point_id in payloads
                ]

        hot = _Hot()
        hot.vector_store.client = _Client()
        activated = [
            {"neuron_id": "ep_a", "activation": 0.5, "path": []},
            {"neuron_id": "ep_b", "activation": 0.5, "path": []},
            {"neuron_id": "ep_c", "activation": 0.5, "path": []},
        ]
        items = associative.score_members(
            activated, np.asarray([1.0, 0.0]), min_score=0.1, hot=hot, db_path=self.db
        )
        self.assertEqual({item.id for item in items}, {"a1", "c1"})
        self.assertTrue(all(not with_vectors for _, with_vectors, _ in calls[:1]))
        vector_calls = [call for call in calls if call[1]]
        self.assertTrue(1 <= len(vector_calls) <= 2)
        self.assertEqual(
            sorted({pid for _, _, ids in vector_calls for pid in ids}), ["a1", "c1"]
        )


class ReadOnlyPathTest(_Base):
    def test_read_paths_open_readonly_connections(self) -> None:
        from agent_gateway.services.memory import attractor, buffer, store

        original = store.connect
        flags: list[bool] = []

        def _counting(*args: Any, **kwargs: Any) -> Any:
            flags.append(bool(kwargs.get("readonly")))
            return original(*args, **kwargs)

        with mock.patch.object(store, "connect", side_effect=_counting):
            associative.spread(
                [{"memory_id": "a1", "neuron_id": "ep_a", "activation": 0.9}],
                db_path=self.db,
            )
            network.activations(["a1", "b1"], db_path=self.db)
            buffer.read(db_path=self.db)
            attractor._degrees(db_path=self.db)
        self.assertTrue(flags)
        self.assertTrue(all(flags), f"non-readonly connections: {flags}")

    def test_writeback_gives_up_after_lock_wait(self) -> None:
        from agent_gateway.services.memory import buffer

        blocker = __import__("sqlite3").connect(self.db, timeout=0.1)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.object(buffer, "_lock_timeout", return_value=0.2):
                with mock.patch.object(buffer.logger, "warning") as warning:
                    written = buffer.writeback(
                        [{"neuron_id": "ep_a", "activation": 0.5}], db_path=self.db
                    )
            self.assertEqual(written, 0)
            self.assertTrue(warning.called)
            self.assertIn("locked", str(warning.call_args[0][0]).lower())
        finally:
            blocker.rollback()
            blocker.close()


class TimingTest(_Base):
    def test_associative_expand_records_eleven_stages(self) -> None:
        stages = (
            "embed",
            "hard_seeds",
            "soft_seeds",
            "buffer_read",
            "spread",
            "attractor",
            "buffer_writeback",
            "members_query",
            "qdrant_retrieve",
            "activations",
            "score",
        )
        detail: dict[str, float] = {}

        def _slow(value: Any) -> Callable[..., Any]:
            def _run(*_args: Any, **_kwargs: Any) -> Any:
                time.sleep(0.002)
                return value

            return _run

        with (
            mock.patch.object(
                server_embed,
                "embed_query",
                return_value=np.asarray([1.0, 0.0]),
            ),
            mock.patch.object(network, "neuron_of", return_value="ep_a"),
            mock.patch.object(associative, "soft_seeds", side_effect=_slow([])),
            mock.patch.object(buffer, "read", side_effect=_slow({})),
            mock.patch.object(
                associative,
                "spread",
                side_effect=_slow({"activated": [], "visited": 0, "truncated": False}),
            ),
            mock.patch.object(
                associative, "_refine", side_effect=_slow({"activated": []})
            ),
            mock.patch.object(buffer, "writeback", side_effect=_slow(0)),
            mock.patch.object(
                associative,
                "score_members",
                side_effect=lambda *a, **kw: [
                    associative._timed_expand(stage, detail, _slow(None))
                    for stage in (
                        "members_query",
                        "qdrant_retrieve",
                        "activations",
                        "score",
                    )
                ],
            ),
        ):
            started = time.perf_counter()
            associative.associative_expand(
                mock.Mock(text="query", root_text="query"),
                [
                    RetrievedItem(
                        id="a1",
                        kind="memory",
                        score=0.9,
                        score_kind="dense",
                        content="a1",
                        layer="hot",
                        extra={},
                    )
                ],
                {},
                hot=self.hot,
                db_path=self.db,
                timings=detail,
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(set(detail), set(stages))
        self.assertLess(abs(sum(detail.values()) - elapsed_ms) / elapsed_ms, 0.05)


if __name__ == "__main__":
    unittest.main()
