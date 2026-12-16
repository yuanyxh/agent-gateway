"""Tests for anchor injection in the recall handler."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.services.mcp import server_embed, server_memory  # noqa: E402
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
            "facts": [{"subject": "我", "predicate": "lives_in", "object": "DemoDistrict"}],
        },
        "m2": {
            "entities": [{"name": "DemoDistrict"}, {"name": "DemoPeakA"}],
            "facts": [
                {
                    "subject": "DemoDistrict",
                    "predicate": "route_to",
                    "object": "DemoPeakA",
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


if __name__ == "__main__":
    unittest.main()
