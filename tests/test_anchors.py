"""Tests for memory anchors core: defaults, promotion, resolution and profiles."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import AbstractContextManager
from unittest import mock

from agent_gateway.core import config
from agent_gateway.core import embedder as server_embed
from agent_gateway.services.memory import anchors, entities, store
from agent_gateway.services.memory import anchor_facts
from agent_gateway.services.memory import anchor_recall  # noqa: E402


def _connect(db: str) -> AbstractContextManager[sqlite3.Connection]:
    return store.connect(db)


def _add_entity(connection: sqlite3.Connection, name: str, kind: str = "") -> str:
    key = entities.entity_id(name)
    now = "2026-12-16T10:00:00"
    connection.execute(
        "INSERT OR IGNORE INTO entities "
        "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
        "VALUES (?, ?, ?, '[]', '{}', ?, ?)",
        (key, name, kind, now, now),
    )
    return key


def _add_node(
    connection: sqlite3.Connection,
    node_id: str,
    fact: str,
    *,
    importance: int = 5,
    status: str = "active",
    created_at: str = "2026-12-16T10:00:00",
) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO memory_nodes "
        "(node_id, layer, type, status, content_hash, title, source_file, "
        "created_at, updated_at, metadata) VALUES (?, 'hot', '', ?, ?, ?, '', ?, ?, ?)",
        (
            node_id,
            status,
            node_id,
            node_id,
            created_at,
            created_at,
            json.dumps({"fact": fact, "importance": importance}, ensure_ascii=False),
        ),
    )


def _add_fact(
    connection: sqlite3.Connection,
    subject_id: str,
    object_id: str,
    predicate: str,
    *,
    evidence: list[str] | None = None,
    supports: int = 1,
    valid_from: str = "2026-12-16T10:00:00",
    valid_to: str | None = None,
    category: str = "profile",
    slot: str = "",
    polarity: str = "",
    confidence: float | None = None,
    anchor_worthy: bool | None = True,
    anchor_reason: str = "",
    functional: bool | None = None,
) -> None:
    meta = {"evidence": list(evidence or [])}
    connection.execute(
        "INSERT INTO memory_edges "
        "(from_id, to_id, type, predicate, weight, created_at, metadata, "
        "valid_from, valid_to, supports, contradicts, category, slot, polarity, "
        "confidence, anchor_worthy, anchor_reason, functional) "
        "VALUES (?, ?, 'fact', ?, 1.0, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(from_id, to_id, type, predicate) DO UPDATE SET "
        "supports=excluded.supports, valid_to=excluded.valid_to",
        (
            subject_id,
            object_id,
            predicate,
            valid_from,
            json.dumps(meta, ensure_ascii=False),
            valid_from,
            valid_to,
            supports,
            category,
            slot,
            polarity,
            confidence,
            None if anchor_worthy is None else int(bool(anchor_worthy)),
            anchor_reason,
            None if functional is None else int(bool(functional)),
        ),
    )


class DefaultAnchorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_anchor_is_single_and_idempotent(self) -> None:
        first = anchors.ensure_default_anchors("u1", db_path=self.db)
        second = anchors.ensure_default_anchors("u1", db_path=self.db)
        canonical = anchor_facts.SELF_ENTITY_ID
        self.assertEqual(first, canonical)
        self.assertEqual(second, canonical)
        with _connect(self.db) as connection:
            rows = connection.execute(
                "SELECT entity_id, name, type FROM entities WHERE entity_id=?",
                (canonical,),
            ).fetchall()
            anchor = connection.execute(
                "SELECT implicit, role FROM anchors WHERE entity_id=?", (canonical,)
            ).fetchone()
            alias_rows = connection.execute(
                "SELECT alias_key, entity_id, role FROM entity_aliases WHERE owner_user_id='u1'"
            ).fetchall()
        self.assertEqual(rows, [(canonical, "self", "person")])
        self.assertEqual(tuple(anchor), (1, anchor_facts.SELF_ROLE))
        self.assertEqual(
            [(row[0], row[1], row[2]) for row in alias_rows],
            [("self", canonical, anchors.ALIAS_ROLE_SELF_LABEL)],
        )

    def test_self_alias_resolves_by_extracted_role(self) -> None:
        canonical = anchors.ensure_default_anchors("u1", db_path=self.db)
        parsed = {
            "m1": {
                "entities": [
                    {
                        "name": "self",
                        "type": "person",
                        "role": "self",
                        "aliases": ["我", "yo"],
                    }
                ],
                "facts": [],
            }
        }
        entities.store_batch(parsed, db_path=self.db)
        one = anchors.resolve_anchors(
            "我准备去云岭", user_id="u1", fuzzy=False, recall=True, db_path=self.db
        )
        two = anchors.resolve_anchors(
            "yo voy a casa", user_id="u1", fuzzy=False, recall=True, db_path=self.db
        )
        self.assertEqual(one[0]["entity_id"], canonical)
        self.assertEqual(two[0]["entity_id"], canonical)
        self.assertEqual(one[0]["matched_alias"], "我")
        self.assertEqual(two[0]["matched_alias"], "yo")

    def test_facts_written_as_self_role_share_entity(self) -> None:
        canonical = anchors.ensure_default_anchors("u1", db_path=self.db)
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
                    }
                ],
            }
        }
        entities.store_batch(parsed, db_path=self.db)
        entities.store_facts(parsed, db_path=self.db)
        with _connect(self.db) as connection:
            subject = connection.execute(
                "SELECT from_id FROM memory_edges WHERE type='fact' AND predicate='lives_in'"
            ).fetchone()[0]
        self.assertEqual(subject, canonical)
        with _connect(self.db) as connection:
            self.assertIsNone(
                connection.execute("SELECT 1 FROM entities WHERE name='我'").fetchone()
            )
            entities._ensure_entity(connection, "self", "2026-12-16T10:00:00")
        with _connect(self.db) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM entities WHERE name='self'"
            ).fetchone()[0]
        self.assertEqual(count, 1)


class PromotionAndMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_entity(
        self, name: str, mentions: int, facts: int, importance: int = 5
    ) -> str:
        entity_id = None
        with _connect(self.db) as connection:
            entity_id = _add_entity(connection, name, "place")
            for index in range(mentions):
                node_id = f"{name}-m{index}"
                _add_node(
                    connection, node_id, f"{name} fact {index}", importance=importance
                )
                connection.execute(
                    "INSERT OR IGNORE INTO entity_mentions "
                    "(entity_id, memory_id, role, confidence, created_at) "
                    "VALUES (?, ?, 'mention', 1.0, '2026-12-16T10:00:00')",
                    (entity_id, node_id),
                )
            for index in range(facts):
                obj = _add_entity(connection, f"{name}-obj{index}")
                _add_fact(connection, entity_id, obj, f"rel_{index}")
        assert entity_id is not None
        return entity_id

    def test_promotion_threshold_and_auto_max(self) -> None:
        promoted_id = self._seed_entity("青禾", 3, 2)
        below_id = self._seed_entity("小地方", 1, 0)
        self.assertFalse(anchors.promote_entity(below_id, db_path=self.db))
        result = anchors.auto_promote([promoted_id, below_id], db_path=self.db)
        self.assertEqual(result["promoted"], 1)
        self.assertEqual(result["active"], 1)
        with _connect(self.db) as connection:
            rows = {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT entity_id, status FROM anchors WHERE implicit=0"
                ).fetchall()
            }
        self.assertEqual(rows[promoted_id], "active")
        with _connect(self.db) as connection:
            connection.execute("DELETE FROM anchors WHERE implicit=0")

        with mock.patch.dict(os.environ, {"MEMORY_ANCHORS_AUTO_MAX": "1"}, clear=False):
            first = self._seed_entity("A地", 3, 2)
            second = self._seed_entity("B地", 4, 2)
            anchors.ensure_default_anchors("u1", db_path=self.db)
            result = anchors.auto_promote([first], db_path=self.db)
            self.assertEqual(result["promoted"], 1)
            self.assertEqual(result["active"], 1)
            result_two = anchors.auto_promote([second], db_path=self.db)
            self.assertEqual(result_two["promoted"], 1)
            self.assertEqual(result_two["demoted"], 1)
            with _connect(self.db) as connection:
                statuses = {
                    row[0]: row[1]
                    for row in connection.execute(
                        "SELECT entity_id, status FROM anchors WHERE implicit=0"
                    ).fetchall()
                }
                implicit = connection.execute(
                    "SELECT status, protected FROM anchors WHERE implicit=1"
                ).fetchone()
            self.assertEqual(statuses[first], "inactive")
            self.assertEqual(statuses[second], "active")
            self.assertEqual(tuple(implicit), ("active", 1))

    def test_merge_moves_mentions_aliases_and_merges_edges(self) -> None:
        with _connect(self.db) as connection:
            source = _add_entity(connection, "旧名", "place")
            target = _add_entity(connection, "新名", "place")
            obj = _add_entity(connection, "对象")
            connection.execute(
                "INSERT INTO entity_aliases (alias_key, owner_user_id, entity_id, alias, created_at) "
                "VALUES ('jiu', '', ?, '旧名', 't')",
                (source,),
            )
            connection.execute(
                "INSERT INTO entity_mentions VALUES (?, 'm1', 'mention', 1.0, 't')",
                (source,),
            )
            _add_node(connection, "m1", "f")
            _add_fact(connection, source, obj, "near", evidence=["m1"], supports=1)
            _add_fact(connection, target, obj, "near", evidence=["m2"], supports=2)
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, scope_id, priority, status, protected, "
                "implicit, use_count, created_at, updated_at, metadata) "
                "VALUES (?, '', '', 5, 'active', 0, 0, 0, 't', 't', '{}')",
                (source,),
            )
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, scope_id, priority, status, protected, "
                "implicit, use_count, created_at, updated_at, metadata) "
                "VALUES (?, '', '', 5, 'active', 0, 0, 0, 't', 't', '{}')",
                (target,),
            )
        moved = anchors.merge_anchors(source, target, db_path=self.db)
        self.assertEqual(moved["mentions"], 1)
        self.assertEqual(moved["edges"], 1)
        with _connect(self.db) as connection:
            edge = connection.execute(
                "SELECT supports, metadata FROM memory_edges "
                "WHERE from_id=? AND to_id=? AND type='fact' AND predicate='near'",
                (target, obj),
            ).fetchone()
            source_status = connection.execute(
                "SELECT status FROM anchors WHERE entity_id=?", (source,)
            ).fetchone()[0]
            target_mentions = connection.execute(
                "SELECT COUNT(*) FROM entity_mentions WHERE entity_id=?", (target,)
            ).fetchone()[0]
            alias = connection.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias_key='jiu'"
            ).fetchone()[0]
        self.assertEqual(edge[0], 2)
        self.assertEqual(sorted(json.loads(edge[1])["evidence"]), ["m1", "m2"])
        self.assertEqual(source_status, "merged")
        self.assertEqual(target_mentions, 1)
        self.assertEqual(alias, target)


class ProfileAndBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_profile(self) -> str:
        related_ids: list[str] = []
        with _connect(self.db) as connection:
            anchor_id = _add_entity(connection, "青禾", "place")
            for index in range(12):
                obj = _add_entity(connection, f"目标{index}")
                _add_fact(
                    connection,
                    anchor_id,
                    obj,
                    f"rel_{index:02d}",
                    evidence=[f"m{index % 9}", "archived"]
                    if index == 0
                    else [f"m{index % 9}"],
                    supports=12 - index,
                )
            _add_fact(
                connection,
                anchor_id,
                _add_entity(connection, "过期目标"),
                "old_rel",
                evidence=["m0"],
                valid_to="2026-12-16T11:00:00",
            )
            for index in range(9):
                _add_node(
                    connection,
                    f"m{index}",
                    f"证据 {index}",
                    created_at=f"2026-12-16T10:0{index}:00",
                )
            _add_node(connection, "archived", "旧证据", status="archived")
            for index in range(4):
                rel = _add_entity(connection, f"关联{index}", "place")
                related_ids.append(rel)
                _add_fact(connection, anchor_id, rel, f"related_{index}")
        anchors.promote_entity(anchor_id, explicit=True, kind="place", db_path=self.db)
        for rel in related_ids:
            anchors.promote_entity(rel, explicit=True, kind="place", db_path=self.db)
        return anchor_id

    def test_profile_returns_all_facts_and_memories_in_order(self) -> None:
        anchor_id = self._seed_profile()
        profile = anchors.anchor_profile(
            "青禾", user_id="u1", max_related=3, db_path=self.db
        )
        assert profile is not None
        self.assertEqual(profile["entity_id"], anchor_id)
        self.assertEqual(len(profile["facts"]), 16)
        self.assertEqual(profile["facts"][0]["predicate"], "rel_00")
        self.assertEqual(len(profile["memories"]), 9)
        self.assertEqual(profile["memories"][0]["id"], "m8")
        self.assertEqual(len(profile["related"]), 3)
        self.assertTrue(profile["truncated"])
        self.assertEqual(profile["related_remaining"], 1)
        by_id = anchors.anchor_profile(anchor_id, user_id="u1", db_path=self.db)
        assert by_id is not None
        self.assertEqual(len(by_id["facts"]), 16)
        before = anchors.list_anchors("青禾", db_path=self.db)[0]["use_count"]
        touched = anchors.anchor_profile(
            "青禾", user_id="u1", touch=True, db_path=self.db
        )
        assert touched is not None
        self.assertEqual(len(touched["facts"]), 16)
        after = anchors.list_anchors("青禾", db_path=self.db)[0]["use_count"]
        self.assertEqual(after, before + 1)

    def test_recall_trimming_uses_chars_not_counts(self) -> None:
        self._seed_profile()
        anchors.ensure_default_anchors("u1", db_path=self.db)
        profiles, used = anchor_recall.recall_anchors(
            "青禾",
            user_id="u1",
            limit=3,
            max_related=3,
            max_chars=400,
            fuzzy=False,
            db_path=self.db,
        )
        self.assertEqual(len(profiles), 1)
        self.assertTrue(profiles[0]["truncated"])
        self.assertLessEqual(len(json.dumps(profiles, ensure_ascii=False)), 400)
        self.assertEqual(used, len(json.dumps(profiles, ensure_ascii=False)))
        self.assertLess(len(profiles[0]["facts"]), 16)
        full, _ = anchor_recall.recall_anchors(
            "青禾",
            user_id="u1",
            max_chars=100000,
            fuzzy=False,
            touch=False,
            db_path=self.db,
        )
        self.assertEqual(len(full[0]["facts"]), 8)
        self.assertEqual(len(full[0]["memories"]), 9)
        self.assertTrue(full[0]["truncated"])
        self.assertTrue(full[0]["related_truncated"])

    def test_zero_max_related_returns_no_related(self) -> None:
        self._seed_profile()
        anchors.ensure_default_anchors("u1", db_path=self.db)
        profile = anchors.anchor_profile(
            "青禾", user_id="u1", max_related=0, db_path=self.db
        )
        assert profile is not None
        self.assertEqual(profile["related"], [])
        profiles, _ = anchor_recall.recall_anchors(
            "青禾",
            user_id="u1",
            max_related=0,
            max_chars=100000,
            fuzzy=False,
            db_path=self.db,
        )
        self.assertEqual(profiles[0]["related"], [])

    def test_list_anchors_hides_implicit_by_default(self) -> None:
        self._seed_profile()
        anchors.ensure_default_anchors("u1", db_path=self.db)
        default = anchors.list_anchors(db_path=self.db)
        self.assertEqual(
            {row["name"] for row in default},
            {"青禾", "关联0", "关联1", "关联2", "关联3"},
        )
        with_implicit = anchors.list_anchors(include_implicit=True, db_path=self.db)
        self.assertTrue(
            any(row["implicit"] and row["name"] == "self" for row in with_implicit)
        )
        queried = anchors.list_anchors("青", db_path=self.db)
        self.assertEqual([row["name"] for row in queried], ["青禾"])

    def test_recall_keeps_anchor_worthy_evidence_facts_including_negative(self) -> None:
        with _connect(self.db) as connection:
            anchor_id = _add_entity(connection, "青禾", "place")
            keep = _add_entity(connection, "保留事实")
            noisy = _add_entity(connection, "任务噪音")
            negated = _add_entity(connection, "否定事实")
            bare = _add_entity(connection, "无证据")
            unjudged = _add_entity(connection, "未判定事实")
            _add_fact(
                connection,
                anchor_id,
                keep,
                "keep",
                evidence=["m0"],
                category="profile",
                slot="residence",
                confidence=0.9,
            )
            _add_fact(
                connection,
                anchor_id,
                noisy,
                "noise",
                evidence=["m0"],
                category="task_meta",
                confidence=0.9,
                anchor_worthy=False,
            )
            _add_fact(
                connection,
                anchor_id,
                negated,
                "neg",
                evidence=["m0"],
                category="custom-preference",
                polarity="negative",
                confidence=0.9,
            )
            _add_fact(
                connection,
                anchor_id,
                bare,
                "bare",
                evidence=[],
                category="profile",
                confidence=0.9,
            )
            _add_fact(
                connection,
                anchor_id,
                unjudged,
                "unknown",
                evidence=["m0"],
                category="profile",
                confidence=0.9,
                anchor_worthy=None,
            )
            _add_node(connection, "m0", "证据", created_at="2026-12-16T10:00:00")
        anchors.promote_entity(anchor_id, explicit=True, kind="place", db_path=self.db)
        profile = anchors.anchor_profile("青禾", user_id="u1", db_path=self.db)
        assert profile is not None
        self.assertEqual(len(profile["facts"]), 3)
        self.assertEqual(profile["unjudged_count"], 1)
        self.assertTrue(profile["facts"][0]["anchor_worthy"])
        fields = set(profile["facts"][0])
        for name in (
            "edge_id",
            "category",
            "slot",
            "polarity",
            "anchor_worthy",
            "anchor_reason",
            "functional",
        ):
            self.assertIn(name, fields)
        profiles, _ = anchor_recall.recall_anchors(
            "青禾",
            user_id="u1",
            max_chars=100000,
            fuzzy=False,
            touch=False,
            db_path=self.db,
        )
        recalled = [fact["predicate"] for fact in profiles[0]["facts"]]
        self.assertEqual(recalled, ["keep", "neg"])
        self.assertFalse(profiles[0]["truncated"])

    def test_ascii_alias_uses_word_boundary_and_single_char_skipped(self) -> None:
        with _connect(self.db) as connection:
            anchor_id = _add_entity(connection, "Message Center")
            single = _add_entity(connection, "单字")
            connection.execute(
                "INSERT OR IGNORE INTO entity_aliases "
                "(alias_key, owner_user_id, entity_id, alias, created_at) "
                "VALUES ('message', '', ?, 'message', 't')",
                (anchor_id,),
            )
            connection.execute(
                "INSERT OR IGNORE INTO entity_aliases "
                "(alias_key, owner_user_id, entity_id, alias, created_at) "
                "VALUES ('龙', '', ?, '龙', 't')",
                (single,),
            )
        anchors.promote_entity(anchor_id, explicit=True, db_path=self.db)
        anchors.promote_entity(single, explicit=True, db_path=self.db)
        self.assertEqual(
            anchors.resolve_anchors(
                "open message center", fuzzy=False, db_path=self.db
            )[0]["name"],
            "Message Center",
        )
        self.assertEqual(
            anchors.resolve_anchors("message", fuzzy=False, db_path=self.db)[0]["name"],
            "Message Center",
        )
        self.assertEqual(
            anchors.resolve_anchors("messaging", fuzzy=False, db_path=self.db), []
        )
        self.assertEqual(
            anchors.resolve_anchors("青禾", fuzzy=False, db_path=self.db), []
        )

    def test_config_accessors_return_usable_values(self) -> None:
        self.assertIsInstance(config.memory_anchors_enabled(), bool)
        self.assertIsInstance(config.memory_anchors_auto_promote(), bool)
        self.assertGreaterEqual(config.memory_anchors_min_mentions(), 1)
        self.assertGreaterEqual(config.memory_anchors_min_fact_degree(), 0)
        self.assertGreaterEqual(config.memory_anchors_min_importance(), 0)
        self.assertGreater(config.memory_anchors_auto_max(), 0)
        self.assertGreaterEqual(config.memory_anchors_recall_max_anchors(), 1)
        self.assertGreaterEqual(config.memory_anchors_recall_max_related(), 0)
        self.assertGreater(config.memory_anchors_recall_max_chars(), 0)
        self.assertTrue(0.0 <= config.memory_anchors_fuzzy_floor() <= 1.0)
        self.assertGreaterEqual(config.memory_anchors_recall_max_facts(), 1)

    def test_recall_max_facts_tracks_config(self) -> None:
        with mock.patch.object(
            config,
            "get",
            side_effect=lambda key, default="", raw="12", **_kwargs: "12",
        ):
            self.assertEqual(config.memory_anchors_recall_max_facts(), 12)
        with mock.patch.object(
            config,
            "get",
            side_effect=lambda key, default="", raw="0", **_kwargs: "0",
        ):
            self.assertGreaterEqual(config.memory_anchors_recall_max_facts(), 1)
        with mock.patch.object(
            config,
            "get",
            side_effect=lambda key, default="", raw="50", **_kwargs: "50",
        ):
            self.assertGreaterEqual(config.memory_anchors_recall_max_facts(), 1)


if __name__ == "__main__":
    unittest.main()
