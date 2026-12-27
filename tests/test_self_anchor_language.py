"""Language-independent self-anchor extraction, recall and migration tests."""

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import embedder as server_embed
from agent_gateway.services.memory import anchors, entities, self_migration, store
from agent_gateway.services.memory import anchor_facts  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "migrate_memory_self", ROOT / "scripts" / "migrate_memory_self.py"
)
assert _SPEC is not None
assert _SPEC.loader is not None
migrate_script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migrate_script)

MULTILINGUAL_SELF = [
    "yo",
    "je",
    "moi",
    "ich",
    "я",
    "私",
    "僕",
    "わたし",
    "나",
    "저",
]


class MultilingualSelfTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_self_entity_id_matches_legacy_name_uuid5(self) -> None:
        self.assertEqual(
            anchor_facts.SELF_ENTITY_ID,
            entities.entity_id(anchor_facts.LEGACY_SELF_ENTITY_NAME),
        )
        self.assertEqual(anchor_facts.SELF_ENTITY_ID, entities.entity_id("用户"))

    def test_self_role_preserves_surface_aliases_and_recall(self) -> None:
        canonical = anchors.ensure_default_anchors("u1", db_path=self.db)
        parsed = {
            "m1": {
                "entities": [
                    {
                        "name": "self",
                        "type": "person",
                        "role": "self",
                        "aliases": MULTILINGUAL_SELF,
                    },
                    {"name": "青禾", "type": "place"},
                ],
                "facts": [
                    {
                        "subject": "self",
                        "predicate": "lives_in",
                        "object": "青禾",
                        "category": "profile",
                        "slot": "residence",
                        "confidence": 0.9,
                        "anchor_worthy": True,
                    }
                ],
            }
        }
        entities.store_batch(parsed, db_path=self.db)
        entities.store_facts(parsed, db_path=self.db)
        with store.connect(self.db) as connection:
            aliases = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    "SELECT alias_key, role, source FROM entity_aliases "
                    "WHERE entity_id=?",
                    (canonical,),
                ).fetchall()
            }
            edge = connection.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='lives_in'"
            ).fetchone()
        for surface in MULTILINGUAL_SELF:
            key = anchor_facts.normalize_alias(surface)
            self.assertEqual(
                aliases[key],
                (anchors.ALIAS_ROLE_SELF_REF, anchors.ALIAS_SOURCE_EXTRACT),
            )
        self.assertEqual(edge[0], canonical)
        texts = [
            ("yo vivo aquí", "yo"),
            ("je suis ici", "je"),
            ("ich bin hier", "ich"),
            ("я здесь", "я"),
            ("私は学生です", "私"),
            ("僕は学生です", "僕"),
            ("わたしは学生です", "わたし"),
            ("나는 학생입니다", "나"),
            ("저는 학생입니다", "저"),
        ]
        for text, expected in texts:
            matched = anchors.resolve_anchors(
                text, user_id="u1", fuzzy=False, recall=True, db_path=self.db
            )
            self.assertEqual(
                [(item["name"], item["matched_alias"]) for item in matched],
                [("self", expected)],
                text,
            )
        self.assertEqual(
            anchors.resolve_anchors(
                "меня зовут", user_id="u1", fuzzy=False, recall=True, db_path=self.db
            ),
            [],
        )
        self.assertEqual(
            anchors.resolve_anchors(
                "하나 둘", user_id="u1", fuzzy=False, recall=True, db_path=self.db
            ),
            [],
        )
        for text in ("私立学校", "私立学校の学生です"):
            self.assertEqual(
                anchors.resolve_anchors(
                    text, user_id="u1", fuzzy=False, recall=True, db_path=self.db
                ),
                [],
                text,
            )

    def test_legacy_aliases_roles_and_generic_words_not_recalled(self) -> None:
        now = "2026-12-01T00:00:00"
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at) VALUES (?, '用户', 'person', '[]', '{}', ?, ?)",
                (anchor_facts.SELF_ENTITY_ID, now, now),
            )
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, owner_user_id, priority, status, "
                "protected, implicit, use_count, created_at, updated_at, metadata) "
                "VALUES (?, 'person', 'u1', 10, 'active', 1, 1, 0, ?, ?, '{}')",
                (anchor_facts.SELF_ENTITY_ID, now, now),
            )
            for alias in ("我", "用户", "自己", "me", "i", "user"):
                connection.execute(
                    "INSERT INTO entity_aliases "
                    "(alias_key, owner_user_id, entity_id, alias, created_at) "
                    "VALUES (?, 'u1', ?, ?, ?)",
                    (
                        anchor_facts.normalize_alias(alias),
                        anchor_facts.SELF_ENTITY_ID,
                        alias,
                        now,
                    ),
                )
        anchors.ensure_default_anchors("u1", db_path=self.db)
        with store.connect(self.db) as connection:
            roles = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    "SELECT alias_key, role, source FROM entity_aliases "
                    "WHERE entity_id=? AND owner_user_id='u1'",
                    (anchor_facts.SELF_ENTITY_ID,),
                ).fetchall()
            }
            canonical_name = connection.execute(
                "SELECT name FROM entities WHERE entity_id=?",
                (anchor_facts.SELF_ENTITY_ID,),
            ).fetchone()[0]
        self.assertEqual(canonical_name, "用户")
        for alias in ("我", "用户", "user"):
            self.assertEqual(roles[alias], ("", ""), alias)
        self.assertEqual(
            anchors.resolve_anchors(
                "我准备出发", user_id="u1", fuzzy=False, recall=True, db_path=self.db
            ),
            [],
        )
        relaxed = anchors.resolve_anchors(
            "用户配置校验", user_id="u1", fuzzy=False, db_path=self.db
        )
        self.assertEqual(relaxed[0]["name"], "self")
        self_migration.migrate_self_identity(self.db, user_id="u1")
        with store.connect(self.db) as connection:
            roles = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    "SELECT alias_key, role, source FROM entity_aliases "
                    "WHERE entity_id=? AND owner_user_id='u1'",
                    (anchor_facts.SELF_ENTITY_ID,),
                ).fetchall()
            }
            canonical_name = connection.execute(
                "SELECT name FROM entities WHERE entity_id=?",
                (anchor_facts.SELF_ENTITY_ID,),
            ).fetchone()[0]
        self.assertEqual(canonical_name, "self")
        self.assertEqual(
            roles["我"], (anchors.ALIAS_ROLE_SELF_REF, anchors.ALIAS_SOURCE_LEGACY)
        )
        self.assertEqual(
            roles["用户"],
            (anchors.ALIAS_ROLE_SELF_LABEL, anchors.ALIAS_SOURCE_LEGACY),
        )
        self.assertEqual(
            roles["user"],
            (anchors.ALIAS_ROLE_SELF_LABEL, anchors.ALIAS_SOURCE_LEGACY),
        )
        strict = anchors.resolve_anchors(
            "用户配置校验", user_id="u1", fuzzy=False, recall=True, db_path=self.db
        )
        self.assertEqual(strict, [])
        generic = anchors.resolve_anchors(
            "user config check", user_id="u1", fuzzy=False, recall=True, db_path=self.db
        )
        self.assertEqual(generic, [])
        matched = anchors.resolve_anchors(
            "我准备出发", user_id="u1", fuzzy=False, recall=True, db_path=self.db
        )
        self.assertEqual(
            [(item["name"], item["matched_alias"]) for item in matched],
            [("self", "我")],
        )


class SelfMigrationScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "memory_graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        self._seed()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        now = "2026-12-01T00:00:00"
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at) VALUES (?, '用户', 'person', '[]', '{}', ?, ?)",
                (anchor_facts.SELF_ENTITY_ID, now, now),
            )
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, owner_user_id, priority, status, "
                "protected, implicit, use_count, created_at, updated_at, metadata) "
                "VALUES (?, 'person', 'alice', 10, 'active', 1, 1, 0, ?, ?, '{}')",
                (anchor_facts.SELF_ENTITY_ID, now, now),
            )
            for alias in ("我", "用户", "自己", "me", "i", "user"):
                connection.execute(
                    "INSERT INTO entity_aliases "
                    "(alias_key, owner_user_id, entity_id, alias, created_at) "
                    "VALUES (?, 'alice', ?, ?, ?)",
                    (
                        anchor_facts.normalize_alias(alias),
                        anchor_facts.SELF_ENTITY_ID,
                        alias,
                        now,
                    ),
                )
            for name in ("User", "alice"):
                eid = entities.entity_id(name)
                connection.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at) VALUES (?, ?, 'person', '[]', '{}', ?, ?)",
                    (eid, name, now, now),
                )
                connection.execute(
                    "INSERT INTO anchors (entity_id, kind, owner_user_id, priority, status, "
                    "protected, implicit, use_count, created_at, updated_at, metadata) "
                    "VALUES (?, 'person', '', 5, 'active', 0, 0, 0, ?, ?, '{}')",
                    (eid, now, now),
                )
            obj = entities.entity_id("青禾")
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at) VALUES (?, '青禾', 'place', '[]', '{}', ?, ?)",
                (obj, now, now),
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
                "created_at, metadata, valid_from, supports, contradicts) "
                "VALUES (?, ?, 'fact', 'likes', 1, ?, '{}', ?, 1, 0)",
                (entities.entity_id("User"), obj, now, now),
            )
            connection.execute(
                "INSERT INTO entity_mentions VALUES (?, 'm1', 'mention', 1, 't')",
                (entities.entity_id("alice"),),
            )

    def test_candidates_require_self_names_not_arbitrary_aliases(self) -> None:
        now = "2026-12-01T00:00:00"
        false_id = entities.entity_id("item_jianhuo_me.xml")
        unrelated_id = entities.entity_id("other.xml")
        extra = [
            (false_id, "item_jianhuo_me.xml", "other", "my"),
            (unrelated_id, "other.xml", "other", "自定义身份"),
            (entities.entity_id("我"), "我", "person", ""),
            (entities.entity_id("self"), "self", "person", ""),
            (entities.entity_id("自定义身份"), "自定义身份", "person", ""),
        ]
        with store.connect(self.db) as connection:
            for eid, name, entity_type, alias in extra:
                connection.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at) VALUES (?, ?, ?, '[]', '{}', ?, ?)",
                    (eid, name, entity_type, now, now),
                )
                if alias:
                    connection.execute(
                        "INSERT INTO entity_aliases "
                        "(alias_key, owner_user_id, entity_id, alias, created_at) "
                        "VALUES (?, '', ?, ?, ?)",
                        (anchor_facts.normalize_alias(alias), eid, alias, now),
                    )
        _, identity_keys = self_migration.normalize_identity_values(
            "alice", ["自定义身份"]
        )
        with store.connect(self.db) as connection:
            candidates = set(self_migration.candidate_ids(connection, identity_keys))
        expected = {
            entities.entity_id("User"),
            entities.entity_id("alice"),
            entities.entity_id("我"),
            entities.entity_id("self"),
            entities.entity_id("自定义身份"),
        }
        self.assertEqual(candidates, expected)
        self.assertNotIn(false_id, candidates)
        self.assertNotIn(unrelated_id, candidates)

        result = self_migration.migrate_self_identity(
            self.db, user_id="alice", aliases=["自定义身份"]
        )
        self.assertEqual(result["merged"], len(expected))
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT entity_id, metadata FROM entities "
                "WHERE entity_id IN (?, ?, ?, ?, ?, ?, ?)",
                (*sorted(expected), false_id, unrelated_id),
            ).fetchall()
            false_alias = connection.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias_key='my' AND owner_user_id=''"
            ).fetchone()
        merged = {
            str(row[0])
            for row in rows
            if json.loads(row[1]).get("merged_into") == anchor_facts.SELF_ENTITY_ID
        }
        self.assertEqual(merged, expected)
        self.assertEqual(str(false_alias[0]), false_id)

    def test_dry_run_write_cursor_and_idempotent(self) -> None:
        dry = migrate_script.run(self.db, dry_run=True, user_id="alice", limit=1)
        self.assertTrue(dry["dry_run"])
        self.assertIsNone(dry["backup"])
        self.assertEqual(dry["candidates"], 2)
        self.assertEqual(dry["selected"], 1)
        self.assertTrue(dry["truncated"])
        self.assertEqual(dry["remaining"], 1)
        self.assertTrue(dry["next_cursor"])
        self.assertEqual(list(Path(self._tmp.name).glob("*.pre-self-migration-*")), [])
        with store.connect(self.db) as connection:
            name = connection.execute(
                "SELECT name FROM entities WHERE entity_id=?",
                (anchor_facts.SELF_ENTITY_ID,),
            ).fetchone()[0]
        self.assertEqual(name, "用户")

        first = migrate_script.run(self.db, user_id="alice", limit=1, cursor="")
        self.assertTrue(Path(first["backup"]).exists())
        backup = sqlite3.connect(first["backup"])
        try:
            self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            backup.close()
        self.assertEqual(first["merged"], 1)
        self.assertTrue(first["truncated"])
        self.assertTrue(first["next_cursor"])
        second = migrate_script.run(
            self.db, user_id="alice", limit=1, cursor=first["next_cursor"]
        )
        self.assertEqual(second["merged"], 1)
        self.assertFalse(second["truncated"])
        third = migrate_script.run(self.db, user_id="alice", limit=10)
        self.assertEqual(third["merged"], 0)
        self.assertEqual(third["candidates"], 0)
        self.assertEqual(third["aliases_added"], 0)
        with store.connect(self.db) as connection:
            canonical = connection.execute(
                "SELECT name FROM entities WHERE entity_id=?",
                (anchor_facts.SELF_ENTITY_ID,),
            ).fetchone()[0]
            anchor = connection.execute(
                "SELECT role, implicit, protected, status FROM anchors "
                "WHERE entity_id=?",
                (anchor_facts.SELF_ENTITY_ID,),
            ).fetchone()
            edge = connection.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='likes'"
            ).fetchone()
            mention = connection.execute(
                "SELECT entity_id FROM entity_mentions WHERE memory_id='m1'"
            ).fetchone()
            aliases = {
                (row[0], row[1]): (row[2], row[3])
                for row in connection.execute(
                    "SELECT alias_key, owner_user_id, role, source FROM entity_aliases "
                    "WHERE entity_id=?",
                    (anchor_facts.SELF_ENTITY_ID,),
                ).fetchall()
            }
            sources = connection.execute(
                "SELECT entity_id, metadata FROM entities WHERE entity_id IN (?, ?)",
                (entities.entity_id("User"), entities.entity_id("alice")),
            ).fetchall()
        self.assertEqual(canonical, "self")
        self.assertEqual(tuple(anchor), ("self", 1, 1, "active"))
        self.assertEqual(edge[0], anchor_facts.SELF_ENTITY_ID)
        self.assertEqual(mention[0], anchor_facts.SELF_ENTITY_ID)
        self.assertEqual(
            aliases[("我", "alice")],
            (anchors.ALIAS_ROLE_SELF_REF, anchors.ALIAS_SOURCE_LEGACY),
        )
        self.assertEqual(
            aliases[("用户", "alice")],
            (anchors.ALIAS_ROLE_SELF_LABEL, anchors.ALIAS_SOURCE_LEGACY),
        )
        self.assertEqual(
            aliases[("user", "alice")],
            (anchors.ALIAS_ROLE_SELF_LABEL, anchors.ALIAS_SOURCE_LEGACY),
        )
        self.assertEqual(
            aliases[("user", "")],
            (anchors.ALIAS_ROLE_SELF_LABEL, anchors.ALIAS_SOURCE_LEGACY),
        )
        self.assertEqual(
            aliases[("alice", "")],
            (anchors.ALIAS_ROLE_SELF_NAME, anchors.ALIAS_SOURCE_IDENTITY),
        )
        self.assertEqual(
            aliases[("alice", "alice")],
            (anchors.ALIAS_ROLE_SELF_NAME, anchors.ALIAS_SOURCE_IDENTITY),
        )
        for entity_id, metadata in sources:
            self.assertEqual(
                json.loads(metadata)["merged_into"], anchor_facts.SELF_ENTITY_ID
            )
        self.assertEqual(
            anchors.resolve_anchors(
                "我准备出门", user_id="alice", fuzzy=False, recall=True, db_path=self.db
            )[0]["name"],
            "self",
        )
        self.assertEqual(
            anchors.resolve_anchors(
                "user configuration",
                user_id="alice",
                fuzzy=False,
                recall=True,
                db_path=self.db,
            ),
            [],
        )
        profile = anchors.anchor_profile("用户", user_id="alice", db_path=self.db)
        assert profile is not None
        self.assertEqual(profile["name"], "self")


if __name__ == "__main__":
    unittest.main()
