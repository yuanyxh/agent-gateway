"""Shared-scope self anchors are isolated per user."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    tenant_scope_id,
)
from agent_gateway.core.scope import bind_identity
from agent_gateway.services.memory import anchor_facts, anchors, entities, store


def _shared(user: str) -> tuple[Principal, ScopeRef, ScopeFilter]:
    tenant = tenant_scope_id("acme")
    principal = Principal(
        tenant_id="acme",
        user_id=user,
        readable_scope_ids=(tenant,),
        writable_scope_ids=(tenant,),
        active_scope_id=tenant,
        mode="jwt",
    )
    ref = ScopeRef("acme", tenant, user)
    filt = ScopeFilter(
        "acme", (tenant,), tenant, mode="global", writable_scope_ids=(tenant,)
    )
    return principal, ref, filt


class SharedSelfAnchorIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "graph.sqlite")
        self.pa, self.ra, self.fa = _shared("alice")
        self.pb, self.rb, self.fb = _shared("bob")
        with store.connect(self.db) as connection:
            self.self_a = anchors.ensure_default_anchors(connection, self.ra)
            self.self_b = anchors.ensure_default_anchors(connection, self.rb)

    def _fact(
        self,
        principal: Principal,
        ref: ScopeRef,
        filt: ScopeFilter,
        value: str,
        alias: str = "我",
    ) -> None:
        with bind_identity(principal, ref, filt), store.connect(self.db) as conn:
            entities.upsert_entities(
                conn,
                f"m-{value}",
                {"entities": [{"name": "self", "role": "self", "aliases": [alias]}]},
            )
            entities.merge_fact(
                conn,
                {
                    "subject": "self",
                    "predicate": "likes",
                    "object": value,
                    "anchor_worthy": True,
                    "anchor_reason": "stable preference",
                },
                f"m-{value}",
            )

    def test_shared_scope_self_ids_and_names_are_per_user(self) -> None:
        self.assertNotEqual(self.self_a, self.self_b)
        self.assertEqual(
            self.self_a, anchor_facts.self_entity_id(self.ra.scope_id, "alice")
        )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT entity_id, name, scope_id FROM entities WHERE scope_id=?",
                (self.ra.scope_id,),
            ).fetchall()
        self.assertEqual({str(r[0]) for r in rows}, {self.self_a, self.self_b})
        self.assertEqual(len({str(r[1]) for r in rows}), 2)

    def test_facts_and_aliases_isolated_per_user(self) -> None:
        self._fact(self.pa, self.ra, self.fa, "tea", "我")
        self._fact(self.pb, self.rb, self.fb, "coffee", "我")
        with bind_identity(self.pa, self.ra, self.fa), store.connect(self.db) as conn:
            profile_a = anchors.anchor_profile(conn, "self", self.fa, user_id="alice")
            listed_a = anchors.list_anchors(conn, self.fa, include_implicit=True)
        with bind_identity(self.pb, self.rb, self.fb), store.connect(self.db) as conn:
            profile_b = anchors.anchor_profile(conn, "self", self.fb, user_id="bob")
            listed_b = anchors.list_anchors(conn, self.fb, include_implicit=True)
        assert profile_a is not None and profile_b is not None
        self.assertEqual(profile_a["entity_id"], self.self_a)
        self.assertEqual(profile_b["entity_id"], self.self_b)
        self.assertEqual([f["object"] for f in profile_a["facts"]], ["tea"])
        self.assertEqual([f["object"] for f in profile_b["facts"]], ["coffee"])
        self.assertEqual({row["entity_id"] for row in listed_a}, {self.self_a})
        self.assertEqual({row["entity_id"] for row in listed_b}, {self.self_b})

    def test_shared_scope_requires_user_identity(self) -> None:
        shared = tenant_scope_id("acme")
        with self.assertRaises(ScopeError):
            anchor_facts.self_entity_id(shared, "")
        filt = ScopeFilter(
            "acme", (shared,), shared, mode="global", writable_scope_ids=(shared,)
        )
        with store.connect(self.db) as connection:
            with self.assertRaises(ScopeError):
                anchors.ensure_default_anchors(
                    connection=connection, scope=ScopeRef("acme", shared, "")
                )
            with bind_identity(None, ScopeRef("acme", shared, ""), filt):
                with self.assertRaises(ScopeError):
                    entities.upsert_entities(
                        connection,
                        "m-anon",
                        {"entities": [{"name": "self", "role": "self"}]},
                    )
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT entity_id FROM entities WHERE scope_id=?", (shared,)
            ).fetchall()
        self.assertEqual({str(row[0]) for row in rows}, {self.self_a, self.self_b})

    def test_resolution_does_not_cross_users(self) -> None:
        self._fact(self.pa, self.ra, self.fa, "tea", "我")
        with bind_identity(self.pa, self.ra, self.fa):
            got_a = anchors.resolve_anchors(
                "我", fuzzy=False, recall=True, db_path=self.db, scope_filter=self.fa
            )
        with bind_identity(self.pb, self.rb, self.fb):
            got_b = anchors.resolve_anchors(
                "我", fuzzy=False, recall=True, db_path=self.db, scope_filter=self.fb
            )
        self.assertEqual([i["entity_id"] for i in got_a], [self.self_a])
        self.assertEqual(got_b, [])
        with store.connect(self.db) as connection:
            self.assertIsNone(
                anchors.anchor_profile(connection, self.self_a, self.fb, user_id="bob")
            )


if __name__ == "__main__":
    unittest.main()
