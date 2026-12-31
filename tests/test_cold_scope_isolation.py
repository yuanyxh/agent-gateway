"""Stage 1 cold-layer scope isolation tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import archive, cold_scope_migration, store
from agent_gateway.services.memory.service import MemoryService


def _scope(user: str) -> tuple[ScopeRef, ScopeFilter, Principal]:
    principal = Principal.local("acme", user)
    ref = ScopeRef.personal("acme", user)
    filt = ScopeFilter("acme", (ref.scope_id,), ref.scope_id)
    return ref, filt, principal


class ColdScopeIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.alice, self.fa, self.pa = _scope("alice")
        self.bob, self.fb, self.pb = _scope("bob")

    def test_cold_point_id_includes_scope(self) -> None:
        first = store.cold_point_id(self.alice.scope_id, "notes/a.md", "same body")
        second = store.cold_point_id(self.bob.scope_id, "notes/a.md", "same body")
        again = store.cold_point_id(self.alice.scope_id, "notes/a.md", "same body")
        self.assertEqual(first, again)
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, store.cold_point_id("notes/a.md", "same body"))

    def test_cold_content_checks_payload_scope(self) -> None:
        point = SimpleNamespace(
            payload={"content": "alice cold", "scope_id": self.alice.scope_id}
        )
        qdrant = mock.Mock()
        qdrant.retrieve.return_value = [point]
        runtime = SimpleNamespace(
            get_hot_memory=lambda: None,
            get_qdrant=lambda: qdrant,
            layout=SimpleNamespace(cold_collection="cold"),
        )
        ctx = TenantContext("acme", "bob", str(self.root))
        service = MemoryService(ctx, cast(Any, runtime))
        with bind_identity(self.pb, self.bob, self.fb):
            content = service._cold_content({"metadata": {"point_id": "p1"}})
        self.assertEqual(content, "")
        ctx_alice = TenantContext("acme", "alice", str(self.root))
        service_a = MemoryService(ctx_alice, cast(Any, runtime))
        with bind_identity(self.pa, self.alice, self.fa):
            content_a = service_a._cold_content({"metadata": {"point_id": "p1"}})
        self.assertEqual(content_a, "alice cold")

    def test_archive_scope_filter_skips_other_scope(self) -> None:
        payload_a = {"data": "a", "metadata": {"scope_id": self.alice.scope_id}}
        payload_b = {"data": "b", "metadata": {"scope_id": self.bob.scope_id}}
        self.assertTrue(archive._scope_visible(payload_a, self.fa))
        self.assertFalse(archive._scope_visible(payload_b, self.fa))

    def test_cold_vector_candidates_filtered_by_scope(self) -> None:
        from agent_gateway.services.memory import hot
        from agent_gateway.services.memory import store as memory_store

        row_a = SimpleNamespace(
            id="pa",
            score=0.6,
            payload={"content": "a", "scope_id": self.alice.scope_id},
        )
        row_b = SimpleNamespace(
            id="pb",
            score=0.6,
            payload={"content": "b", "scope_id": self.bob.scope_id},
        )
        qdrant = mock.Mock()
        qdrant.query_points.return_value = SimpleNamespace(points=[row_a, row_b])
        node_a = {
            "node_id": "cold:a",
            "layer": "cold",
            "status": "active",
            "metadata": {
                "fact": "a",
                "point_id": "pa",
                "scope_id": self.alice.scope_id,
                "owner_scope_id": self.alice.scope_id,
                "visibility_scope_id": self.alice.scope_id,
            },
        }
        with (
            mock.patch(
                "agent_gateway.core.runtime_state.get_qdrant", return_value=qdrant
            ),
            mock.patch.object(hot, "get_hot_memory", return_value=None),
            mock.patch.object(
                hot, "embed_query", return_value=SimpleNamespace(tolist=lambda: [0.1])
            ),
            mock.patch.object(
                memory_store,
                "find_node_by_point_id",
                side_effect=lambda pid, **kwargs: node_a if pid == "pa" else None,
            ) as find_node,
        ):
            with bind_identity(self.pa, self.alice, self.fa):
                candidates = hot._vector_candidates("query", "current")
        self.assertEqual([item["node_id"] for item in candidates], ["cold:a"])
        query_filter = qdrant.query_points.call_args.kwargs.get("query_filter")
        self.assertIsNotNone(query_filter)
        find_node.assert_any_call("pa", scope_filter=self.fa)

    def test_cold_forget_denies_other_scope_without_side_effects(self) -> None:
        qdrant = mock.Mock()
        qdrant.retrieve.return_value = [
            SimpleNamespace(
                payload={"content": "bob cold", "scope_id": self.bob.scope_id}
            )
        ]
        runtime = SimpleNamespace(
            get_hot_memory=lambda: None,
            get_qdrant=lambda: qdrant,
            layout=SimpleNamespace(cold_collection="cold"),
        )
        service = MemoryService(
            TenantContext("acme", "alice", str(self.root)), cast(Any, runtime)
        )
        with bind_identity(self.pa, self.alice, self.fa):
            result = asyncio.run(service._forget_cold("p-bob"))
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "not_found")
        qdrant.set_payload.assert_not_called()

    def test_cold_migration_backfills_scope_and_rebuilds_point_id(self) -> None:
        old_id = "legacy-point-1"
        point = SimpleNamespace(
            id=old_id,
            payload={
                "content": "same body",
                "source_file": "notes/a.md",
                "user_id": "alice",
                "metadata": {"content": "same body", "source_file": "notes/a.md"},
            },
            vector=[0.1, 0.2],
        )
        plan = cold_scope_migration.plan_point(
            point, tenant_id="acme", default_user_id="fallback"
        )
        self.assertTrue(plan.changed)
        self.assertEqual(plan.payload["scope_id"], self.alice.scope_id)
        self.assertEqual(plan.payload["owner_scope_id"], self.alice.scope_id)
        self.assertEqual(plan.payload["visibility_scope_id"], self.alice.scope_id)
        self.assertIs(plan.payload["protected"], False)
        self.assertEqual(plan.payload["tenant_id"], "acme")
        self.assertEqual(
            plan.new_id,
            store.cold_point_id(self.alice.scope_id, "notes/a.md", "same body"),
        )
        self.assertNotEqual(plan.new_id, old_id)
        already = SimpleNamespace(
            id="scoped",
            payload={"scope_id": self.bob.scope_id, "content": "x"},
        )
        scoped_plan = cold_scope_migration.plan_point(
            already, tenant_id="acme", default_user_id="alice"
        )
        self.assertTrue(scoped_plan.changed)
        self.assertEqual(scoped_plan.new_id, "scoped")
        self.assertEqual(scoped_plan.payload["owner_scope_id"], self.bob.scope_id)
        self.assertEqual(scoped_plan.payload["visibility_scope_id"], self.bob.scope_id)
        complete = SimpleNamespace(
            id="complete",
            payload={
                "scope_id": self.bob.scope_id,
                "owner_scope_id": self.bob.scope_id,
                "visibility_scope_id": self.bob.scope_id,
                "tenant_id": "acme",
                "user_id": "bob",
                "owner_user_id": "bob",
                "protected": False,
                "content": "x",
            },
        )
        self.assertFalse(
            cold_scope_migration.plan_point(
                complete, tenant_id="acme", default_user_id="alice"
            ).changed
        )
        protected = SimpleNamespace(
            id="protected",
            payload={
                "content": "x",
                "user_id": "alice",
                "metadata": {"protected": True},
            },
        )
        protected_plan = cold_scope_migration.plan_point(
            protected, tenant_id="acme", default_user_id="fallback"
        )
        self.assertTrue(protected_plan.payload["protected"])
        self.assertTrue(protected_plan.payload["metadata"]["protected"])

    def test_cold_migration_apply_upserts_new_point_and_deletes_old(self) -> None:
        point = SimpleNamespace(
            id="legacy-point-1",
            payload={
                "content": "body",
                "source_file": "notes/b.md",
                "user_id": "alice",
            },
            vector=[1.0, 0.0],
        )

        class _Client:
            def __init__(self) -> None:
                self.upserted: list[Any] = []
                self.deleted: list[Any] = []
                self.filters: list[Any] = []

            def scroll(self, **kwargs: Any) -> tuple[list[Any], None]:
                self.filters.append(kwargs.get("scroll_filter"))
                return [point], None

            def upsert(self, *, collection_name: str, points: list[Any]) -> None:
                self.upserted.extend(points)

            def delete(
                self, *, collection_name: str, points_selector: list[Any]
            ) -> None:
                self.deleted.extend(points_selector)

        client = _Client()
        result = cold_scope_migration.migrate_collection(
            client,
            "cold",
            tenant_id="acme",
            default_user_id="fallback",
            apply=True,
        )
        self.assertEqual(result["changed"], 1)
        self.assertEqual(result["moved"], 1)
        self.assertEqual(len(client.upserted), 1)
        self.assertEqual(client.deleted, ["legacy-point-1"])
        self.assertEqual(client.upserted[0].payload["scope_id"], self.alice.scope_id)

    def test_cold_migration_limit_returns_resumable_cursor(self) -> None:
        points = [
            SimpleNamespace(
                id=f"legacy-{i}",
                payload={
                    "content": f"body-{i}",
                    "source_file": f"notes/{i}.md",
                    "user_id": "alice",
                },
                vector=[0.1, 0.2],
            )
            for i in range(3)
        ]

        class _Client:
            def __init__(self) -> None:
                self.offsets: list[Any] = []

            def scroll(self, **kwargs: Any) -> tuple[list[Any], Any]:
                offset = kwargs.get("offset")
                self.offsets.append(offset)
                start = int(offset) if offset is not None else 0
                end = min(start + int(kwargs.get("limit") or len(points)), len(points))
                next_offset = str(end) if end < len(points) else None
                return points[start:end], next_offset

        client = _Client()
        first = cold_scope_migration.migrate_collection(
            client, "cold", tenant_id="acme", default_user_id="alice", limit=2
        )
        self.assertEqual(first["scanned"], 2)
        self.assertFalse(first["done"])
        self.assertEqual(first["next_cursor"], "2")
        second = cold_scope_migration.migrate_collection(
            client,
            "cold",
            tenant_id="acme",
            default_user_id="alice",
            limit=2,
            cursor=first["next_cursor"],
        )
        self.assertEqual(second["scanned"], 1)
        self.assertTrue(second["done"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(client.offsets, [None, 2])

    def test_rewrite_graph_preserves_cross_scope_and_other_scope_edges(self) -> None:
        db = str(self.root / "graph.sqlite")
        old_node = "legacy-node"
        with store.connect(db) as connection:
            connection.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, "
                "content_hash, title, source_file, created_at, updated_at, "
                "metadata, owner_scope_id, visibility_scope_id) "
                "VALUES (?, 'cold','','active',?,?,'notes/a.md',"
                "'2026-01-01','2026-01-01',?, '', '')",
                (
                    old_node,
                    "hash-a",
                    old_node,
                    json.dumps({"legacy_id": "legacy-point", "fact": "content"}),
                ),
            )
            rows = (
                (old_node, "target", "normal", "", 0),
                (old_node, "target2", "cross", self.bob.scope_id, 1),
                (old_node, "target3", "other", self.bob.scope_id, 0),
            )
            for from_id, to_id, predicate, scope_id, cross in rows:
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "created_at, scope_id, cross_scope) "
                    "VALUES (?, ?, 'fact', ?, '2026-01-01', ?, ?)",
                    (from_id, to_id, predicate, scope_id, cross),
                )
        updated = cold_scope_migration._rewrite_graph(
            {"legacy-point": "new-point"},
            {"legacy-point": self.alice.scope_id},
            "acme",
            "alice",
            db,
            payload_map={"legacy-point": {"protected": True}},
        )
        self.assertEqual(updated, 1)
        with store.connect(db) as connection:
            row = connection.execute(
                "SELECT node_id, owner_scope_id, visibility_scope_id, source_file, "
                "metadata FROM memory_nodes WHERE node_id=?",
                (old_node,),
            ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row[1], self.alice.scope_id)
            self.assertEqual(row[2], self.alice.scope_id)
            self.assertEqual(row[3], "notes/a.md")
            metadata = json.loads(row[4])
            self.assertIs(metadata.get("protected"), True)
            self.assertIn("legacy-point", metadata.get("legacy_ids") or [])
            edges = {
                r[0]: (r[1], r[2])
                for r in connection.execute(
                    "SELECT predicate, scope_id, cross_scope FROM memory_edges"
                ).fetchall()
            }
        self.assertEqual(edges["normal"], (self.alice.scope_id, 0))
        self.assertEqual(edges["cross"], (self.bob.scope_id, 1))
        self.assertEqual(edges["other"], (self.bob.scope_id, 0))

    def test_rewrite_graph_keeps_previous_cold_node_id_resolvable(self) -> None:
        db = str(self.root / "graph.sqlite")
        with store.connect(db) as connection:
            connection.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, "
                "content_hash, title, source_file, created_at, updated_at, "
                "metadata, owner_scope_id, visibility_scope_id) "
                "VALUES (?, 'cold','','active',?,?,'notes/a.md',"
                "'2026-01-01','2026-01-01',?, '', '')",
                (
                    "cold:old",
                    "hash-a",
                    "cold:old",
                    json.dumps({"point_id": "old-point", "fact": "content"}),
                ),
            )
        cold_scope_migration._rewrite_graph(
            {"old-point": "new-point"},
            {"old-point": self.alice.scope_id},
            "acme",
            "alice",
            db,
        )
        new_node = store.cold_node_id("notes/a.md", "hash-a", self.alice.scope_id)
        with store.connect(db) as connection:
            row = connection.execute(
                "SELECT metadata FROM memory_nodes WHERE node_id=?", (new_node,)
            ).fetchone()
        self.assertIsNotNone(row)
        metadata = json.loads(row[0])
        self.assertEqual(metadata["point_id"], "new-point")
        self.assertIn("old-point", metadata["legacy_ids"])
        self.assertIn("cold:old", metadata["legacy_ids"])
        resolved = store.find_nodes_by_point_ids(["cold:old", "old-point"], db)
        self.assertEqual(resolved["cold:old"]["node_id"], new_node)
        self.assertEqual(resolved["old-point"]["node_id"], new_node)

    def test_cold_migration_uses_default_user_when_payload_lacks_user(self) -> None:
        point = SimpleNamespace(
            id="legacy-point-2",
            payload={"content": "c", "source_file": "s.md"},
            vector=[0.0, 1.0],
        )
        plan = cold_scope_migration.plan_point(
            point, tenant_id="acme", default_user_id="bob"
        )
        self.assertEqual(plan.payload["scope_id"], self.bob.scope_id)
        self.assertEqual(plan.payload["owner_user_id"], "bob")

    def test_find_nodes_by_point_ids_resolves_every_alias(self) -> None:
        db = str(self.root / "memory_graph.sqlite")
        with store.connect(db) as connection:
            connection.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, "
                "content_hash, title, source_file, created_at, updated_at, "
                "metadata, owner_scope_id, visibility_scope_id) "
                "VALUES (?, 'cold','','active',?,?,'notes/a.md',"
                "'2026-01-01','2026-01-01',?,?,?)",
                (
                    "cold:canonical",
                    "hash-a",
                    "cold:canonical",
                    json.dumps(
                        {
                            "point_id": "point-a",
                            "legacy_id": "legacy-a",
                            "legacy_ids": ["older-a"],
                        }
                    ),
                    self.alice.scope_id,
                    self.alice.scope_id,
                ),
            )
        resolved = store.find_nodes_by_point_ids(
            ["point-a", "legacy-a", "older-a", "cold:canonical", "other"],
            db,
            scope_filter=self.fa,
        )
        for alias in ("point-a", "legacy-a", "older-a", "cold:canonical"):
            self.assertEqual(resolved[alias]["node_id"], "cold:canonical")
        self.assertNotIn("other", resolved)
        denied = store.find_nodes_by_point_ids(["point-a"], db, scope_filter=self.fb)
        self.assertEqual(denied, {})

    def test_mcp_forget_cold_denies_other_scope(self) -> None:
        from agent_gateway.core.tenant import bind_tenant_context
        from agent_gateway.services.mcp import server_memory

        qdrant = mock.Mock()
        qdrant.retrieve.return_value = [
            SimpleNamespace(
                payload={"content": "bob cold", "scope_id": self.bob.scope_id}
            )
        ]
        ctx = TenantContext("acme", "alice", str(self.root))
        with (
            bind_tenant_context(ctx),
            bind_identity(self.pa, self.alice, self.fa),
            mock.patch.object(server_memory, "get_qdrant", return_value=qdrant),
            mock.patch.object(
                server_memory,
                "StorageLayout",
                SimpleNamespace(
                    from_config=lambda *_: SimpleNamespace(cold_collection="cold")
                ),
            ),
        ):
            output = asyncio.run(
                cast(
                    Any,
                    server_memory._handle_forget(
                        {"layer": "cold", "point_id": "p-bob"}
                    ),
                )
            )
        payload = json.loads(output[0].text)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["cold"]["error"], "not_found")
        qdrant.set_payload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
