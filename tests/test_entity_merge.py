"""Entity alias resolution and same-entity merge behavior."""

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from agent_gateway.core import embedder as server_embed
from agent_gateway.services.memory import entities, entity_merge, store


def _add_entity(connection, name: str, kind: str = "") -> str:
    eid = entities.entity_id(name)
    now = "2026-12-17T10:00:00"
    connection.execute(
        "INSERT OR IGNORE INTO entities "
        "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
        "VALUES (?, ?, ?, '[]', '{}', ?, ?)",
        (eid, name, kind, now, now),
    )
    return eid


def _add_alias(connection, entity_id: str, alias: str) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO entity_aliases "
        "(alias_key, scope, entity_id, alias, created_at) "
        "VALUES (?, '', ?, ?, 't')",
        (entity_merge.normalize_entity_name(alias), entity_id, alias),
    )


def _add_fact(
    connection,
    source: str,
    target: str,
    predicate: str,
    *,
    category: str = "other",
    slot: str = "",
    evidence: tuple[str, ...] = (),
) -> None:
    connection.execute(
        "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
        "created_at, metadata, valid_from, supports, contradicts, category, "
        "slot, polarity, confidence) "
        "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, 't', 1, 0, ?, ?, '', 0.9)",
        (
            source,
            target,
            predicate,
            json.dumps({"evidence": list(evidence)}),
            category,
            slot,
        ),
    )


class EntityMergeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def test_exact_alias_resolves_on_entity_write(self):
        parsed = {
            "m1": {
                "entities": [
                    {"name": "DemoCameraCo DemoModelA", "type": "device", "aliases": ["DemoModelA2"]}
                ],
                "facts": [],
            },
            "m2": {
                "entities": [{"name": "DemoModelA2", "type": "device"}],
                "facts": [
                    {
                        "subject": "DemoModelA2",
                        "predicate": "使用的相机",
                        "object": "机身",
                    }
                ],
            },
        }
        entities.store_batch(parsed, db_path=self.db)
        entities.store_facts(
            {"m2": {"entities": [], "facts": parsed["m2"]["facts"]}},
            db_path=self.db,
        )
        with store.connect(self.db) as connection:
            names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM entities WHERE name IN ('DemoCameraCo DemoModelA', 'DemoModelA2')"
                ).fetchall()
            ]
            from_id = connection.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='使用的相机'"
            ).fetchone()[0]
        self.assertEqual(names, ["DemoCameraCo DemoModelA"])
        self.assertEqual(from_id, entities.entity_id("DemoCameraCo DemoModelA"))

    def test_case_insensitive_name_resolves(self):
        entities.store_batch(
            {"m1": {"entities": [{"name": "Longhua"}], "facts": []}},
            db_path=self.db,
        )
        with store.connect(self.db) as connection:
            resolved = entity_merge.find_exact_entity(connection, "longhua")
        self.assertEqual(resolved, entities.entity_id("Longhua"))

    def test_high_confidence_auto_merges(self):
        with store.connect(self.db) as connection:
            target = _add_entity(connection, "DemoCameraCo DemoModelA", "device")
            source = _add_entity(connection, "DemoCameraCo DemoModelA2", "device")
            _add_alias(connection, target, "DemoCameraCo DemoModelA")
            _add_alias(connection, source, "DemoCameraCo DemoModelA2")
            connection.execute(
                "INSERT INTO entity_mentions VALUES (?, 'm1', 'mention', 1.0, 't')",
                (source,),
            )
            _add_fact(connection, source, _add_entity(connection, "对象"), "near")
            connection.commit()
        raw = json.dumps(
            {"same_entity": True, "confidence": 0.9, "reason": "same model"}
        )
        with (
            mock.patch.object(
                entity_merge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                entity_merge.llm_client, "achat", new=mock.AsyncMock(return_value=raw)
            ),
        ):
            asyncio.run(
                entity_merge.resolve_entity_async(
                    [source],
                    {source: "DemoCameraCo DemoModelA2"},
                    {source: "device"},
                    db_path=self.db,
                )
            )
        with store.connect(self.db) as connection:
            meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
            audit = connection.execute(
                "SELECT source_id, target_id, decision, score FROM entity_merges"
            ).fetchall()
            moved = connection.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='near'"
            ).fetchone()[0]
        self.assertEqual(meta["merged_into"], target)
        self.assertEqual(audit, [(source, target, "auto", 0.9)])
        self.assertEqual(moved, target)

    def test_low_confidence_records_candidate_only(self):
        with store.connect(self.db) as connection:
            target = _add_entity(connection, "DemoCameraCo DemoModelA", "device")
            source = _add_entity(connection, "DemoCameraCo DemoModelA2", "device")
            _add_alias(connection, target, "DemoCameraCo DemoModelA")
            _add_alias(connection, source, "DemoCameraCo DemoModelA2")
            connection.commit()
        raw = json.dumps({"same_entity": True, "confidence": 0.4, "reason": "unsure"})
        with (
            mock.patch.object(
                entity_merge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                entity_merge.llm_client, "achat", new=mock.AsyncMock(return_value=raw)
            ),
        ):
            asyncio.run(
                entity_merge.resolve_entity_async(
                    [source],
                    {source: "DemoCameraCo DemoModelA2"},
                    {source: "device"},
                    db_path=self.db,
                )
            )
        with store.connect(self.db) as connection:
            meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
            audit = connection.execute(
                "SELECT decision, score FROM entity_merges"
            ).fetchall()
        self.assertNotIn("merged_into", meta)
        self.assertEqual(audit, [("candidate", 0.4)])

    def test_unavailable_judge_records_candidate(self):
        with store.connect(self.db) as connection:
            _add_entity(connection, "DemoCameraCo DemoModelA", "device")
            source = _add_entity(connection, "DemoCameraCo DemoModelA2", "device")
            _add_alias(connection, source, "DemoCameraCo DemoModelA2")
            connection.commit()
        with mock.patch.object(
            entity_merge.llm_client, "is_configured", return_value=False
        ):
            asyncio.run(
                entity_merge.resolve_entity_async(
                    [source],
                    {source: "DemoCameraCo DemoModelA2"},
                    {source: "device"},
                    db_path=self.db,
                )
            )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT decision, reason FROM entity_merges"
            ).fetchall()
        self.assertTrue(any(row[0] == "candidate" for row in rows))
        self.assertTrue(all(row[1] == "judge_unavailable" for row in rows))

    def test_merge_moves_columns_and_keeps_source_row(self):
        with store.connect(self.db) as connection:
            source = _add_entity(connection, "旧名", "place")
            target = _add_entity(connection, "新名", "place")
            obj = _add_entity(connection, "对象")
            _add_alias(connection, source, "jiu")
            connection.execute(
                "INSERT INTO entity_mentions VALUES (?, 'm1', 'mention', 1.0, 't')",
                (source,),
            )
            _add_fact(
                connection, source, obj, "near", category="profile", slot="residence"
            )
            _add_fact(connection, target, obj, "near", category="other", slot="")
            connection.commit()
        moved = entity_merge.merge_entities(source, target, db_path=self.db)
        self.assertEqual(moved["mentions"], 1)
        self.assertEqual(moved["edges"], 1)
        with store.connect(self.db) as connection:
            edge = connection.execute(
                "SELECT supports, category, slot FROM memory_edges "
                "WHERE from_id=? AND to_id=? AND predicate='near'",
                (target, obj),
            ).fetchone()
            source_row = connection.execute(
                "SELECT metadata FROM entities WHERE entity_id=?", (source,)
            ).fetchone()
            audit = connection.execute(
                "SELECT decision FROM entity_merges WHERE source_id=?", (source,)
            ).fetchall()
        self.assertEqual(edge, (2, "profile", "residence"))
        self.assertIsNotNone(source_row)
        self.assertEqual(json.loads(source_row[0])["merged_into"], target)
        self.assertEqual(audit, [("auto",)])

    def test_reverse_merge_is_rejected(self):
        with store.connect(self.db) as connection:
            a = _add_entity(connection, "甲地")
            b = _add_entity(connection, "乙地")
            connection.commit()
        entity_merge.merge_entities(a, b, db_path=self.db)
        reverse = entity_merge.merge_entities(b, a, db_path=self.db)
        self.assertEqual(reverse, {"mentions": 0, "edges": 0, "aliases": 0})
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT entity_id, metadata FROM entities WHERE entity_id IN (?, ?)",
                (a, b),
            ).fetchall()
            audit = connection.execute("SELECT COUNT(*) FROM entity_merges").fetchone()[
                0
            ]
        meta = {row[0]: json.loads(row[1]) for row in rows}
        self.assertEqual(meta[a]["merged_into"], b)
        self.assertNotIn("merged_into", meta[b])
        self.assertEqual(audit, 1)

    def test_protected_target_requires_explicit_flag(self):
        with store.connect(self.db) as connection:
            source = _add_entity(connection, "用户配置")
            target = _add_entity(connection, "用户")
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, scope, priority, status, "
                "protected, implicit, use_count, created_at, updated_at, metadata) "
                "VALUES (?, '', '', 10, 'active', 1, 1, 0, 't', 't', '{}')",
                (target,),
            )
            connection.commit()
        blocked = entity_merge.merge_entities(source, target, db_path=self.db)
        self.assertEqual(blocked, {"mentions": 0, "edges": 0, "aliases": 0})
        allowed = entity_merge.merge_entities(
            source, target, db_path=self.db, allow_blocked_target=True
        )
        self.assertEqual(allowed["edges"], 0)
        with store.connect(self.db) as connection:
            meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
        self.assertEqual(meta["merged_into"], target)

    def test_merge_closes_duplicate_single_value_slot(self):
        with store.connect(self.db) as connection:
            source = _add_entity(connection, "住址甲")
            target = _add_entity(connection, "住址乙")
            home = _add_entity(connection, "家")
            old = _add_entity(connection, "旧家")
            _add_fact(
                connection,
                source,
                home,
                "lives_in",
                category="profile",
                slot="residence",
            )
            _add_fact(
                connection,
                target,
                old,
                "lives_in",
                category="profile",
                slot="residence",
            )
            connection.commit()
        entity_merge.merge_entities(source, target, db_path=self.db)
        with store.connect(self.db) as connection:
            active = connection.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id=? AND slot='residence' "
                "AND valid_to IS NULL",
                (target,),
            ).fetchone()[0]
        self.assertEqual(active, 1)

    def test_candidate_overwrite_updates_reason_and_score(self):
        with store.connect(self.db) as connection:
            a = _add_entity(connection, "甲")
            b = _add_entity(connection, "乙")
            connection.commit()
        self.assertTrue(
            entity_merge.record_merge_candidate(
                a, b, reason="judge_unavailable", score=None, db_path=self.db
            )
        )
        self.assertFalse(
            entity_merge.record_merge_candidate(
                a, b, reason="low", score=0.2, db_path=self.db
            )
        )
        self.assertTrue(
            entity_merge.record_merge_candidate(
                a, b, reason="retry", score=0.7, db_path=self.db, overwrite=True
            )
        )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT reason, score FROM entity_merges WHERE decision='candidate'"
            ).fetchall()
        self.assertEqual(rows, [("retry", 0.7)])

    def test_auto_merge_target_quality_rules(self):
        allowed_cases = [
            ("TCP/IP 协议栈", "concept", "TCP/IP", "other"),
            ("MinoBraiN", "other", "Mino Brain", "organization"),
            ("appDesc", "concept", "App Store description", "concept"),
            ("literal_coverage", "concept", "literal_coverage/词面匹配", ""),
        ]
        for source, skind, target, tkind in allowed_cases:
            with self.subTest(target=target):
                allowed, reason = entity_merge.auto_merge_allowed(
                    source, skind, target, tkind
                )
                self.assertTrue(allowed, reason)
        blocked_cases = [
            ("LangChain", "organization", "https://blog.langchain.com/rss/", "other"),
            ("Utility.app", "other", "/Applications/Utility.app/utility", "other"),
            ("prepare.py", "file", "Sources/pkg/prepare.py", "other"),
            ("article_pipeline.py", "file", "article_pipeline", "system"),
            ("Claude Code", "other", "Claude Code 2.1.236", "other"),
            ("labelColor", "concept", ".labelColor", "other"),
            ("prettier", "other", "npx prettier", "other"),
            ("Scanner", "other", "Sources/Scanner", "other"),
            ("server.py", "file", "`server.py`", "file"),
            ("npmjs", "other", "registry.npmjs.org", "other"),
            (
                "PythonScriptRunner.swift",
                "file",
                "PythonScriptRunner.swift:137",
                "file",
            ),
            ("swiftformat", "other", "swiftformat --swift-version 6.3", "other"),
        ]
        for source, skind, target, tkind in blocked_cases:
            with self.subTest(target=target):
                allowed, reason = entity_merge.auto_merge_allowed(
                    source, skind, target, tkind
                )
                self.assertFalse(allowed)
                self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
