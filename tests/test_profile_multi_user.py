"""Stage 1 per-scope profile, entity and anchor summary isolation tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
from agent_gateway.core.scope import bind_identity
from agent_gateway.services.memory import (
    anchor_facts,
    anchor_rejudge,
    anchor_summary_store,
    anchors,
    entities,
    entity_merge,
    store,
)


def _scope(user: str) -> tuple[ScopeRef, ScopeFilter, Principal]:
    principal = Principal.local("acme", user)
    ref = ScopeRef.personal("acme", user)
    filt = ScopeFilter("acme", (ref.scope_id,), ref.scope_id)
    return ref, filt, principal


class ProfileMultiUserTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "graph.sqlite")
        self.alice, self.fa, self.pa = _scope("alice")
        self.bob, self.fb, self.pb = _scope("bob")
        with store.connect(self.db) as connection:
            self.self_a = anchors.ensure_default_anchors(connection, self.alice)
            self.self_b = anchors.ensure_default_anchors(connection, self.bob)

    def _fact(self, ref: ScopeRef, filt: ScopeFilter, value: str) -> None:
        with bind_identity(None, ref, filt), store.connect(self.db) as connection:
            entities.merge_fact(
                connection,
                {
                    "subject": "self",
                    "predicate": "likes",
                    "object": value,
                    "anchor_worthy": True,
                    "anchor_reason": "stable preference",
                },
                f"m-{value}",
            )

    def test_per_scope_self_and_profiles_isolated(self) -> None:
        self.assertNotEqual(self.self_a, self.self_b)
        self.assertEqual(self.self_a, anchor_facts.self_entity_id(self.alice.scope_id))
        self._fact(self.alice, self.fa, "tea")
        self._fact(self.bob, self.fb, "coffee")
        with store.connect(self.db) as connection:
            profile_a = anchors.anchor_profile(connection, "self", self.fa)
            profile_b = anchors.anchor_profile(connection, "self", self.fb)
            listed_a = anchors.list_anchors(connection, self.fa, include_implicit=True)
            listed_b = anchors.list_anchors(connection, self.fb, include_implicit=True)
        assert profile_a is not None and profile_b is not None
        self.assertEqual([f["object"] for f in profile_a["facts"]], ["tea"])
        self.assertEqual([f["object"] for f in profile_b["facts"]], ["coffee"])
        self.assertEqual({row["entity_id"] for row in listed_a}, {self.self_a})
        self.assertEqual({row["entity_id"] for row in listed_b}, {self.self_b})

    def test_aliases_resolve_within_scope(self) -> None:
        with bind_identity(None, self.alice, self.fa), store.connect(self.db) as conn:
            entities.upsert_entities(
                conn,
                "m1",
                {"entities": [{"name": "self", "role": "self", "aliases": ["我"]}]},
            )
        with bind_identity(None, self.bob, self.fb), store.connect(self.db) as conn:
            entities.upsert_entities(
                conn,
                "m2",
                {"entities": [{"name": "self", "role": "self", "aliases": ["俺"]}]},
            )
        got_a = anchors.resolve_anchors(
            "我", fuzzy=False, recall=True, db_path=self.db, scope_filter=self.fa
        )
        got_b = anchors.resolve_anchors(
            "我", fuzzy=False, recall=True, db_path=self.db, scope_filter=self.fb
        )
        self.assertEqual([i["entity_id"] for i in got_a], [self.self_a])
        self.assertEqual(got_b, [])

    def test_same_name_entity_not_merged_across_scopes(self) -> None:
        with bind_identity(None, self.alice, self.fa), store.connect(self.db) as conn:
            entities.upsert_entities(conn, "m1", {"entities": [{"name": "Acme"}]})
        with bind_identity(None, self.bob, self.fb), store.connect(self.db) as conn:
            entities.upsert_entities(conn, "m2", {"entities": [{"name": "Acme"}]})
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT entity_id, scope_id FROM entities WHERE name='Acme'"
            ).fetchall()
        self.assertEqual(len(rows), 2)
        ids = {str(row[1]): str(row[0]) for row in rows}
        self.assertEqual(set(ids), {self.alice.scope_id, self.bob.scope_id})
        result = entity_merge.merge_entities(
            ids[self.alice.scope_id], ids[self.bob.scope_id], db_path=self.db
        )
        with self.assertLogs("server", level="WARNING") as logs:
            second = entity_merge.merge_entities(
                ids[self.alice.scope_id], ids[self.bob.scope_id], db_path=self.db
            )
        self.assertNotIn("merged_into", result)
        self.assertNotIn("merged_into", second)
        self.assertTrue(
            any("entity_merge_blocked_cross_scope" in line for line in logs.output)
        )
        with store.connect(self.db) as connection:
            proposals = connection.execute(
                "SELECT source_scope_id, target_scope_id FROM entity_merge_proposals"
            ).fetchall()
            merged = connection.execute(
                "SELECT COUNT(*) FROM entities WHERE metadata LIKE '%merged_into%'"
            ).fetchone()[0]
        self.assertEqual(set(proposals), {(self.alice.scope_id, self.bob.scope_id)})
        self.assertEqual(merged, 0)

    def test_legacy_unscoped_rows_hidden_in_jwt_mode(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, scope_id, created_at, "
                "updated_at) VALUES ('legacy-e', 'Legacy', 'person', '', '', '')"
            )
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, owner_user_id, priority, status, "
                "protected, implicit, role, use_count, created_at, updated_at, "
                "metadata, scope_id) VALUES ('legacy-e', 'person', '', 5, 'active', "
                "0, 0, '', 0, '2026-01-01', '2026-01-01', '{}', '')"
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
                "created_at, metadata, scope_id) VALUES ('legacy-e', 'obj', 'fact', "
                "'likes', 1.0, '2026-01-01', '{}', '')"
            )
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        with bind_identity(jwt, self.alice, self.fa), store.connect(self.db) as conn:
            listed = anchors.list_anchors(conn, self.fa, include_implicit=True)
            resolved = anchor_facts.resolve_anchor_row(
                conn, "Legacy", "", scope_filter=self.fa
            )
            pending = anchor_rejudge.pending_fact_rows(
                conn, now=2_000_000_000.0, limit=10, scope_filter=self.fa
            )
        self.assertEqual({row["entity_id"] for row in listed}, {self.self_a})
        self.assertIsNone(resolved)
        self.assertEqual(pending, [])

    def test_anchor_summaries_do_not_overwrite_across_scopes(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, owner_user_id, priority, status, "
                "protected, implicit, role, use_count, created_at, updated_at, "
                "metadata, scope_id) VALUES ('same', 'person', '', 5, 'active', 0, 0,"
                "'', 0, '2026-01-01', '2026-01-01', '{}', ?)",
                (self.alice.scope_id,),
            )
            connection.execute(
                "INSERT INTO anchors (entity_id, kind, owner_user_id, priority, status, "
                "protected, implicit, role, use_count, created_at, updated_at, "
                "metadata, scope_id) VALUES ('same', 'person', '', 5, 'active', 0, 0,"
                "'', 0, '2026-01-01', '2026-01-01', '{}', ?)",
                (self.bob.scope_id,),
            )
        anchor_summary_store._write_success(
            "same",
            "zh-Hans",
            [],
            [],
            "h-a",
            "m",
            "p",
            0,
            self.db,
            scope_id=self.alice.scope_id,
        )
        anchor_summary_store._write_success(
            "same",
            "zh-Hans",
            [],
            [],
            "h-b",
            "m",
            "p",
            0,
            self.db,
            scope_id=self.bob.scope_id,
        )
        view_a = anchor_summary_store.summary_view(
            "same", lang="zh-Hans", db_path=self.db, scope_id=self.alice.scope_id
        )
        view_b = anchor_summary_store.summary_view(
            "same", lang="zh-Hans", db_path=self.db, scope_id=self.bob.scope_id
        )
        assert view_a is not None and view_b is not None
        self.assertEqual(view_a["updated_at"] and True, True)
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT scope_id, facts_hash FROM anchor_summaries WHERE anchor_id='same'"
            ).fetchall()
        self.assertEqual(
            dict(rows),
            {self.alice.scope_id: "h-a", self.bob.scope_id: "h-b"},
        )

    def test_anchor_rejudge_pending_rows_filtered_by_scope(self) -> None:
        with store.connect(self.db) as connection:
            for edge_from, scope in (
                ("fact-a", self.alice),
                ("fact-b", self.bob),
            ):
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "weight, created_at, metadata, scope_id) "
                    "VALUES (?, 'obj', 'fact', 'likes', 1.0, '2026-01-01', '{}', ?)",
                    (edge_from, scope.scope_id),
                )
            rows_a = anchor_rejudge.pending_fact_rows(
                connection, now=2_000_000_000.0, limit=10, scope_filter=self.fa
            )
            rows_b = anchor_rejudge.pending_fact_rows(
                connection, now=2_000_000_000.0, limit=10, scope_filter=self.fb
            )
        self.assertEqual([row["subject"] for row in rows_a], ["fact-a"])
        self.assertEqual([row["subject"] for row in rows_b], ["fact-b"])


if __name__ == "__main__":
    unittest.main()
