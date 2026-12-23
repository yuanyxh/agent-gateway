"""Tests for historical fact, entity and extraction backfill."""

import asyncio
import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.services.memory import anchors, entities, entity_merge, store
from agent_gateway.services.memory import anchor_embeddings  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_memory_facts", ROOT / "scripts" / "backfill_memory_facts.py"
)
assert _SPEC is not None and _SPEC.loader is not None
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)


class FactBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()
        self.user_id = anchors.canonical_entity_id("用户")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _add_fact(
        self,
        subject: str,
        predicate: str,
        obj: str,
        evidence: str = "m1",
        *,
        edge_date: str = "2026-12-16T10:00:00",
    ) -> None:
        with store.connect(self.db) as connection:
            entities.merge_fact(
                connection,
                {"subject": subject, "predicate": predicate, "object": obj},
                evidence,
                now=edge_date,
            )
            connection.commit()

    def _add_node(
        self,
        node_id: str,
        fact: str,
        context: str = "",
        created: str = "2026-12-16T10:00:00",
    ) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) VALUES "
                "(?, 'hot', '', 'active', ?, ?, '', ?, ?, ?)",
                (
                    node_id,
                    node_id,
                    node_id,
                    created,
                    created,
                    json.dumps({"fact": fact, "context": context}, ensure_ascii=False),
                ),
            )
            connection.commit()

    def _edge_rows(self) -> list[tuple[Any, ...]]:
        with store.connect(self.db) as connection:
            return connection.execute(
                "SELECT edge_id, from_id, category, slot, polarity, confidence "
                "FROM memory_edges ORDER BY edge_id"
            ).fetchall()

    def test_dry_run_reads_without_writes_or_backup(self) -> None:
        self._add_fact("用户", "居住于", "青禾")
        summary = backfill.run(
            self.db,
            dry_run=True,
            reclassify=True,
            extract=True,
            merge_entities=True,
            anchor="用户",
            limit=50,
        )
        self.assertTrue(summary["dry_run"])
        self.assertIsNone(summary["backup"])
        self.assertEqual(summary["reclassify"]["examined"], 1)
        self.assertIn("estimated_llm_calls", summary)
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("*.pre-fact-backfill-*"))), 0
        )
        self.assertEqual(self._edge_rows()[0][2], "")

    def test_reclassify_anchor_filters_and_is_idempotent(self) -> None:
        self._add_fact("用户", "居住于", "青禾")
        self._add_fact("用户", "不喜欢", "苦瓜")
        self._add_fact("林晓", "不喜欢", "甜椒")
        calls: list[str] = []

        async def fake_achat(prompt: str, **kwargs: Any) -> str:
            calls.append(prompt)
            ids = []
            for line in prompt.splitlines():
                parts = line.split(" | ")
                if len(parts) == 4 and parts[0].strip().isdigit():
                    ids.append(parts[0].strip())
            return json.dumps(
                {
                    "facts": [
                        {"id": "999999", "category": "profile", "slot": "residence"},
                        {
                            "id": ids[0],
                            "category": "profile",
                            "slot": "residence",
                            "polarity": "positive",
                            "confidence": 0.9,
                        },
                        {
                            "id": ids[1] if len(ids) > 1 else ids[0],
                            "category": "preference",
                            "slot": "",
                            "polarity": "negative",
                            "confidence": 0.8,
                        },
                    ]
                },
                ensure_ascii=False,
            )

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=fake_achat)
        ):
            first = backfill.run(
                self.db,
                dry_run=False,
                reclassify=True,
                anchor="用户",
                limit=400,
                classify_batch=10,
            )
        self.assertTrue(first["backup"])
        self.assertTrue(Path(first["backup"]).exists())
        connection = sqlite3.connect(first["backup"])
        try:
            self.assertEqual(
                connection.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )
        finally:
            connection.close()
        self.assertEqual(first["reclassify"]["examined"], 2)
        self.assertEqual(first["reclassify"]["classified"], 2)
        self.assertEqual(len(calls), 1)
        self.assertIn("居住于", calls[0])
        rows = self._edge_rows()
        by_subject: dict[str, tuple[Any, ...]] = {}
        with store.connect(self.db) as connection:
            for edge_id, from_id, category, slot, polarity, confidence in rows:
                name = connection.execute(
                    "SELECT name FROM entities WHERE entity_id=?", (from_id,)
                ).fetchone()[0]
                by_subject[name] = (category, slot, polarity, confidence)
        self.assertEqual(by_subject["self"], ("preference", "", "negative", 0.8))
        self.assertNotIn("999999", [str(row[0]) for row in rows])
        with store.connect(self.db) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT category FROM memory_edges WHERE from_id=?",
                    (entities.entity_id("林晓"),),
                ).fetchone()[0],
                "",
            )
        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock()
        ) as second_chat:
            second = backfill.run(
                self.db,
                dry_run=False,
                reclassify=True,
                anchor="用户",
                limit=400,
            )
        self.assertEqual(second["reclassify"]["classified"], 0)
        self.assertEqual(second_chat.await_count, 0)

    def test_extract_uses_fact_text_without_context_and_honours_limit(self) -> None:
        self._add_node("m1", "我住在示例市青禾", context="Star A2 context")
        self._add_node("m2", "偏好天文观测")
        self._add_node("m3", "我使用星野 A1", created="2026-12-16T10:00:02")
        self._add_node("m4", "额外记忆", created="2026-12-16T10:00:03")
        self._add_fact("用户", "已记录", "青禾", evidence="m3")
        captured: list[dict[str, Any]] = []

        async def fake_extract(
            memories: list[dict[str, Any]],
        ) -> dict[str, dict[str, Any]]:
            captured.extend(memories)
            return {
                item["id"]: {
                    "entities": [],
                    "facts": [
                        {
                            "subject": "用户",
                            "predicate": "lives_in",
                            "object": "示例市青禾",
                            "category": "profile",
                            "slot": "residence",
                            "confidence": 0.9,
                        }
                    ],
                }
                for item in memories
            }

        with mock.patch.object(entities, "extract_batch", side_effect=fake_extract):
            summary = backfill.run(
                self.db,
                dry_run=False,
                extract=True,
                limit=2,
                batch=2,
            )
        self.assertEqual(summary["extract"]["processed"], 2)
        self.assertTrue(summary["extract"]["limit_reached"])
        self.assertEqual(len(captured), 2)
        self.assertEqual([item["id"] for item in captured], ["m1", "m2"])
        self.assertNotIn("Nikon", json.dumps(captured, ensure_ascii=False))
        self.assertEqual(summary["facts"]["inserted"], 1)
        self.assertEqual(summary["facts"]["updated"], 1)

    def test_merge_entities_dry_run_lists_candidates_without_writes(self) -> None:
        with store.connect(self.db) as connection:
            for name in ("青禾", "青禾区"):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                    (entities.entity_id(name), name),
                )
            connection.commit()
        summary = backfill.run(self.db, dry_run=True, merge_entities=True, limit=10)
        self.assertEqual(summary["entity_merges"]["merged"], 0)
        self.assertEqual(summary["entity_merges"]["candidates"], 2)
        with store.connect(self.db) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM entity_merges").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM entities WHERE metadata LIKE '%merged_into%'"
                ).fetchone()[0],
                0,
            )

    def test_reclassify_other_classification_is_not_selected_again(self) -> None:
        self._add_fact("用户", "记录", "噪音")
        edge_id = self._edge_rows()[0][0]

        async def fake_achat(prompt: str, **kwargs: Any) -> str:
            return json.dumps(
                {
                    "facts": [
                        {
                            "id": str(edge_id),
                            "category": "other",
                            "slot": "",
                            "polarity": "neutral",
                            "confidence": 0.3,
                        }
                    ]
                }
            )

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=fake_achat)
        ):
            first = backfill.run(
                self.db, dry_run=False, reclassify=True, anchor="用户", limit=10
            )
            second = backfill.run(
                self.db, dry_run=False, reclassify=True, anchor="用户", limit=10
            )
        self.assertEqual(first["reclassify"]["classified"], 1)
        self.assertEqual(second["reclassify"]["examined"], 0)
        self.assertEqual(second["reclassify"]["classified"], 0)

    def test_extract_empty_model_response_counts_failure(self) -> None:
        self._add_node("m1", "我住在示例市青禾")
        with mock.patch.object(
            entities, "extract_batch", new=mock.AsyncMock(return_value={})
        ):
            summary = backfill.run(
                self.db, dry_run=False, extract=True, limit=10, batch=5
            )
        self.assertEqual(summary["extract"]["processed"], 0)
        self.assertEqual(summary["extract"]["failed"], 1)
        self.assertEqual(summary["extract"]["remaining"], 1)

    def test_missing_database_raises(self) -> None:
        with self.assertRaises(ValueError):
            backfill.run(os.path.join(self._tmp.name, "missing.sqlite"), dry_run=True)

    def test_extract_runs_batches_concurrently(self) -> None:
        for index in range(4):
            self._add_node(f"m{index}", f"偏好示例{index}")
        active = 0
        peak = 0

        async def fake_extract(
            memories: list[dict[str, Any]],
        ) -> dict[str, dict[str, Any]]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return {
                item["id"]: {
                    "entities": [],
                    "facts": [
                        {
                            "subject": "用户",
                            "predicate": "记录",
                            "object": item["id"],
                        }
                    ],
                }
                for item in memories
            }

        with mock.patch.object(entities, "extract_batch", new=fake_extract):
            summary = backfill.run(
                self.db,
                dry_run=False,
                extract=True,
                limit=4,
                batch=2,
                concurrency=2,
            )
        self.assertEqual(peak, 2)
        self.assertEqual(summary["extract"]["processed"], 4)
        self.assertEqual(summary["extract"]["failed"], 0)

    def test_merge_scope_core_filters_low_mention_entities(self) -> None:
        with store.connect(self.db) as connection:
            for name in ("青禾", "青禾区"):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                    (entities.entity_id(name), name),
                )
            for memory_id in ("m1", "m2"):
                connection.execute(
                    "INSERT INTO entity_mentions "
                    "(entity_id, memory_id, role, confidence, created_at) "
                    "VALUES (?, ?, 'mention', 1.0, 't')",
                    (entities.entity_id("青禾"), memory_id),
                )
            connection.commit()
        summary = backfill.run(
            self.db,
            dry_run=True,
            merge_entities=True,
            limit=10,
            merge_scope="core",
            min_mentions=2,
        )
        self.assertEqual(summary["entity_merges"]["examined"], 1)
        self.assertEqual(summary["entity_merges"]["candidates"], 1)

    def test_merge_entities_rejects_blocked_and_confident_mismatch(self) -> None:
        with store.connect(self.db) as connection:
            for name, kind in (
                ("Claude Code", "other"),
                ("Claude Code 2.1.236", "other"),
                ("星野 A2 Pro", "device"),
                ("星野 A3", "device"),
            ):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, ?, '[]', '{}', 't', 't')",
                    (entities.entity_id(name), name, kind),
                )
            connection.commit()
        rows = [
            (entities.entity_id("Claude Code"), "Claude Code", "other"),
            (entities.entity_id("星野 A3"), "星野 A3", "device"),
        ]
        result = {
            "examined": 0,
            "merged": 0,
            "candidates": 0,
            "rejected": 0,
            "skipped": 0,
        }
        with mock.patch.object(
            entity_merge,
            "judge_merge_candidate",
            new=mock.AsyncMock(
                return_value={
                    "same_entity": False,
                    "confidence": 0.9,
                    "reason": "different",
                }
            ),
        ) as judge:
            asyncio.run(
                backfill._judge_entities(
                    list(rows), self.db, dry_run=False, force=False, result=result
                )
            )
        self.assertEqual(judge.await_count, 1)
        self.assertEqual(result["rejected"], 2)
        self.assertEqual(result["candidates"], 0)
        with mock.patch.object(
            entity_merge, "judge_merge_candidate", new=mock.AsyncMock()
        ) as second_judge:
            second = {
                "examined": 0,
                "merged": 0,
                "candidates": 0,
                "rejected": 0,
                "skipped": 0,
            }
            asyncio.run(
                backfill._judge_entities(
                    list(rows), self.db, dry_run=False, force=False, result=second
                )
            )
        self.assertEqual(second_judge.await_count, 0)
        self.assertEqual(second["skipped"], 2)
        with store.connect(self.db) as connection:
            decisions = {
                (str(row[0]), str(row[1]), row[2])
                for row in connection.execute(
                    "SELECT decision, reason, score FROM entity_merges"
                ).fetchall()
            }
        self.assertEqual(
            decisions,
            {
                ("rejected", "target_extends_source", None),
                ("rejected", "not_same_entity", 0.9),
            },
        )

    def test_merge_entities_auto_resolves_unavailable_candidate(self) -> None:
        with store.connect(self.db) as connection:
            target = entities.entity_id("星野 C2 Pro")
            source = entities.entity_id("星野 C3")
            for eid, name in ((target, "星野 C2 Pro"), (source, "星野 C3")):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, 'device', '[]', '{}', 't', 't')",
                    (eid, name),
                )
            connection.commit()
        entity_merge.record_merge_candidate(
            source, target, reason="judge_unavailable", db_path=self.db
        )
        result = {
            "examined": 0,
            "merged": 0,
            "candidates": 0,
            "rejected": 0,
            "skipped": 0,
        }
        with (
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=None
            ),
            mock.patch.object(
                entity_merge,
                "judge_merge_candidate",
                new=mock.AsyncMock(
                    return_value={
                        "same_entity": True,
                        "confidence": 0.9,
                        "reason": "same",
                    }
                ),
            ),
        ):
            asyncio.run(
                backfill._judge_entities(
                    [(source, "星野 C3", "device")],
                    self.db,
                    dry_run=False,
                    force=False,
                    result=result,
                )
            )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT decision FROM entity_merges ORDER BY merge_id"
            ).fetchall()
            meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
        self.assertEqual(result["merged"], 1)
        self.assertEqual(rows, [("approved",), ("auto",)])
        self.assertEqual(meta["merged_into"], target)

    def test_rollback_invalid_auto_merge_restores_snapshot_state(self) -> None:
        with store.connect(self.db) as connection:
            source = entities._ensure_entity(connection, "LangChain", "t")
            target = entities._ensure_entity(
                connection, "https://blog.langchain.com/rss/", "t"
            )
            obj = entities._ensure_entity(connection, "RSS", "t")
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
                "created_at, metadata, valid_from, supports, contradicts, category, "
                "slot, polarity, confidence) VALUES "
                "(?, ?, 'fact', 'has', 1.0, 't', '{}', 't', 1, 0, 'other', '', '', 0.9)",
                (source, obj),
            )
            connection.commit()
        stamp = (datetime.now() - timedelta(minutes=1)).strftime("%Y%m%d%H%M%S")
        snapshot = Path(self._tmp.name) / f"graph.pre-fact-backfill-{stamp}.sqlite"
        raw = sqlite3.connect(self.db)
        try:
            raw.execute("VACUUM INTO ?", (str(snapshot),))
        finally:
            raw.close()
        entity_merge.merge_entities(
            source,
            target,
            decision="auto",
            reason="bad url",
            score=0.9,
            db_path=self.db,
        )
        time.sleep(1.05)
        dry = backfill.run(self.db, dry_run=True, rollback_invalid_merges=True)
        self.assertEqual(dry["rollback"]["suspicious"], 1)
        self.assertEqual(dry["rollback"]["rolled_back"], 0)
        with store.connect(self.db) as connection:
            meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
        self.assertIn("merged_into", meta)
        applied = backfill.run(self.db, dry_run=False, rollback_invalid_merges=True)
        self.assertEqual(applied["rollback"]["rolled_back"], 1)
        with store.connect(self.db) as connection:
            meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
            edges = connection.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id=? AND to_id=?",
                (source, obj),
            ).fetchone()[0]
            rollback_rows = connection.execute(
                "SELECT COUNT(*) FROM entity_merges WHERE decision='rollback'"
            ).fetchone()[0]
        self.assertNotIn("merged_into", meta)
        self.assertEqual(edges, 1)
        self.assertEqual(rollback_rows, 1)


if __name__ == "__main__":
    unittest.main()
