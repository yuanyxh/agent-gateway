"""Tests for the full-scan lexical memory arm."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.memory import store  # noqa: E402
from agent_gateway.services.retrieval.arms.lexical import LexicalMemoryArm  # noqa: E402
from agent_gateway.services.retrieval.types import Query  # noqa: E402


class LexicalMemoryArmTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        now = "2026-06-01T00:00:00"
        with store.connect(self.db) as connection:
            for node_id, layer, status, fact, metadata in self._seed(now):
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, status, content_hash, "
                    "title, created_at, updated_at, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        node_id,
                        layer,
                        status,
                        node_id,
                        fact,
                        now,
                        now,
                        json.dumps(metadata, ensure_ascii=False),
                    ),
                )

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _seed(now):
        return (
            (
                "wife",
                "hot",
                "active",
                "用户的妻子DemoPersonA（Xiuyi）：双子座，爱拍照。",
                {
                    "fact": "用户的妻子DemoPersonA（Xiuyi）：双子座，爱拍照。",
                    "episode_id": "e1",
                },
            ),
            (
                "love",
                "hot",
                "active",
                "用户明确表示「我爱DemoPersonA老婆嘞」——DemoPersonA是用户的妻子。",
                {
                    "fact": "用户明确表示「我爱DemoPersonA老婆嘞」——DemoPersonA是用户的妻子。",
                    "context": "个人情感表达",
                },
            ),
            (
                "cold",
                "cold",
                "active",
                "冷层记录：DemoPersonA喜欢观察。",
                {"fact": "冷层记录：DemoPersonA喜欢观察。"},
            ),
            (
                "archived",
                "hot",
                "archived",
                "归档记录：DemoPersonA旧事。",
                {"fact": "归档记录：DemoPersonA旧事。"},
            ),
            (
                "deleted",
                "hot",
                "deleted",
                "删除记录：DemoPersonA旧事。",
                {"fact": "删除记录：DemoPersonA旧事。"},
            ),
            (
                "private",
                "hot",
                "active",
                "其他 Agent 的DemoPersonA记录。",
                {
                    "fact": "其他 Agent 的DemoPersonA记录。",
                    "visibility": "agent-specific",
                    "owner_agent_id": "agent-b",
                },
            ),
        )

    def test_synonym_query_hits_low_coverage_memories(self):
        arm = LexicalMemoryArm(db_path=self.db)
        query = Query(
            text="老婆 妻子 配偶 wife",
            language="mixed",
            root_text="老婆 妻子 配偶 wife",
            terms=("老婆", "妻子", "配偶", "wife"),
        )
        result = arm.retrieve(query, 5, {"reader_agent_id": "agent-a"})
        ids = [item.id for item in result.items]
        self.assertIn("wife", ids)
        self.assertIn("love", ids)
        self.assertEqual(ids[0], "love")
        self.assertTrue(all(item.score <= 0.60 for item in result.items))
        self.assertTrue(all(item.match_kind == "lexical" for item in result.items))

    def test_excludes_archived_deleted_hidden_and_other_layers(self):
        arm = LexicalMemoryArm(db_path=self.db, layers=("hot",))
        result = arm.retrieve(
            Query(text="DemoPersonA", language="cjk", root_text="DemoPersonA", terms=("DemoPersonA",)),
            10,
            {"reader_agent_id": "agent-a"},
        )
        ids = [item.id for item in result.items]
        self.assertIn("wife", ids)
        self.assertNotIn("cold", ids)
        self.assertNotIn("archived", ids)
        self.assertNotIn("deleted", ids)
        self.assertNotIn("private", ids)

    def test_include_archived_and_layer_filter(self):
        arm = LexicalMemoryArm(db_path=self.db, include_archived=True, layers=("cold",))
        result = arm.retrieve(
            Query(text="DemoPersonA", language="cjk", root_text="DemoPersonA", terms=("DemoPersonA",)),
            10,
            {"reader_agent_id": "agent-a"},
        )
        self.assertEqual([item.id for item in result.items], ["cold"])

    def test_single_char_cjk_query_is_supported(self):
        arm = LexicalMemoryArm(db_path=self.db)
        result = arm.retrieve(
            Query(text="我", language="cjk", root_text="我", terms=("我",)),
            10,
            {"reader_agent_id": "agent-a"},
        )
        self.assertGreater(len(result.items), 0)
        self.assertIn("love", [item.id for item in result.items])

    def test_missing_database_returns_empty(self):
        arm = LexicalMemoryArm(db_path=os.path.join(self._tmp.name, "missing.sqlite"))
        result = arm.retrieve(Query(text="DemoPersonA", terms=("DemoPersonA",)), 5)
        self.assertEqual(result.items, [])
        self.assertEqual(result.stats["unavailable"], 1)


if __name__ == "__main__":
    unittest.main()
