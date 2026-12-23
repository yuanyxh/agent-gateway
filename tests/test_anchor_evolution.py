"""End-to-end scenarios for fact evolution after schema v7."""

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core import embedder as server_embed
from agent_gateway.services.memory import (
    anchors,
    entities,
    entity_merge,
    fact_relevance,
    facts,
    store,
)
from agent_gateway.services.memory import anchor_recall  # noqa: E402
from tests.test_schema_v6 import V5_EDGE_TABLE


class AnchorEvolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.embed_patch = mock.patch.object(
            server_embed, "embed_texts", return_value=[]
        )
        self.embed_patch.start()
        self.addCleanup(self.embed_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _add_node(self, node_id: str, fact: str) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) VALUES "
                "(?, 'hot', '', 'active', ?, ?, '', 't', 't', ?)",
                (
                    node_id,
                    node_id,
                    node_id,
                    json.dumps({"fact": fact}, ensure_ascii=False),
                ),
            )
            connection.commit()

    def _add_fact(self, fact: dict[str, Any], evidence: str) -> None:
        with store.connect(self.db) as connection:
            entities.merge_fact(connection, fact, evidence)
            connection.commit()

    def test_v5_upgrade_then_evolution_keeps_multi_value_facts(self) -> None:
        connection = sqlite3.connect(self.db)
        try:
            connection.executescript(V5_EDGE_TABLE)
            connection.execute("PRAGMA user_version=5")
            connection.commit()
        finally:
            connection.close()
        with store.connect(self.db) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("graph.pre-v6-*.sqlite"))), 1
        )
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("graph.pre-v7-*.sqlite"))), 1
        )
        self._add_fact(
            {
                "subject": "用户",
                "predicate": "居住于",
                "object": "北京",
                "category": "profile",
                "slot": "residence",
                "confidence": 0.8,
            },
            "m1",
        )
        self._add_fact(
            {
                "subject": "用户",
                "predicate": "居住于",
                "object": "上海",
                "category": "profile",
                "slot": "residence",
                "confidence": 0.9,
            },
            "m2",
        )
        self._add_fact(
            {
                "subject": "用户",
                "predicate": "购买",
                "object": "星野 A1 Pro",
                "category": "device",
                "confidence": 0.95,
            },
            "m3",
        )
        self._add_fact(
            {
                "subject": "用户",
                "predicate": "购买",
                "object": "星野 L-24 镜头",
                "category": "device",
                "confidence": 0.9,
            },
            "m4",
        )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT predicate, valid_to IS NULL, category, slot FROM memory_edges "
                "WHERE type='fact' ORDER BY edge_id"
            ).fetchall()
        self.assertEqual(rows[0][1], 0)
        self.assertEqual(rows[1][1], 1)
        self.assertEqual(rows[1][2], "profile")
        self.assertEqual(rows[1][3], "residence")
        purchases = [row for row in rows if row[0] == "购买"]
        self.assertEqual(len(purchases), 2)
        self.assertTrue(all(row[1] == 1 for row in purchases))

    def test_recall_filters_noise_degrades_and_anchor_get_keeps_all(self) -> None:
        anchors.ensure_default_anchors("u1", db_path=self.db)
        entities.store_batch(
            {
                "m0": {
                    "entities": [{"name": "self", "role": "self", "aliases": ["我"]}],
                    "facts": [],
                }
            },
            db_path=self.db,
        )
        specs: list[tuple[dict[str, Any], str]] = [
            (
                {
                    "subject": "用户",
                    "predicate": "居住于",
                    "object": "上海",
                    "category": "profile",
                    "slot": "residence",
                    "polarity": "positive",
                    "confidence": 0.8,
                    "anchor_worthy": True,
                    "anchor_reason": "stable residence",
                    "functional": True,
                },
                "m2",
            ),
            (
                {
                    "subject": "用户",
                    "predicate": "使用",
                    "object": "示例设备",
                    "category": "device",
                    "slot": "",
                    "polarity": "positive",
                    "confidence": 0.95,
                    "anchor_worthy": True,
                    "anchor_reason": "durable device",
                    "functional": False,
                },
                "m3",
            ),
            (
                {
                    "subject": "用户",
                    "predicate": "处理",
                    "object": "某任务",
                    "category": "task_meta",
                    "confidence": 0.9,
                    "anchor_worthy": False,
                    "anchor_reason": "task progress",
                    "functional": False,
                },
                "m4",
            ),
            (
                {
                    "subject": "用户",
                    "predicate": "不喜欢",
                    "object": "苦瓜",
                    "category": "preference",
                    "slot": "",
                    "polarity": "negative",
                    "confidence": 0.9,
                    "anchor_worthy": True,
                    "anchor_reason": "stable dislike",
                    "functional": False,
                },
                "m5",
            ),
            (
                {
                    "subject": "用户",
                    "predicate": "喜欢",
                    "object": "徒步",
                    "category": "preference",
                    "slot": "",
                    "polarity": "positive",
                    "confidence": 0.9,
                    "anchor_worthy": True,
                    "anchor_reason": "stable preference",
                    "functional": False,
                },
                "m6",
            ),
        ]
        for fact, memory_id in specs:
            self._add_node(memory_id, f"{fact['predicate']} {fact['object']}")
            if memory_id != "m6":
                self._add_fact(fact, memory_id)
            else:
                with store.connect(self.db) as connection:
                    subject_id = entities._ensure_entity(connection, "用户", "t")
                    object_id = entities._ensure_entity(connection, fact["object"], "t")
                    columns = facts.fact_columns(fact)
                    connection.execute(
                        "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                        "weight, created_at, metadata, valid_from, supports, contradicts, "
                        "category, slot, polarity, confidence, anchor_worthy, "
                        "anchor_reason, functional) VALUES "
                        "(?, ?, 'fact', ?, 1.0, 't', '{}', 't', 1, 0, ?, ?, ?, ?, 1, '', 0)",
                        (
                            subject_id,
                            object_id,
                            fact["predicate"],
                            columns["category"],
                            columns["slot"],
                            columns["polarity"],
                            columns["confidence"],
                        ),
                    )
                    connection.commit()
        self._add_node("m7", "喜欢 摄影")
        self._add_fact(
            {
                "subject": "用户",
                "predicate": "喜欢",
                "object": "摄影",
                "category": "preference",
                "slot": "",
                "polarity": "positive",
                "confidence": 0.9,
                "anchor_worthy": True,
                "anchor_reason": "stable preference",
                "functional": False,
            },
            "m7",
        )
        with mock.patch.object(
            fact_relevance.rerank, "get_reranker", return_value=None
        ):
            profiles, _ = anchor_recall.recall_anchors(
                "我准备去西藏摄影",
                user_id="u1",
                max_chars=100000,
                fuzzy=False,
                query_text="我准备去西藏摄影",
                db_path=self.db,
            )
        self_anchor = next(item for item in profiles if item["name"] == "self")
        self.assertTrue(self_anchor["relevance_degraded"])
        objects = [fact["object"] for fact in self_anchor["facts"]]
        self.assertEqual(set(objects), {"上海", "示例设备", "苦瓜", "摄影"})
        self.assertNotIn("某任务", objects)
        full = anchors.anchor_profile("self", user_id="u1", db_path=self.db)
        assert full is not None
        self.assertEqual(len(full["facts"]), 5)
        self.assertEqual(full["non_anchor_count"], 1)
        self.assertNotIn("task_meta", {fact["category"] for fact in full["facts"]})
        self.assertIn("苦瓜", {fact["object"] for fact in full["facts"]})

    def test_entity_merge_writes_audit_for_auto_and_candidate(self) -> None:
        with store.connect(self.db) as connection:
            for name in ("青禾", "青禾区", "示例市", "示例湾"):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                    (entities.entity_id(name), name),
                )
            connection.commit()
        with mock.patch.object(
            entity_merge,
            "judge_merge_candidate",
            new=mock.AsyncMock(
                return_value={
                    "same_entity": True,
                    "confidence": 0.9,
                    "reason": "same place",
                }
            ),
        ):
            asyncio.run(
                entity_merge.resolve_entity_async(
                    [entities.entity_id("青禾区")],
                    {entities.entity_id("青禾区"): "青禾区"},
                    {entities.entity_id("青禾区"): "place"},
                    db_path=self.db,
                )
            )
        with mock.patch.object(
            entity_merge,
            "judge_merge_candidate",
            new=mock.AsyncMock(
                return_value={
                    "same_entity": False,
                    "confidence": 0.3,
                    "reason": "uncertain",
                }
            ),
        ):
            asyncio.run(
                entity_merge.resolve_entity_async(
                    [entities.entity_id("示例湾")],
                    {entities.entity_id("示例湾"): "示例湾"},
                    {entities.entity_id("示例湾"): "place"},
                    db_path=self.db,
                )
            )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT decision, reason FROM entity_merges ORDER BY merge_id"
            ).fetchall()
        self.assertIn(("auto", "same place"), rows)
        self.assertTrue(any(row[0] == "candidate" for row in rows))


if __name__ == "__main__":
    unittest.main()
