"""Synthetic tests for anchor-worthy facts, supersede repair and reconciliation."""

import asyncio
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchor_recall,
    anchors,
    entities,
    entity_merge,
    fact_relevance,
    hot,
    store,
)

ROOT = Path(__file__).resolve().parents[1]
_T = TypeVar("_T")


async def _resolve(awaitable: Awaitable[_T]) -> _T:
    return await awaitable


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = _load_script("backfill_memory_facts")
reconcile = _load_script("reconcile_memory_facts")


def _add_node(
    connection: sqlite3.Connection,
    node_id: str,
    *,
    status: str = "active",
    created_at: str = "2026-12-17T10:00:00",
    fact: str = "",
) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO memory_nodes "
        "(node_id, layer, type, status, content_hash, title, source_file, "
        "created_at, updated_at, metadata) VALUES "
        "(?, 'hot', '', ?, ?, ?, '', ?, ?, ?)",
        (
            node_id,
            status,
            node_id,
            node_id,
            created_at,
            created_at,
            json.dumps({"fact": fact or node_id, "importance": 5}, ensure_ascii=False),
        ),
    )


def _entity(connection: sqlite3.Connection, name: str) -> str:
    eid = anchors.canonical_entity_id(name)
    connection.execute(
        "INSERT OR IGNORE INTO entities "
        "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
        "VALUES (?, ?, '', '[]', '{}', 't', 't')",
        (eid, name),
    )
    return eid


def _insert_fact(
    connection: sqlite3.Connection,
    subject: str,
    predicate: str,
    obj: str,
    *,
    evidence: Sequence[str] = (),
    slot: str = "",
    functional: int | None = 0,
    confidence: float | None = 0.9,
    supports: int = 1,
    valid_from: str = "2026-12-17T10:00:00",
    worthy: int | None = 1,
    category: str = "",
) -> int:
    left = _entity(connection, subject)
    right = _entity(connection, obj)
    connection.execute(
        "INSERT INTO memory_edges "
        "(from_id, to_id, type, predicate, weight, created_at, metadata, "
        "valid_from, supports, contradicts, category, slot, polarity, confidence, "
        "anchor_worthy, anchor_reason, functional) "
        "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, ?, ?, 0, ?, ?, '', ?, ?, '', ?)",
        (
            left,
            right,
            predicate,
            json.dumps({"evidence": list(evidence)}, ensure_ascii=False),
            valid_from,
            supports,
            category,
            slot,
            confidence,
            worthy,
            functional,
        ),
    )
    row = connection.execute(
        "SELECT edge_id FROM memory_edges WHERE from_id=? AND to_id=? "
        "AND type='fact' AND predicate=?",
        (left, right, predicate),
    ).fetchone()
    assert row is not None
    return int(row[0])


class AnchorWorthyFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = "u-flow"
        anchors.ensure_default_anchors(
            self.user_id, db_path=self.db, refresh_embedding=False
        )
        entities.store_batch(
            {
                "m0": {
                    "entities": [{"name": "self", "role": "self", "aliases": ["我"]}],
                    "facts": [],
                }
            },
            db_path=self.db,
        )
        with store.connect(self.db) as connection:
            for index in range(1, 12):
                _add_node(connection, f"m{index}", fact=f"memory {index}")
            _entity(connection, "测试地点")
            for fact in (
                {
                    "subject": "测试地点",
                    "predicate": "位于",
                    "object": "测试省",
                    "category": "location",
                    "slot": "location",
                    "anchor_worthy": True,
                    "anchor_reason": "stable location",
                    "functional": True,
                },
                {
                    "subject": "测试地点",
                    "predicate": "记录",
                    "object": "施工进度",
                    "category": "task_meta",
                    "slot": "",
                    "anchor_worthy": False,
                    "anchor_reason": "task progress",
                    "functional": False,
                },
            ):
                evidence = "m9" if fact["predicate"] == "位于" else "m10"
                entities.merge_fact(
                    connection,
                    fact,
                    evidence,
                    now="2026-12-17T10:00:00",
                )
            entities.merge_fact(
                connection,
                {
                    "subject": "测试地点",
                    "predicate": "待判定",
                    "object": "未定内容",
                    "category": "open_tag",
                },
                "m11",
                now="2026-12-17T10:00:00",
            )
            connection.commit()
        with store.connect(self.db) as connection:
            anchors.promote_entity(
                anchors.canonical_entity_id("测试地点"),
                explicit=True,
                kind="place",
                db_path=self.db,
            )
            for spec in (
                (
                    "self",
                    "居住于",
                    "测试城",
                    "LivingPlace",
                    "Residence",
                    True,
                    True,
                    "m1",
                ),
                (
                    "self",
                    "拥有",
                    "测试相机",
                    "possession",
                    "",
                    True,
                    False,
                    "m2",
                ),
                (
                    "self",
                    "不喜欢",
                    "测试菜",
                    "custom-preference",
                    "",
                    True,
                    False,
                    "m3",
                ),
                (
                    "self",
                    "推进",
                    "任务甲",
                    "task_meta",
                    "",
                    False,
                    False,
                    "m4",
                ),
                (
                    "self",
                    "配置",
                    "开发配置",
                    "technical",
                    "",
                    False,
                    False,
                    "m5",
                ),
                (
                    "self",
                    "咨询",
                    "迁移方案",
                    "consultation",
                    "",
                    False,
                    False,
                    "m6",
                ),
                (
                    "self",
                    "提及",
                    "工作细节",
                    "event",
                    "",
                    False,
                    False,
                    "m7",
                ),
            ):
                (
                    subject,
                    predicate,
                    obj,
                    category,
                    slot,
                    worthy,
                    functional,
                    evidence,
                ) = spec
                entities.merge_fact(
                    connection,
                    {
                        "subject": subject,
                        "predicate": predicate,
                        "object": obj,
                        "category": category,
                        "slot": slot,
                        "polarity": "negative" if predicate == "不喜欢" else "positive",
                        "confidence": 0.9,
                        "anchor_worthy": worthy,
                        "anchor_reason": "synthetic judgment",
                        "functional": functional,
                    },
                    evidence,
                    now="2026-12-17T10:00:00",
                )
            connection.commit()
        with store.connect(self.db) as connection:
            entities.merge_fact(
                connection,
                {
                    "subject": "self",
                    "predicate": "待判定",
                    "object": "未定偏好",
                    "category": "open_tag",
                },
                "m8",
                now="2026-12-17T10:00:00",
            )
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_profiles_keep_only_anchor_worthy_facts_and_negative_preferences(
        self,
    ) -> None:
        profile = anchors.anchor_profile("self", user_id=self.user_id, db_path=self.db)
        assert profile is not None
        objects = {fact["object"] for fact in profile["facts"]}
        self.assertEqual(objects, {"测试城", "测试相机", "测试菜"})
        self.assertEqual(profile["unjudged_count"], 1)
        self.assertEqual(profile["non_anchor_count"], 4)
        home = next(fact for fact in profile["facts"] if fact["object"] == "测试城")
        self.assertEqual(home["category"], "livingplace")
        self.assertEqual(home["slot"], "residence")
        self.assertTrue(home["anchor_worthy"])
        dislike = next(fact for fact in profile["facts"] if fact["object"] == "测试菜")
        self.assertEqual(dislike["polarity"], "negative")
        place = anchors.anchor_profile(
            "测试地点", user_id=self.user_id, db_path=self.db
        )
        assert place is not None
        self.assertEqual({fact["object"] for fact in place["facts"]}, {"测试省"})
        self.assertEqual(place["unjudged_count"], 1)
        self.assertEqual(place["non_anchor_count"], 1)

    def test_list_and_recall_expose_strong_counts_and_unjudged(self) -> None:
        rows = {
            row["name"]: row
            for row in anchors.list_anchors(include_implicit=True, db_path=self.db)
        }
        self.assertEqual(rows["self"]["fact_count"], 3)
        self.assertEqual(rows["self"]["total_fact_count"], 8)
        self.assertEqual(rows["self"]["unjudged_count"], 1)
        self.assertEqual(rows["测试地点"]["fact_count"], 1)
        self.assertEqual(rows["测试地点"]["total_fact_count"], 3)
        self.assertEqual(rows["测试地点"]["unjudged_count"], 1)
        with (
            mock.patch.object(server_embed, "embed_texts", return_value=[]),
            mock.patch.object(fact_relevance.rerank, "get_reranker", return_value=None),
        ):
            meta: dict[str, Any] = {}
            profiles, _ = anchor_recall.recall_anchors(
                "我和测试地点准备出行",
                user_id=self.user_id,
                fuzzy=False,
                touch=False,
                query_text="我和测试地点准备出行",
                max_chars=10000,
                meta=meta,
                db_path=self.db,
            )
        by_name = {profile["name"]: profile for profile in profiles}
        self.assertEqual(
            {fact["object"] for fact in by_name["self"]["facts"]},
            {"测试城", "测试相机", "测试菜"},
        )
        self.assertEqual(
            {fact["object"] for fact in by_name["测试地点"]["facts"]},
            {"测试省"},
        )
        self.assertNotIn(
            "未定偏好", {fact["object"] for fact in by_name["self"]["facts"]}
        )
        self.assertTrue(meta["truncated"] is False or "truncated" in meta)
        self.assertIn("facts_remaining", meta)
        self.assertEqual(meta["unjudged_count"], 2)


class SupersedeFactCorrectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = "u-sup"
        anchors.ensure_default_anchors(
            self.user_id, db_path=self.db, refresh_embedding=False
        )
        with store.connect(self.db) as connection:
            _add_node(connection, "m_old", fact="我住在测试旧城")
            _add_node(connection, "m_keep", fact="我喜欢测试茶")
            connection.commit()
            entities.merge_fact(
                connection,
                {
                    "subject": "self",
                    "predicate": "居住于",
                    "object": "测试旧城",
                    "category": "profile",
                    "slot": "residence",
                    "anchor_worthy": True,
                    "anchor_reason": "old residence",
                    "functional": True,
                },
                "m_old",
                now="2026-12-17T10:00:00",
            )
            for evidence in ("m_old", "m_keep"):
                entities.merge_fact(
                    connection,
                    {
                        "subject": "self",
                        "predicate": "喜欢",
                        "object": "测试茶",
                        "category": "preference",
                        "slot": "",
                        "anchor_worthy": True,
                        "anchor_reason": "stable preference",
                        "functional": False,
                    },
                    evidence,
                    now="2026-12-17T10:00:00",
                )
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_remember_supersedes_retires_exclusive_facts_and_keeps_mixed(self) -> None:
        class FakeHot:
            def __init__(self) -> None:
                self.records: dict[str, dict[str, Any]] = {
                    "m_old": {"memory": "我住在测试旧城", "metadata": {}}
                }
                self.added: list[tuple[str, dict[str, Any]]] = []

            def get(self, memory_id: str) -> dict[str, Any] | None:
                return self.records.get(memory_id)

            def add(self, text: str, **kwargs: Any) -> dict[str, Any]:
                self.added.append((text, kwargs))
                return {"results": [{"id": "m_new"}]}

        fake = FakeHot()
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=fake),
            mock.patch.object(hot, "_active_similar", return_value=[]),
            mock.patch.object(hot, "_update_metadata", return_value=True),
            mock.patch.object(hot, "_mark_cold_stale", return_value=0),
        ):
            result = hot._write_memory(
                {"content": "我搬到测试新城", "supersedes": ["m_old"]},
                "2026-12-18T10:00:00",
                db_path=self.db,
            )
        self.assertTrue(result["success"])
        self.assertEqual(result["memory_id"], "m_new")
        self.assertEqual(result["superseded"], ["m_old"])
        with store.connect(self.db) as connection:
            old_edge = connection.execute(
                "SELECT valid_to, metadata FROM memory_edges "
                "WHERE type='fact' AND predicate='居住于'"
            ).fetchone()
            mixed_edge = connection.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges "
                "WHERE type='fact' AND predicate='喜欢'"
            ).fetchone()
        self.assertIsNotNone(old_edge[0])
        old_meta = json.loads(old_edge[1])
        self.assertEqual(old_meta["closed_reason"], "superseded")
        self.assertEqual(old_meta["superseded_memory_ids"], ["m_old"])
        self.assertIsNone(mixed_edge[0])
        self.assertEqual(mixed_edge[1], 1)
        mixed_meta = json.loads(mixed_edge[2])
        self.assertEqual(mixed_meta["evidence"], ["m_keep"])
        self.assertEqual(mixed_meta["superseded_evidence"], ["m_old"])
        profile = anchors.anchor_profile("self", user_id=self.user_id, db_path=self.db)
        assert profile is not None
        self.assertEqual({fact["object"] for fact in profile["facts"]}, {"测试茶"})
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
                        "anchor_reason": "new residence of the subject",
                    }
                ]
            }
        )
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "chat", return_value=validated),
        ):
            entities.store_facts(
                {
                    "m_new": {
                        "facts": [
                            {
                                "subject": "self",
                                "predicate": "居住于",
                                "object": "测试新城",
                                "category": "profile",
                                "slot": "residence",
                                "anchor_worthy": True,
                                "anchor_reason": "new residence",
                                "functional": True,
                            }
                        ]
                    }
                },
                db_path=self.db,
                now="2026-12-18T10:00:00",
                memory_texts={"m_new": "合成主体直接陈述本人搬到测试新城。"},
            )
        updated = anchors.anchor_profile("self", user_id=self.user_id, db_path=self.db)
        assert updated is not None
        self.assertEqual(
            {fact["object"] for fact in updated["facts"]} | {"测试茶"},
            {"测试新城", "测试茶"},
        )
        self.assertNotIn("测试旧城", {fact["object"] for fact in updated["facts"]})


class FactConflictTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _merge(
        self,
        connection: sqlite3.Connection,
        fact: dict[str, Any],
        evidence: str,
        now: str,
    ) -> str:
        return entities.merge_fact(connection, fact, evidence, now=now)

    def test_slot_and_functional_conflicts_close_old_edge(self) -> None:
        with store.connect(self.db) as connection:
            self._merge(
                connection,
                {
                    "subject": "self",
                    "predicate": "居住于",
                    "object": "城甲",
                    "category": "CustomHome",
                    "slot": "Residence",
                    "anchor_worthy": True,
                    "functional": True,
                },
                "m1",
                "2026-12-17T10:00:00",
            )
            self._merge(
                connection,
                {
                    "subject": "self",
                    "predicate": "居住于",
                    "object": "城乙",
                    "category": "CustomHome",
                    "slot": "Residence",
                    "anchor_worthy": True,
                    "functional": True,
                },
                "m2",
                "2026-12-18T10:00:00",
            )
            old = connection.execute(
                "SELECT valid_to, contradicts, metadata, category, slot "
                "FROM memory_edges WHERE predicate='居住于' AND to_id=?",
                (entities.entity_id("城甲"),),
            ).fetchone()
            new = connection.execute(
                "SELECT valid_to, supports FROM memory_edges "
                "WHERE predicate='居住于' AND to_id=?",
                (entities.entity_id("城乙"),),
            ).fetchone()
            self.assertIsNotNone(old[0])
            self.assertEqual(old[1], 1)
            self.assertEqual(json.loads(old[2])["closed_reason"], "contradicted")
            self.assertEqual(old[3], "customhome")
            self.assertEqual(old[4], "residence")
            self.assertIsNone(new[0])
            self.assertEqual(new[1], 1)
            self._merge(
                connection,
                {
                    "subject": "self",
                    "predicate": "首选联系方式",
                    "object": "邮箱甲",
                    "slot": "",
                    "anchor_worthy": True,
                    "functional": True,
                },
                "m3",
                "2026-12-17T10:00:00",
            )
            self._merge(
                connection,
                {
                    "subject": "self",
                    "predicate": "首选联系方式",
                    "object": "邮箱乙",
                    "slot": "",
                    "anchor_worthy": True,
                    "functional": True,
                },
                "m4",
                "2026-12-18T10:00:00",
            )
            old_contact = connection.execute(
                "SELECT valid_to, contradicts FROM memory_edges "
                "WHERE predicate='首选联系方式' AND to_id=?",
                (entities.entity_id("邮箱甲"),),
            ).fetchone()
            self.assertIsNotNone(old_contact[0])
            self.assertEqual(old_contact[1], 1)
            connection.commit()

    def test_multi_value_predicates_are_not_closed(self) -> None:
        with store.connect(self.db) as connection:
            for index, (obj, evidence) in enumerate(
                (("测试茶", "m1"), ("测试咖啡", "m2")), start=1
            ):
                self._merge(
                    connection,
                    {
                        "subject": "self",
                        "predicate": "喜欢",
                        "object": obj,
                        "slot": "",
                        "anchor_worthy": True,
                        "functional": False,
                    },
                    evidence,
                    f"2026-12-1{index}T10:00:00",
                )
            rows = connection.execute(
                "SELECT valid_to, contradicts FROM memory_edges "
                "WHERE predicate='喜欢' ORDER BY edge_id"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row[0] is None and row[1] == 0 for row in rows))
            connection.commit()

    def test_merge_entities_keeps_multi_value_facts(self) -> None:
        with store.connect(self.db) as connection:
            source = _entity(connection, "来源甲")
            target = _entity(connection, "目标甲")
            for evidence, obj in (("m1", "测试茶"), ("m2", "测试咖啡")):
                for subject in ("来源甲", "目标甲"):
                    _insert_fact(
                        connection,
                        subject,
                        f"喜欢_{obj}",
                        obj,
                        evidence=[evidence],
                        slot="",
                        functional=0,
                        worthy=0,
                    )
            connection.commit()
        entity_merge.merge_entities(source, target, db_path=self.db)
        with store.connect(self.db) as connection:
            active = connection.execute(
                "SELECT predicate, valid_to IS NULL FROM memory_edges "
                "WHERE from_id=? AND type='fact' AND predicate LIKE '喜欢_%'",
                (target,),
            ).fetchall()
            remaining = connection.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id=? "
                "AND type='fact' AND predicate LIKE '喜欢_%'",
                (source,),
            ).fetchone()[0]
        self.assertEqual(len(active), 2)
        self.assertTrue(all(row[1] == 1 for row in active))
        self.assertEqual(remaining, 0)


class AnchorRejudgeBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()
            for index in range(1, 6):
                _add_node(connection, f"m{index}", fact=f"fact {index}")
                entities.merge_fact(
                    connection,
                    {
                        "subject": "self",
                        "predicate": f"谓词{index}",
                        "object": f"客体{index}",
                    },
                    f"m{index}",
                    now="2026-12-17T10:00:00",
                )
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fake_achat(self, unknown_id: int) -> Callable[..., Awaitable[str]]:
        async def fake(prompt: str, **kwargs: Any) -> str:
            ids: list[int] = []
            for line in prompt.splitlines():
                parts = line.split(" | ")
                if len(parts) >= 4 and parts[0].strip().isdigit():
                    ids.append(int(parts[0].strip()))
            facts: list[dict[str, Any]] = []
            for edge_id in ids:
                if edge_id == unknown_id:
                    facts.append({"id": str(edge_id), "anchor_reason": "unsure"})
                    continue
                worthy = edge_id % 2 == 0
                facts.append(
                    {
                        "id": str(edge_id),
                        "anchor_worthy": worthy,
                        "subject_bound": worthy,
                        "session_independent": worthy,
                        "source_direct": worthy,
                        "source_about_subject": worthy,
                        "personal_attribute": worthy,
                        "stable_general": worthy,
                        "profile_value": worthy,
                        "anchor_reason": "stable" if worthy else "task detail",
                        "functional": False,
                    }
                )
            facts.append({"id": "999999", "anchor_worthy": True})
            return json.dumps({"facts": facts}, ensure_ascii=False)

        return fake

    def test_rejudge_pages_cursor_dry_run_and_unknown_counts(self) -> None:
        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock()
        ) as chat:
            dry = backfill.run(
                self.db,
                dry_run=True,
                rejudge_anchors=True,
                limit=2,
                classify_batch=10,
            )
            offset_dry = backfill.run(
                self.db,
                dry_run=True,
                rejudge_anchors=True,
                limit=2,
                offset=2,
                classify_batch=10,
            )
        self.assertEqual(chat.await_count, 0)
        self.assertIsNone(dry["backup"])
        report = dry["rejudge_anchors"]
        self.assertEqual(report["examined"], 2)
        self.assertEqual(report["remaining"], 3)
        self.assertTrue(report["truncated"])
        self.assertTrue(report["next_cursor"])
        offset_report = offset_dry["rejudge_anchors"]
        self.assertEqual(offset_report["examined"], 2)
        self.assertEqual(offset_report["remaining"], 1)
        self.assertTrue(offset_report["truncated"])
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("graph.pre-fact-backfill-*"))), 0
        )
        with store.connect(self.db) as connection:
            values = connection.execute(
                "SELECT anchor_worthy FROM memory_edges ORDER BY edge_id"
            ).fetchall()
        self.assertEqual([row[0] for row in values], [None] * 5)
        fake = self._fake_achat(unknown_id=5)
        with mock.patch.object(
            backfill.llm_client,
            "achat",
            new=mock.AsyncMock(side_effect=fake),
        ):
            first = backfill.run(
                self.db,
                dry_run=False,
                rejudge_anchors=True,
                limit=2,
                classify_batch=10,
            )
            second = backfill.run(
                self.db,
                dry_run=False,
                rejudge_anchors=True,
                limit=2,
                cursor=first["rejudge_anchors"]["next_cursor"],
                classify_batch=10,
            )
            third = backfill.run(
                self.db,
                dry_run=False,
                rejudge_anchors=True,
                limit=2,
                cursor=second["rejudge_anchors"]["next_cursor"],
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
        first_report = first["rejudge_anchors"]
        second_report = second["rejudge_anchors"]
        third_report = third["rejudge_anchors"]
        self.assertEqual(first_report["examined"], 2)
        self.assertEqual(first_report["judged"], 2)
        self.assertEqual(first_report["true"] + first_report["false"], 2)
        self.assertEqual(first_report["remaining"], 3)
        self.assertTrue(first_report["truncated"])
        self.assertEqual(second_report["examined"], 2)
        self.assertEqual(second_report["remaining"], 1)
        self.assertTrue(second_report["truncated"])
        self.assertTrue(second_report["next_cursor"])
        self.assertEqual(third_report["examined"], 1)
        self.assertEqual(third_report["judged"], 0)
        self.assertEqual(third_report["unknown"], 1)
        self.assertEqual(third_report["remaining"], 0)
        self.assertFalse(third_report["truncated"])
        self.assertEqual(third_report["next_cursor"], "")
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT edge_id, anchor_worthy, metadata FROM memory_edges "
                "ORDER BY edge_id"
            ).fetchall()
        self.assertIsNotNone(rows[0][1])
        self.assertIsNotNone(rows[1][1])
        self.assertIsNotNone(rows[2][1])
        self.assertIsNotNone(rows[3][1])
        self.assertIsNone(rows[4][1])
        self.assertTrue(json.loads(rows[0][2]).get("anchor_judged"))
        self.assertFalse(json.loads(rows[4][2]).get("anchor_judged", False))

    def test_rejudge_failure_counts_batch(self) -> None:
        async def failing(prompt: str, **kwargs: Any) -> None:
            raise RuntimeError("llm unavailable")

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=failing)
        ):
            summary = backfill.run(
                self.db,
                dry_run=False,
                rejudge_anchors=True,
                limit=2,
                classify_batch=10,
            )
        report = summary["rejudge_anchors"]
        self.assertEqual(report["examined"], 2)
        self.assertEqual(report["failed"], 2)
        self.assertEqual(report["unknown"], 2)
        self.assertEqual(report["judged"], 0)


class ReconcileFactsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()
            _add_node(
                connection,
                "old",
                status="superseded",
                created_at="2026-01-01T00:00:00",
            )
            _add_node(
                connection,
                "keep",
                status="active",
                created_at="2026-01-02T00:00:00",
            )
            _add_node(
                connection,
                "dn_old",
                status="active",
                created_at="2026-01-03T00:00:00",
            )
            _add_node(
                connection,
                "dn_new",
                status="active",
                created_at="2026-01-04T00:00:00",
            )
            self.edge_ids = {}
            self.edge_ids["old_only"] = _insert_fact(
                connection, "self", "旧专属", "旧内容", evidence=["old"]
            )
            self.edge_ids["mixed"] = _insert_fact(
                connection,
                "self",
                "混用",
                "保留内容",
                evidence=["old", "keep"],
                supports=2,
            )
            self.edge_ids["dispute_old"] = _insert_fact(
                connection, "self", "争议旧", "争议内容", evidence=["dn_old"]
            )
            self.edge_ids["dispute_mixed"] = _insert_fact(
                connection,
                "self",
                "争议混合",
                "争议保留",
                evidence=["dn_old", "dn_new"],
                supports=2,
            )
            self.edge_ids["ok"] = _insert_fact(
                connection, "self", "正常", "正常内容", evidence=["keep"]
            )
            self.conflict_keep = _insert_fact(
                connection,
                "另一主体",
                "住所",
                "城甲",
                evidence=["keep"],
                slot="residence",
                functional=None,
                confidence=0.9,
                supports=2,
            )
            self.conflict_drop = _insert_fact(
                connection,
                "另一主体",
                "住所",
                "城乙",
                evidence=["keep"],
                slot="residence",
                functional=None,
                confidence=0.4,
                supports=1,
            )
            connection.execute(
                "INSERT INTO memory_edges "
                "(from_id, to_id, type, predicate, weight, created_at, metadata) "
                "VALUES ('dn_new', 'dn_old', 'disputes', '', 1.0, 't', '{}')"
            )
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reconcile_pages_dry_run_apply_backup_and_idempotence(self) -> None:
        dry = reconcile.run(self.db, dry_run=True, limit=3)
        self.assertIsNone(dry["backup"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["examined"], 3)
        self.assertEqual(dry["remaining"], 4)
        self.assertTrue(dry["truncated"])
        self.assertTrue(dry["next_cursor"])
        self.assertGreater(dry["closed"], 0)
        self.assertGreater(dry["updated_support"], 0)
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("graph.pre-reconcile-*"))), 0
        )
        with store.connect(self.db) as connection:
            active = connection.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE type='fact' "
                "AND valid_to IS NULL"
            ).fetchone()[0]
        self.assertEqual(active, 7)
        first = reconcile.run(self.db, dry_run=False, limit=3)
        self.assertTrue(first["backup"])
        self.assertTrue(Path(first["backup"]).exists())
        connection = sqlite3.connect(first["backup"])
        try:
            self.assertEqual(
                connection.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )
        finally:
            connection.close()
        self.assertEqual(first["examined"], 3)
        self.assertEqual(first["remaining"], 4)
        self.assertTrue(first["truncated"])
        self.assertTrue(first["next_cursor"])
        second = reconcile.run(
            self.db,
            dry_run=False,
            limit=10,
            cursor=first["next_cursor"],
        )
        self.assertEqual(second["examined"], 4)
        self.assertEqual(second["remaining"], 0)
        self.assertFalse(second["truncated"])
        self.assertEqual(second["next_cursor"], "")
        self.assertGreaterEqual(second["conflicts_closed"], 1)
        with store.connect(self.db) as connection:
            old_only = connection.execute(
                "SELECT valid_to, metadata FROM memory_edges WHERE edge_id=?",
                (self.edge_ids["old_only"],),
            ).fetchone()
            mixed = connection.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges WHERE edge_id=?",
                (self.edge_ids["mixed"],),
            ).fetchone()
            dispute_old = connection.execute(
                "SELECT valid_to, metadata FROM memory_edges WHERE edge_id=?",
                (self.edge_ids["dispute_old"],),
            ).fetchone()
            dispute_mixed = connection.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges WHERE edge_id=?",
                (self.edge_ids["dispute_mixed"],),
            ).fetchone()
            conflict_keep = connection.execute(
                "SELECT valid_to FROM memory_edges WHERE edge_id=?",
                (self.conflict_keep,),
            ).fetchone()
            conflict_drop = connection.execute(
                "SELECT valid_to, contradicts, metadata FROM memory_edges WHERE edge_id=?",
                (self.conflict_drop,),
            ).fetchone()
        self.assertIsNotNone(old_only[0])
        self.assertEqual(
            json.loads(old_only[1])["closed_reason"], "superseded_evidence"
        )
        self.assertEqual(json.loads(old_only[1])["superseded_memory_ids"], ["old"])
        self.assertIsNone(mixed[0])
        self.assertEqual(mixed[1], 1)
        mixed_meta = json.loads(mixed[2])
        self.assertEqual(mixed_meta["evidence"], ["keep"])
        self.assertEqual(mixed_meta["superseded_evidence"], ["old"])
        self.assertIsNotNone(dispute_old[0])
        self.assertEqual(
            json.loads(dispute_old[1])["superseded_memory_ids"], ["dn_old"]
        )
        self.assertIsNone(dispute_mixed[0])
        self.assertEqual(dispute_mixed[1], 1)
        self.assertEqual(json.loads(dispute_mixed[2])["evidence"], ["dn_new"])
        self.assertIsNone(conflict_keep[0])
        self.assertIsNotNone(conflict_drop[0])
        self.assertEqual(conflict_drop[1], 1)
        self.assertEqual(
            json.loads(conflict_drop[2])["closed_reason"], "reconciled_conflict"
        )
        with store.connect(self.db) as connection:
            before = connection.execute(
                "SELECT edge_id, valid_to, supports, metadata FROM memory_edges "
                "ORDER BY edge_id"
            ).fetchall()
        again = reconcile.run(self.db, dry_run=False, limit=100)
        self.assertEqual(again["closed"], 0)
        self.assertEqual(again["updated_support"], 0)
        self.assertEqual(again["conflicts_closed"], 0)
        self.assertEqual(again["remaining"], 0)
        with store.connect(self.db) as connection:
            after = connection.execute(
                "SELECT edge_id, valid_to, supports, metadata FROM memory_edges "
                "ORDER BY edge_id"
            ).fetchall()
        self.assertEqual(before, after)

    def test_missing_db_argument_reports_error(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GATEWAY_HOME", None)
            with self.assertRaises(SystemExit):
                reconcile._default_db()


class RecallRemainingTest(unittest.TestCase):
    def test_remaining_sums_all_dropped_buckets_and_anchor_remaining(self) -> None:
        anchor_payload: list[dict[str, Any]] = [
            {
                "name": "self",
                "facts": [{"predicate": "p" * 1200, "object": "x" * 200}],
                "memories": [],
                "related": [],
            }
        ]

        def fake_recall(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
            meta = kwargs.get("meta")
            if meta is not None:
                meta.update(
                    {
                        "truncated": True,
                        "remaining": 2,
                        "facts_remaining": 2,
                        "dropped": {
                            "facts": 1,
                            "memories": 0,
                            "related": 0,
                            "profiles": 0,
                        },
                    }
                )
            return anchor_payload, 10

        class FakePipeline:
            def run_query(
                self, request: object, limit: int, filters: object, name: str
            ) -> dict[str, Any]:
                return {
                    "results": [
                        {
                            "id": f"r{index}",
                            "layer": "hot",
                            "content": "x" * 300,
                            "score": 0.9,
                        }
                        for index in range(3)
                    ],
                    "related": [],
                    "candidates": [],
                    "status": "ok",
                    "filtered": 0,
                    "errors": [],
                    "trace_id": "t",
                }

        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_recall_tools,
                "_build_recall_pipeline",
                return_value=FakePipeline(),
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(config, "memory_anchors_fuzzy_match", return_value=False),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_chars",
                return_value=400,
            ),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_anchors",
                return_value=1,
            ),
            mock.patch.object(
                config,
                "memory_anchors_recall_max_related",
                return_value=0,
            ),
            mock.patch.object(
                server_recall_tools, "memory_neuron_eval_freeze", return_value=True
            ),
            mock.patch.object(anchors, "ensure_default_anchors", return_value=""),
            mock.patch.object(anchor_recall, "recall_anchors", side_effect=fake_recall),
        ):
            with bind_tenant_context(TenantContext.default_local()):
                blocks = asyncio.run(
                    _resolve(
                        server_recall_tools._handle_recall(
                            {"keywords": ["测试"], "query": "测试", "max_chars": 1600}
                        )
                    )
                )
        payload = json.loads(blocks[0].text)
        dropped = payload["dropped"]
        self.assertGreater(dropped["results"], 0)
        self.assertEqual(payload["remaining"], sum(dropped.values()) + 2)
        self.assertTrue(payload["truncated"])


if __name__ == "__main__":
    unittest.main()
