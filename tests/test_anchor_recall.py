"""Tests for anchor injection in the recall handler."""

import json
import os
import tempfile
import unittest
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, TypeVar
from unittest import mock

import numpy as np

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core.config_defaults import AnchorRelevanceConfig  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core.models import model_spec  # noqa: E402
from agent_gateway.core.settings import StorageLayout  # noqa: E402
from agent_gateway.core.tenant import (  # noqa: E402
    TenantContext,
    bind_tenant_context,
)

DEFAULT_USER_ID = TenantContext.default_local().user_id
EMBEDDER_SPEC = StorageLayout.from_config(TenantContext.default_local()).embedder_spec
TEST_LAYOUT = StorageLayout(
    qdrant_path="/tmp/anchor-test",
    mem0_qdrant_path="/tmp/anchor-test/mem0",
    model_tag="test",
    cold_collection="test",
    embedder_model="test-model",
    embedder_spec=model_spec("test-model", 4),
    embedder_dims=4,
    fastembed_cache_dir="/tmp/anchor-cache",
)
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.mcp import server_anchor_tools  # noqa: E402
from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchor_recall,
    anchors,
    entities,
    fact_relevance,
    store,
)

_T = TypeVar("_T")


async def _resolve(awaitable: Awaitable[_T]) -> _T:
    return await awaitable


def _seed(db: str, user_id: str) -> None:
    anchors.ensure_default_anchors(user_id, db_path=db)
    with store.connect(db) as connection:
        for node_id, fact in (
            ("m1", "我住在青禾"),
            ("m2", "从青禾去看云岭雾凇"),
        ):
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) VALUES "
                "(?, 'hot', '', 'active', ?, ?, '', 't', 't', ?)",
                (
                    node_id,
                    node_id,
                    node_id,
                    json.dumps({"fact": fact, "importance": 5}, ensure_ascii=False),
                ),
            )
    parsed = {
        "m1": {
            "entities": [
                {"name": "self", "role": "self", "aliases": ["我"]},
                {"name": "青禾"},
            ],
            "facts": [
                {
                    "subject": "self",
                    "predicate": "lives_in",
                    "object": "青禾",
                    "category": "profile",
                    "slot": "residence",
                    "polarity": "positive",
                    "confidence": 0.9,
                    "anchor_worthy": True,
                    "anchor_reason": "stable residence",
                    "functional": True,
                }
            ],
        },
        "m2": {
            "entities": [{"name": "青禾"}, {"name": "云岭"}],
            "facts": [
                {
                    "subject": "青禾",
                    "predicate": "route_to",
                    "object": "云岭",
                    "category": "preference",
                    "confidence": 0.8,
                    "anchor_worthy": False,
                    "anchor_reason": "route mention",
                }
            ],
        },
    }
    entities.store_batch(parsed, db_path=db)
    validated = json.dumps(
        {
            "facts": [
                {
                    "id": "0",
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "stable residence of the subject",
                }
            ]
        }
    )
    with (
        mock.patch.object(llm_client, "is_configured", return_value=True),
        mock.patch.object(llm_client, "chat", return_value=validated),
    ):
        entities.store_facts(parsed, db_path=db)
    anchors.promote_entity(
        entities.entity_id("青禾"), explicit=True, kind="place", db_path=db
    )
    anchors.promote_entity(
        entities.entity_id("云岭"), explicit=True, kind="place", db_path=db
    )


class _FakePipeline:
    def __init__(self, results: list[dict[str, Any]] | None = None) -> None:
        self._results = results or []

    def run_query(
        self, request: object, limit: int, filters: object, name: str
    ) -> dict[str, Any]:
        return {
            "results": list(self._results),
            "related": [],
            "candidates": [],
            "status": "empty" if not self._results else "ok",
            "filtered": 0,
            "errors": [],
            "trace_id": "trace-test",
        }


class AnchorRecallTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = DEFAULT_USER_ID
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        rerank_patch = mock.patch.object(
            fact_relevance.rerank, "get_reranker", return_value=None
        )
        rerank_patch.start()
        self.addCleanup(rerank_patch.stop)
        _seed(self.db, self.user_id)
        self._patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call(
        self, arguments: dict[str, Any], *, pipeline: _FakePipeline | None = None
    ) -> Any:
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_recall_tools,
                "_build_recall_pipeline",
                return_value=pipeline or _FakePipeline(),
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(config, "memory_anchors_fuzzy_match", return_value=False),
            mock.patch.object(
                server_recall_tools, "memory_neuron_eval_freeze", return_value=True
            ),
        ):
            with bind_tenant_context(TenantContext.default_local()):
                blocks = asyncio.run(
                    _resolve(server_recall_tools._handle_recall(arguments))
                )
        return json.loads(blocks[0].text)

    def test_recall_injects_self_and_place_anchors(self) -> None:
        payload = self._call(
            {
                "keywords": ["青禾", "云岭", "雾凇"],
                "query": "我准备从青禾去看云岭雾凇",
                "max_chars": 24000,
            }
        )
        self.assertIn("anchors", payload)
        names = {item["name"] for item in payload["anchors"]}
        self.assertIn("self", names)
        self.assertIn("青禾", names)
        self.assertLessEqual(
            len(json.dumps(payload["anchors"], ensure_ascii=False)), 24000 // 4
        )
        self.assertFalse(payload["anchors_truncated"])
        self_anchor = next(
            item for item in payload["anchors"] if item["name"] == "self"
        )
        self.assertEqual(self_anchor["matched_alias"], "我")
        self.assertEqual(self_anchor["facts"][0]["object"], "青禾")
        self_detail = next(
            item
            for item in payload["anchors_relevance"]["anchors"]
            if item.get("anchor") == "self"
        )
        relevance = json.dumps(self_detail, ensure_ascii=False)
        self.assertNotIn("我准备", relevance)
        self.assertNotIn("lives_in", relevance)
        self.assertNotIn("雾凇", relevance)

    def test_recall_anchor_budget_trims_by_chars(self) -> None:
        payload = self._call(
            {
                "keywords": ["青禾", "云岭"],
                "query": "我准备从青禾去看云岭",
                "max_chars": 2000,
            }
        )
        self.assertLessEqual(
            len(json.dumps(payload["anchors"], ensure_ascii=False)), 2000 // 4
        )
        self.assertTrue(payload["anchors_truncated"] or payload["anchors"])

    def test_anchor_injection_failure_does_not_break_recall(self) -> None:
        with mock.patch.object(
            anchor_recall,
            "recall_anchors",
            side_effect=RuntimeError("boom"),
        ):
            with self.assertLogs("server", level="WARNING") as logs:
                payload = self._call({"keywords": ["青禾"], "max_chars": 24000})
        self.assertEqual(payload["anchors"], [])
        self.assertFalse(payload["anchors_truncated"])
        self.assertEqual(payload["status"], "empty")
        self.assertTrue(any("recall anchors failed" in line for line in logs.output))

    def test_anchor_budget_reserves_room_for_results(self) -> None:
        long_result = {
            "id": "m1",
            "layer": "hot",
            "content": "x" * 5000,
            "score": 0.9,
        }
        payload = self._call(
            {
                "keywords": ["青禾", "云岭"],
                "query": "我准备从青禾去看云岭",
                "max_chars": 2400,
            },
            pipeline=_FakePipeline([long_result]),
        )
        self.assertTrue(payload["anchors"])
        self.assertTrue(payload["results"])
        self.assertLess(len(json.dumps(payload["anchors"], ensure_ascii=False)), 2400)
        self.assertLess(len(json.dumps(payload["results"], ensure_ascii=False)), 2400)

    def test_anchor_budget_all_dropped_marks_anchors_truncated(self) -> None:
        payload = self._call({"keywords": ["我"], "max_chars": 256})
        self.assertEqual(payload["anchors"], [])
        self.assertTrue(payload["anchors_truncated"])

    def test_recall_self_alias_only_matches_first_person(self) -> None:
        relaxed = anchors.resolve_anchors(
            "self 配置校验", user_id=self.user_id, fuzzy=False, db_path=self.db
        )
        self.assertIn("self", [item["name"] for item in relaxed])
        strict = anchors.resolve_anchors(
            "self 配置校验",
            user_id=self.user_id,
            fuzzy=False,
            recall=True,
            db_path=self.db,
        )
        self.assertNotIn("self", [item["name"] for item in strict])
        matched = anchors.resolve_anchors(
            "我准备从青禾去看云岭",
            user_id=self.user_id,
            fuzzy=False,
            recall=True,
            db_path=self.db,
        )
        by_name = {item["name"]: item for item in matched}
        self.assertIn("self", by_name)
        self.assertEqual(by_name["self"]["matched_alias"], "我")

    def test_anchor_get_still_resolves_canonical_self_name(self) -> None:
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(store, "graph_db_path", return_value=Path(self.db)),
        ):
            with bind_tenant_context(TenantContext.default_local()):
                blocks = asyncio.run(
                    _resolve(server_anchor_tools._handle_anchor_get({"anchor": "self"}))
                )
        payload = json.loads(blocks[0].text)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["anchor"]["name"], "self")
        self.assertTrue(payload["anchor"]["facts"])


class _FakeReranker:
    def __init__(self, scores_by_marker: dict[str, float]) -> None:
        self.scores_by_marker = scores_by_marker
        self.calls: list[tuple[str, list[str]]] = []

    def score_pairs(self, query_text: str, texts: list[str]) -> list[float]:
        self.calls.append((query_text, list(texts)))
        scores: list[float] = []
        for text in texts:
            score = -1.0
            for marker, value in self.scores_by_marker.items():
                if marker in text:
                    score = value
            scores.append(score)
        return scores


class _BrokenReranker:
    def score_pairs(self, query_text: str, texts: list[str]) -> list[float]:
        raise RuntimeError("reranker offline")


class RelevanceSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        relevance = mock.patch.object(
            config,
            "memory_anchors_relevance",
            return_value=AnchorRelevanceConfig(core_slots=("residence", "spouse")),
        )
        relevance.start()
        self.addCleanup(relevance.stop)
        self.facts = [
            {
                "edge_id": index,
                "predicate": f"p{index}",
                "object": f"o{index}",
                "category": "profile",
                "slot": "residence" if index == 1 else "",
                "polarity": "positive",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            }
            for index in range(1, 31)
        ]

    def test_reranker_selects_positive_candidates_without_llm(self) -> None:
        fake = _FakeReranker({"p2 ": 4.0, "p3 ": 2.0})
        meta: dict[str, Any] = {}
        with (
            mock.patch.object(fact_relevance.rerank, "get_reranker", return_value=fake),
            mock.patch.object(llm_client, "chat", side_effect=AssertionError("no llm")),
        ):
            selected, degraded = anchor_recall.select_relevant_facts(
                self.facts, "我去西藏", limit=8, meta=meta
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(len(fake.calls[0][1]), 20)
        self.assertIn("p20 o20", fake.calls[0][1])
        self.assertNotIn("p21 o21", fake.calls[0][1])
        self.assertEqual(meta["relevance"]["engine"], "reranker")
        self.assertEqual(
            meta["relevance"]["reranker_model"], fact_relevance.rerank.MODEL_NAME
        )
        self.assertEqual(meta["relevance"]["rerank_positive"], 2)
        self.assertEqual(meta["relevance"]["kept"], 3)
        self.assertEqual(meta["relevance"]["core_direct"], 1)
        self.assertEqual(meta["relevance"]["filtered"], 17)
        self.assertEqual(meta["relevance_filtered"], 17)
        self.assertEqual(meta["limit_remaining"], 0)
        self.assertEqual(meta["facts_remaining"], 10)
        self.assertEqual(meta["candidates_remaining"], 10)
        self.assertEqual(len(meta["relevance"]["items"]), 20)
        self.assertIn("rerank", meta["relevance"]["items"][0])
        self.assertIn("latency_ms", meta["relevance"])

    def test_reranker_unavailable_degrades_to_local_lexical_order(self) -> None:
        facts = [dict(self.facts[index - 1]) for index in (2, 3, 4)]
        meta: dict[str, Any] = {}
        with mock.patch.object(
            fact_relevance.rerank, "get_reranker", return_value=None
        ):
            selected, degraded = anchor_recall.select_relevant_facts(
                facts, "o3", limit=1, meta=meta
            )
        self.assertTrue(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [3])
        self.assertEqual(meta["relevance"]["engine"], "lexical_profile")
        self.assertEqual(meta["relevance"]["degraded_reason"], "reranker_unavailable")
        self.assertEqual(meta["relevance_filtered"], 0)
        self.assertEqual(meta["limit_remaining"], 2)
        self.assertEqual(meta["facts_remaining"], 2)
        self.assertEqual(meta["relevance"]["lexical_hits"], 1)
        stages = {item["edge_id"]: item["stage"] for item in meta["relevance"]["items"]}
        self.assertEqual(stages[3], "kept")
        self.assertEqual(stages[2], "limit")

    def test_reranker_error_degrades_without_dropping_facts(self) -> None:
        facts = [dict(self.facts[index - 1]) for index in (2, 3)]
        with (
            mock.patch.object(
                fact_relevance.rerank, "get_reranker", return_value=_BrokenReranker()
            ),
            self.assertLogs("server", level="WARNING") as logs,
        ):
            selected, degraded = anchor_recall.select_relevant_facts(
                facts, "o2", limit=4
            )
        self.assertTrue(degraded)
        self.assertEqual({item["edge_id"] for item in selected}, {2, 3})
        self.assertTrue(any("reranker scoring failed" in line for line in logs.output))

    def test_persisted_fact_vectors_are_embedded_once_and_reused(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db):
            pass
        facts = [
            {
                "edge_id": index,
                "predicate": f"p{index}",
                "object": f"o{index}",
                "category": "profile",
                "slot": "",
                "polarity": "positive",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            }
            for index in (1, 2, 3)
        ]
        vectors = [
            np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32),
            np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
            np.array([1.0, 1.0, 0.0, 0.0], dtype=np.float32),
        ]
        meta: dict[str, Any] = {}
        with (
            mock.patch.object(fact_relevance, "_layout", return_value=TEST_LAYOUT),
            mock.patch.object(fact_relevance.rerank, "get_reranker", return_value=None),
            mock.patch.object(
                server_embed, "embed_texts", return_value=vectors
            ) as embed_texts,
            mock.patch.object(
                server_embed,
                "embed_query",
                return_value=np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
            ),
        ):
            selected, degraded = fact_relevance.select_relevant(
                facts, "语义查询", limit=2, db_path=db, meta=meta
            )
            self.assertTrue(degraded)
            self.assertEqual([item["edge_id"] for item in selected], [2, 3])
            self.assertEqual(embed_texts.call_count, 1)
            self.assertEqual(meta["relevance"]["vector_embedded"], 3)
            self.assertTrue(meta["relevance"]["vector_ready"])
            self.assertEqual(meta["relevance"]["vector_ready_count"], 3)
            with store.readonly_connect(db) as connection:
                rows = connection.execute(
                    "SELECT edge_id, dims, text_hash, vector FROM fact_embeddings "
                    "ORDER BY edge_id"
                ).fetchall()
            self.assertEqual([int(row[0]) for row in rows], [1, 2, 3])
            self.assertEqual({int(row[1]) for row in rows}, {4})
            self.assertTrue(all(str(row[2]) for row in rows))
            self.assertTrue(all(len(bytes(row[3])) == 16 for row in rows))
            meta2: dict[str, Any] = {}
            selected2, _ = fact_relevance.select_relevant(
                facts, "语义查询", limit=2, db_path=db, meta=meta2
            )
        self.assertEqual([item["edge_id"] for item in selected2], [2, 3])
        self.assertEqual(embed_texts.call_count, 1)
        self.assertEqual(meta2["relevance"]["vector_embedded"], 0)
        self.assertEqual(meta2["relevance"]["vector_missing"], 0)
        self.assertEqual(meta2["relevance"]["vector_ready_count"], 3)

    def test_changed_fact_text_invalidates_persisted_vector(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db):
            pass
        identity = str(EMBEDDER_SPEC.identity)
        vector = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        with (
            mock.patch.object(
                server_embed, "embed_texts", return_value=[vector]
            ) as embed,
        ):
            first = fact_relevance.ensure_vectors(
                db, [(7, "p7 o7")], identity=identity, dims=4
            )
            self.assertEqual(first["stats"]["embedded"], 1)
            second = fact_relevance.ensure_vectors(
                db, [(7, "p7 o7")], identity=identity, dims=4
            )
            self.assertEqual(second["stats"]["embedded"], 0)
            self.assertEqual(embed.call_count, 1)
            changed = fact_relevance.ensure_vectors(
                db, [(7, "p7 o7-new")], identity=identity, dims=4
            )
        self.assertEqual(changed["stats"]["embedded"], 1)
        self.assertEqual(embed.call_count, 2)

    def test_core_direct_truncation_counts_limit_remaining(self) -> None:
        facts = [dict(self.facts[index - 1]) for index in range(1, 31)]
        facts[1]["slot"] = "spouse"
        fake = _FakeReranker({})
        meta: dict[str, Any] = {}
        with mock.patch.object(
            fact_relevance.rerank, "get_reranker", return_value=fake
        ):
            selected, degraded = anchor_recall.select_relevant_facts(
                facts, "查询", limit=1, meta=meta
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1])
        self.assertEqual(meta["relevance"]["core_direct"], 1)
        self.assertEqual(meta["relevance_filtered"], 18)
        self.assertEqual(meta["limit_remaining"], 1)
        self.assertEqual(meta["facts_remaining"], 11)
        stages = {item["edge_id"]: item["stage"] for item in meta["relevance"]["items"]}
        self.assertEqual(stages[1], "kept")
        self.assertEqual(stages[2], "limit")

    def test_invalid_edge_ids_skip_vector_cache(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db):
            pass
        facts = [
            {
                "edge_id": 0,
                "predicate": "p1",
                "object": "o1",
                "category": "profile",
                "slot": "",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            },
            {
                "edge_id": 0,
                "predicate": "p2",
                "object": "o2",
                "category": "profile",
                "slot": "",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            },
        ]
        meta: dict[str, Any] = {}
        with (
            mock.patch.object(fact_relevance.rerank, "get_reranker", return_value=None),
            mock.patch.object(
                server_embed,
                "embed_texts",
                side_effect=AssertionError("no invalid edge vectors"),
            ),
        ):
            selected, degraded = fact_relevance.select_relevant(
                facts, "o2", limit=1, db_path=db, meta=meta
            )
        self.assertTrue(degraded)
        self.assertEqual([item["predicate"] for item in selected], ["p2"])
        self.assertEqual(meta["relevance"]["vector_ready_count"], 0)
        self.assertEqual(meta["relevance"]["vector_missing"], 2)

    def test_empty_query_and_zero_limit_keep_profile_order(self) -> None:
        meta: dict[str, Any] = {}
        selected, degraded = anchor_recall.select_relevant_facts(
            self.facts, "   ", limit=3, meta=meta
        )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3])
        self.assertEqual(meta["relevance"]["engine"], "profile")
        self.assertEqual(meta["limit_remaining"], 17)
        self.assertEqual(meta["candidates_remaining"], 10)
        empty_meta: dict[str, Any] = {}
        empty, empty_degraded = anchor_recall.select_relevant_facts(
            self.facts, "查询", limit=0, meta=empty_meta
        )
        self.assertEqual(empty, [])
        self.assertFalse(empty_degraded)
        self.assertEqual(empty_meta["limit_remaining"], 30)


if __name__ == "__main__":
    unittest.main()
