"""Recall latency: payload patches, parallel anchors, parallel expansion."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock

import numpy as np

_QDRANT = tempfile.mkdtemp(prefix="recall-latency-")
atexit.register(shutil.rmtree, _QDRANT, True)
os.environ.setdefault("QDRANT_PATH", _QDRANT)

from mem0.embeddings.fastembed import FastEmbedEmbedding  # noqa: E402

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core import runtime_state as server_state  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.memory import anchor_recall as memory_anchor_recall  # noqa: E402
from agent_gateway.services.memory import anchors as memory_anchors  # noqa: E402
from agent_gateway.services.memory import hot as memory_hot  # noqa: E402
from agent_gateway.services.retrieval.arms import recall as recall_arms  # noqa: E402
from agent_gateway.services.retrieval.types import (  # noqa: E402
    Query,
    RetrievedItem,
)


class _Record:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload


class MetadataPatchTest(unittest.TestCase):
    def test_update_metadata_patches_payload_without_re_embedding(self) -> None:
        store = mock.Mock()
        store.collection_name = "hot_points"
        store.get.return_value = _Record({"access_count": 2, "user_id": "u1"})
        hot = mock.Mock()
        hot.vector_store = store
        with mock.patch.object(memory_hot, "get_hot_memory", return_value=hot):
            ok = memory_hot._update_metadata("m1", {"access_count": 3, "user_id": "u2"})
        self.assertTrue(ok)
        hot.update.assert_not_called()
        kwargs = store.client.set_payload.call_args.kwargs
        self.assertEqual(kwargs["collection_name"], "hot_points")
        self.assertEqual(kwargs["points"], ["m1"])
        payload = kwargs["payload"]
        self.assertEqual(payload["access_count"], 3)
        self.assertNotIn("user_id", payload)
        self.assertIn("updated_at", payload)

    def test_update_metadata_missing_point_returns_false(self) -> None:
        store = mock.Mock()
        store.get.return_value = None
        hot = mock.Mock()
        hot.vector_store = store
        with mock.patch.object(memory_hot, "get_hot_memory", return_value=hot):
            self.assertFalse(memory_hot._update_metadata("missing", {"a": 1}))
        store.client.set_payload.assert_not_called()

    def test_update_metadata_without_vector_store_returns_false(self) -> None:
        hot = mock.Mock()
        hot.vector_store = None
        with mock.patch.object(memory_hot, "get_hot_memory", return_value=hot):
            self.assertFalse(memory_hot._update_metadata("m1", {"a": 1}))
        hot.update.assert_not_called()

    def test_search_embedding_reuses_shared_query_cache(self) -> None:
        instance = object.__new__(FastEmbedEmbedding)
        cached = np.array([0.5, 1.0], dtype=np.float32)
        with mock.patch.object(memory_hot, "embed_query", return_value=cached) as embed:
            vector = instance.embed("line one\nline two", "search")
        embed.assert_called_once_with("line one line two")
        self.assertEqual(vector, [0.5, 1.0])

    def test_processed_bit_patches_active_point_without_hot_update(self) -> None:
        store = mock.Mock()
        store.collection_name = "hot_points"
        store.get.return_value = _Record({"processed": 0})
        hot = mock.Mock()
        hot.vector_store = store
        hot.get.return_value = {"metadata": {"processed": 0}}
        with mock.patch.object(memory_hot, "get_hot_memory", return_value=hot):
            self.assertTrue(memory_hot.set_processed_bit("m1", 0, 1))
        hot.update.assert_not_called()
        payload = store.client.set_payload.call_args.kwargs["payload"]
        self.assertEqual(payload["processed"], 1)


class AnchorParallelTest(unittest.TestCase):
    def _pipeline_output(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "results": [{"id": "a", "content": "short"}],
            "candidates": [],
            "related": [],
            "count": 1,
            "related_count": 0,
            "trace_id": "t1",
        }

    def _call(self) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            result = await server_recall_tools._handle_recall(
                {"keywords": ["q"], "max_chars": 4000}
            )
            data: dict[str, Any] = json.loads(result[0].text)
            return data

        with bind_tenant_context(TenantContext.default_local()):
            return asyncio.run(_run())

    def test_anchor_stage_starts_with_pipeline(self) -> None:
        pipeline_started = threading.Event()
        anchors_started = threading.Event()
        pipeline = mock.Mock()

        def run_query(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            pipeline_started.set()
            if not anchors_started.wait(2.0):
                raise AssertionError("anchors did not start in parallel")
            return self._pipeline_output()

        def ensure(*_args: Any, **_kwargs: Any) -> str:
            if not pipeline_started.wait(2.0):
                raise AssertionError("pipeline did not start in parallel")
            anchors_started.set()
            return "self"

        pipeline.run_query.side_effect = run_query
        with (
            mock.patch.object(
                server_recall_tools, "_build_recall_pipeline", return_value=pipeline
            ),
            mock.patch.object(
                server_memory, "ensure_hot_memory", mock.AsyncMock(return_value=True)
            ),
            mock.patch.object(
                server_recall_tools, "memory_neuron_eval_freeze", return_value=True
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_chars",
                return_value=2000,
            ),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_anchors",
                return_value=3,
            ),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_related",
                return_value=3,
            ),
            mock.patch.object(config, "memory_anchors_fuzzy_match", return_value=False),
            mock.patch.object(config, "memory_anchors_fuzzy_floor", return_value=0.5),
            mock.patch.object(
                memory_anchors, "ensure_default_anchors", side_effect=ensure
            ),
            mock.patch.object(
                memory_anchor_recall, "recall_anchors", return_value=([], 0)
            ),
        ):
            data = self._call()
        self.assertTrue(pipeline_started.is_set())
        self.assertTrue(anchors_started.is_set())
        self.assertEqual([row["id"] for row in data["results"]], ["a"])

    def test_anchor_failure_degrades_without_losing_results(self) -> None:
        pipeline = mock.Mock()
        pipeline.run_query.return_value = self._pipeline_output()
        with (
            mock.patch.object(
                server_recall_tools, "_build_recall_pipeline", return_value=pipeline
            ),
            mock.patch.object(
                server_memory, "ensure_hot_memory", mock.AsyncMock(return_value=True)
            ),
            mock.patch.object(
                server_recall_tools, "memory_neuron_eval_freeze", return_value=True
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_chars",
                return_value=2000,
            ),
            mock.patch.object(
                memory_anchors, "ensure_default_anchors", return_value="self"
            ),
            mock.patch.object(
                memory_anchor_recall,
                "recall_anchors",
                side_effect=RuntimeError("boom"),
            ),
        ):
            data = self._call()
        self.assertEqual([row["id"] for row in data["results"]], ["a"])
        self.assertEqual(data["anchors"], [])


class ExpandParallelTest(unittest.TestCase):
    def test_empty_items_returns_empty_without_embedding(self) -> None:
        with mock.patch.object(server_embed, "embed_query") as embed:
            self.assertEqual(recall_arms.expand_episodes(Query(text="q"), []), [])
        embed.assert_not_called()

    def test_sub_expansions_run_in_parallel_and_keep_order(self) -> None:
        barrier = threading.Barrier(4, timeout=2.0)

        def item(item_id: str, score: float, heat: float) -> RetrievedItem:
            return RetrievedItem(
                id=item_id,
                kind="memory",
                score=score,
                score_kind="dense",
                content=item_id,
                layer="hot",
                extra={"heat_score": heat},
            )

        def hot_expand(*_args: Any, **_kwargs: Any) -> list[RetrievedItem]:
            barrier.wait()
            return [item("hot", 0.4, 1.0)]

        def cold_expand(*_args: Any, **_kwargs: Any) -> list[RetrievedItem]:
            barrier.wait()
            return [item("cold", 0.5, 0.5)]

        def edge_expand(*_args: Any, **_kwargs: Any) -> list[RetrievedItem]:
            barrier.wait()
            return [item("edge", 0.6, 0.5)]

        def assoc_expand(*_args: Any, **_kwargs: Any) -> list[RetrievedItem]:
            barrier.wait()
            return [item("assoc", 0.7, 0.5)]

        seed = item("seed", 0.9, 0.5)
        with (
            mock.patch.object(recall_arms, "_expand_hot", side_effect=hot_expand),
            mock.patch.object(recall_arms, "_expand_cold", side_effect=cold_expand),
            mock.patch.object(recall_arms, "_expand_edges", side_effect=edge_expand),
            mock.patch.object(
                recall_arms, "_associative_expand", side_effect=assoc_expand
            ),
            mock.patch.object(server_embed, "embed_query", return_value=None),
            mock.patch.object(server_state, "get_hot_memory", return_value=object()),
            mock.patch.object(server_state, "get_qdrant", return_value=object()),
            mock.patch.object(
                recall_arms, "floors_for", return_value={"expanded": 0.5}
            ),
        ):
            combined = recall_arms.expand_episodes(Query(text="q"), [seed])
        self.assertEqual([row.id for row in combined], ["assoc", "edge", "cold", "hot"])

    def test_expand_breakdown_records_five_stages(self) -> None:
        from agent_gateway.core import trace_context

        seed = RetrievedItem(
            id="seed",
            kind="memory",
            score=0.9,
            score_kind="dense",
            content="seed",
            layer="hot",
            extra={"heat_score": 0.5},
        )
        with (
            mock.patch.object(recall_arms, "_expand_hot", return_value=[]),
            mock.patch.object(recall_arms, "_expand_cold", return_value=[]),
            mock.patch.object(recall_arms, "_expand_edges", return_value=[]),
            mock.patch.object(recall_arms, "_associative_expand", return_value=[]),
            mock.patch.object(server_embed, "embed_query", return_value=None),
            mock.patch.object(server_state, "get_hot_memory", return_value=object()),
            mock.patch.object(server_state, "get_qdrant", return_value=object()),
            mock.patch.object(
                recall_arms, "floors_for", return_value={"expanded": 0.5}
            ),
        ):
            recall_arms.expand_episodes(Query(text="q"), [seed])
        breakdown = trace_context.get_expand_breakdown()
        self.assertEqual(
            set(breakdown),
            {"embed", "hot", "cold", "edges", "associated", "associated_detail"},
        )
        self.assertTrue(
            all(
                isinstance(v, float) and v >= 0
                for v in breakdown.values()
                if not isinstance(v, dict)
            )
        )

    def test_expand_breakdown_propagates_associated_detail(self) -> None:
        from agent_gateway.core import trace_context
        from agent_gateway.services.retrieval.arms import associative

        seed = RetrievedItem(
            id="seed",
            kind="memory",
            score=0.9,
            score_kind="dense",
            content="seed",
            layer="hot",
            extra={"heat_score": 0.5},
        )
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

        def slow_assoc(*_args: Any, **kwargs: Any) -> list[RetrievedItem]:
            time.sleep(0.4)
            timings = kwargs.get("associated_timings")
            if timings is not None:
                for name in stages:
                    timings[name] = 400.0 / len(stages)
            return []

        with (
            mock.patch.object(recall_arms, "_expand_hot", return_value=[]),
            mock.patch.object(recall_arms, "_expand_cold", return_value=[]),
            mock.patch.object(recall_arms, "_expand_edges", return_value=[]),
            mock.patch.object(
                recall_arms, "_associative_expand", side_effect=slow_assoc
            ),
            mock.patch.object(server_embed, "embed_query", return_value=None),
            mock.patch.object(server_state, "get_hot_memory", return_value=object()),
            mock.patch.object(server_state, "get_qdrant", return_value=object()),
            mock.patch.object(
                recall_arms, "floors_for", return_value={"expanded": 0.5}
            ),
            mock.patch.object(associative, "score_members", return_value=[]),
        ):
            recall_arms.expand_episodes(Query(text="q"), [seed])
        breakdown = trace_context.get_expand_breakdown()
        detail = breakdown["associated_detail"]
        self.assertEqual(set(detail), set(stages))
        self.assertLess(
            abs(sum(detail.values()) - breakdown["associated"])
            / breakdown["associated"],
            0.05,
        )


if __name__ == "__main__":
    unittest.main()
