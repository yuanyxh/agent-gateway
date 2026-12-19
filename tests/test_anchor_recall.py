"""Tests for anchor injection in the recall handler."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.memory import anchors, entities, store  # noqa: E402


def _seed(db: str, user_id: str) -> None:
    anchors.ensure_default_anchors(user_id, db_path=db)
    with store.connect(db) as connection:
        for node_id, fact in (
            ("m1", "我住在DemoDistrict"),
            ("m2", "从DemoDistrict去看DemoPeakA雾凇"),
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
            "entities": [{"name": "我"}, {"name": "DemoDistrict"}],
            "facts": [
                {
                    "subject": "我",
                    "predicate": "lives_in",
                    "object": "DemoDistrict",
                    "category": "profile",
                    "slot": "residence",
                    "polarity": "positive",
                    "confidence": 0.9,
                }
            ],
        },
        "m2": {
            "entities": [{"name": "DemoDistrict"}, {"name": "DemoPeakA"}],
            "facts": [
                {
                    "subject": "DemoDistrict",
                    "predicate": "route_to",
                    "object": "DemoPeakA",
                    "category": "preference",
                    "confidence": 0.8,
                }
            ],
        },
    }
    entities.store_batch(parsed, db_path=db)
    entities.store_facts(parsed, db_path=db)
    anchors.promote_entity(
        entities.entity_id("DemoDistrict"), explicit=True, kind="place", db_path=db
    )
    anchors.promote_entity(
        entities.entity_id("DemoPeakA"), explicit=True, kind="place", db_path=db
    )


class _FakePipeline:
    def __init__(self, results=None):
        self._results = results or []

    def run_query(self, request, limit, filters, name):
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
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = server_memory.DEFAULT_USER_ID
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        _seed(self.db, self.user_id)
        self._patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _call(self, arguments, *, pipeline=None):
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_memory,
                "_build_recall_pipeline",
                return_value=pipeline or _FakePipeline(),
            ),
            mock.patch.object(
                server_memory.config, "memory_anchors_enabled", return_value=True
            ),
            mock.patch.object(
                server_memory.config, "memory_anchors_fuzzy_match", return_value=False
            ),
            mock.patch.object(
                server_memory, "memory_neuron_eval_freeze", return_value=True
            ),
        ):
            blocks = asyncio.run(server_memory._handle_recall(arguments))
        return json.loads(blocks[0].text)

    def test_recall_injects_self_and_place_anchors(self):
        payload = self._call(
            {
                "keywords": ["DemoDistrict", "DemoPeakA", "雾凇"],
                "query": "我准备从DemoDistrict去看DemoPeakA雾凇",
                "max_chars": 24000,
            }
        )
        self.assertIn("anchors", payload)
        names = {item["name"] for item in payload["anchors"]}
        self.assertIn("用户", names)
        self.assertIn("DemoDistrict", names)
        self.assertLessEqual(
            len(json.dumps(payload["anchors"], ensure_ascii=False)), 24000 // 4
        )
        self.assertFalse(payload["anchors_truncated"])
        self_anchor = next(
            item for item in payload["anchors"] if item["name"] == "用户"
        )
        self.assertEqual(self_anchor["matched_alias"], "我")
        self.assertEqual(self_anchor["facts"][0]["object"], "DemoDistrict")

    def test_recall_anchor_budget_trims_by_chars(self):
        payload = self._call(
            {
                "keywords": ["DemoDistrict", "DemoPeakA"],
                "query": "我准备从DemoDistrict去看DemoPeakA",
                "max_chars": 2000,
            }
        )
        self.assertLessEqual(
            len(json.dumps(payload["anchors"], ensure_ascii=False)), 2000 // 4
        )
        self.assertTrue(payload["anchors_truncated"] or payload["anchors"])

    def test_anchor_injection_failure_does_not_break_recall(self):
        with mock.patch.object(
            server_memory.memory_anchors,
            "recall_anchors",
            side_effect=RuntimeError("boom"),
        ):
            with self.assertLogs("server", level="WARNING") as logs:
                payload = self._call({"keywords": ["DemoDistrict"], "max_chars": 24000})
        self.assertEqual(payload["anchors"], [])
        self.assertFalse(payload["anchors_truncated"])
        self.assertEqual(payload["status"], "empty")
        self.assertTrue(any("recall anchors failed" in line for line in logs.output))

    def test_anchor_budget_reserves_room_for_results(self):
        long_result = {
            "id": "m1",
            "layer": "hot",
            "content": "x" * 5000,
            "score": 0.9,
        }
        payload = self._call(
            {
                "keywords": ["DemoDistrict", "DemoPeakA"],
                "query": "我准备从DemoDistrict去看DemoPeakA",
                "max_chars": 1000,
            },
            pipeline=_FakePipeline([long_result]),
        )
        self.assertTrue(payload["anchors"])
        self.assertTrue(payload["results"])
        self.assertLess(len(json.dumps(payload["anchors"], ensure_ascii=False)), 1000)
        self.assertLess(len(json.dumps(payload["results"], ensure_ascii=False)), 1000)

    def test_anchor_budget_all_dropped_marks_anchors_truncated(self):
        payload = self._call({"keywords": ["我"], "max_chars": 256})
        self.assertEqual(payload["anchors"], [])
        self.assertTrue(payload["anchors_truncated"])

    def test_recall_self_alias_only_matches_first_person(self):
        relaxed = anchors.resolve_anchors(
            "用户配置校验", user_id=self.user_id, fuzzy=False, db_path=self.db
        )
        self.assertIn("用户", [item["name"] for item in relaxed])
        strict = anchors.resolve_anchors(
            "用户配置校验",
            user_id=self.user_id,
            fuzzy=False,
            recall=True,
            db_path=self.db,
        )
        self.assertNotIn("用户", [item["name"] for item in strict])
        matched = anchors.resolve_anchors(
            "我准备从DemoDistrict去看DemoPeakA",
            user_id=self.user_id,
            fuzzy=False,
            recall=True,
            db_path=self.db,
        )
        by_name = {item["name"]: item for item in matched}
        self.assertIn("用户", by_name)
        self.assertEqual(by_name["用户"]["matched_alias"], "我")

    def test_anchor_get_still_resolves_canonical_self_name(self):
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(store, "graph_db_path", return_value=Path(self.db)),
        ):
            blocks = asyncio.run(server_memory._handle_anchor_get({"anchor": "用户"}))
        payload = json.loads(blocks[0].text)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["anchor"]["name"], "用户")
        self.assertTrue(payload["anchor"]["facts"])


class RelevanceSelectionTest(unittest.TestCase):
    def setUp(self):
        anchors._RELEVANCE_CACHE.clear()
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

    def test_core_direct_and_candidates_capped(self):
        with (
            mock.patch.object(anchors.llm_client, "is_configured", return_value=True),
            mock.patch.object(
                anchors.llm_client,
                "chat",
                return_value=json.dumps({"relevant": ["3", "2"]}),
            ) as chat,
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "我去西藏", limit=8
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 3, 2])
        prompt = chat.call_args.args[0]
        self.assertIn("o21", prompt)
        self.assertNotIn("o22 |", prompt)
        self.assertEqual(chat.call_args.kwargs["timeout"], anchors.RELEVANCE_TIMEOUT)

    def test_timeout_degrades_to_profile_order(self):
        with (
            mock.patch.object(anchors.llm_client, "is_configured", return_value=True),
            mock.patch.object(
                anchors.llm_client, "chat", side_effect=TimeoutError("slow")
            ),
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "我去西藏", limit=4
            )
        self.assertTrue(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3, 4])

    def test_same_query_hits_lru_cache(self):
        with (
            mock.patch.object(anchors.llm_client, "is_configured", return_value=True),
            mock.patch.object(
                anchors.llm_client,
                "chat",
                return_value=json.dumps({"relevant": ["2"]}),
            ) as chat,
        ):
            first, _ = anchors.select_relevant_facts(self.facts, "查询", limit=5)
            second, _ = anchors.select_relevant_facts(self.facts, "查询", limit=5)
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(first, second)

    def test_disabled_relevance_skips_model(self):
        with (
            mock.patch.object(
                anchors.config, "memory_anchors_recall_relevance", return_value=False
            ),
            mock.patch.object(
                anchors.llm_client, "chat", side_effect=AssertionError("no call")
            ),
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "查询", limit=3
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3])

    def test_prompt_load_failure_degrades_instead_of_dropping(self):
        from agent_gateway.core.prompt_template import PromptLoadError

        with (
            mock.patch.object(anchors.llm_client, "is_configured", return_value=True),
            mock.patch.object(
                anchors.prompt_loader, "prompt", side_effect=PromptLoadError("bad")
            ),
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "我去西藏", limit=4
            )
        self.assertTrue(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
