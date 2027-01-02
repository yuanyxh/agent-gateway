"""Stage 1 retrieval arms, graph and by-id scope isolation tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core.memory_lifecycle import visible_to
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import (
    TenantContext,
    bind_tenant_context,
    current_tenant_context,
)
from agent_gateway.core import runtime_state
from agent_gateway.services.memory import graph, store
from agent_gateway.services.memory.runtime import MemoryRuntime
from agent_gateway.services.memory.service import MemoryService
from agent_gateway.services.retrieval import autocalibrate
from agent_gateway.services.retrieval.arms.lexical import LexicalMemoryArm
from agent_gateway.services.retrieval.arms.recall import ColdMemoryArm, HotMemoryArm
from agent_gateway.services.retrieval.arms.wiki import WikiArm
from agent_gateway.services.retrieval.arms.semantic import SemanticArm
from agent_gateway.services.retrieval.gate import thresholds
from agent_gateway.services.retrieval.types import Query, RetrievedItem


def _scope(tenant: str, user: str) -> tuple[ScopeRef, ScopeFilter, Principal]:
    principal = Principal.local(tenant, user)
    ref = ScopeRef.personal(tenant, user)
    filt = ScopeFilter(tenant, (ref.scope_id,), ref.scope_id)
    return ref, filt, principal


class RetrievalScopeIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "graph.sqlite")
        self.alice, self.fa, self.pa = _scope("acme", "alice")
        self.bob, self.fb, self.pb = _scope("acme", "bob")

    def test_visible_to_scope_and_principal_semantics(self) -> None:
        meta = {"visibility": "agent-specific", "owner_agent_id": "agent-a"}
        self.assertTrue(visible_to(meta, "agent-a"))
        self.assertFalse(visible_to(meta, "agent-b"))
        scope_meta = {
            "visibility": "agent-specific",
            "owner_agent_id": "agent-a",
            "owner_scope_id": self.alice.scope_id,
            "visibility_scope_id": self.alice.scope_id,
        }
        self.assertFalse(visible_to(scope_meta, "agent-a", scope_filter=self.fb))
        self.assertTrue(visible_to(scope_meta, "agent-a", scope_filter=self.fa))
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            agent_id="agent-a",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        self.assertTrue(visible_to(meta, "forged", reader=jwt))
        other = Principal(
            tenant_id="acme",
            user_id="bob",
            agent_id="agent-b",
            readable_scope_ids=(self.alice.scope_id,),
            writable_scope_ids=(),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        self.assertFalse(visible_to(meta, "agent-a", reader=other))
        user_only = {"visibility": "user-only", "owner_user_id": "alice"}
        self.assertTrue(visible_to(user_only, "", reader=jwt))
        self.assertFalse(visible_to(user_only, "", reader=other))

    def test_graph_walk_filters_cross_scope_nodes(self) -> None:
        with store.connect(self.db) as connection:
            for node_id, scope in (
                ("root", self.alice),
                ("child", self.alice),
                ("leak", self.bob),
            ):
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, type, status, "
                    "content_hash, title, source_file, created_at, updated_at, metadata, "
                    "owner_scope_id, visibility_scope_id) "
                    "VALUES (?, 'hot','','active',?,'','','2026-01-01','2026-01-01',"
                    "'{}',?,?)",
                    (node_id, node_id, scope.scope_id, scope.scope_id),
                )
            for parent, child in (("root", "child"), ("root", "leak")):
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "weight, created_at, metadata, scope_id) "
                    "VALUES (?, ?, 'relates', '', 1.0, '2026-01-01', '{}', ?)",
                    (parent, child, self.alice.scope_id),
                )
        result = graph.walk(
            "root", "relates", max_nodes=10, db_path=self.db, scope_filter=self.fa
        )
        ids = {n["node_id"] for n in result["nodes"]}
        self.assertIn("root", ids)
        self.assertIn("child", ids)
        self.assertNotIn("leak", ids)

    def test_service_tools_by_id_deny_other_scope(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, "
                "content_hash, title, source_file, created_at, updated_at, metadata, "
                "owner_scope_id, visibility_scope_id) "
                "VALUES ('m-a','hot','','active','h','t','','2026-01-01','2026-01-01',"
                "'{}',?,?)",
                (self.alice.scope_id, self.alice.scope_id),
            )
        runtime = SimpleNamespace(
            get_hot_memory=lambda: None,
            get_qdrant=lambda: None,
            layout=SimpleNamespace(),
        )
        service = MemoryService(
            TenantContext("acme", "bob", self._tmp.name),
            cast(Any, runtime),
        )
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            with bind_identity(self.pb, self.bob, self.fb):
                get_result = asyncio.run(service.tool_memory_get({"node_id": "m-a"}))
                graph_result = asyncio.run(
                    service.tool_memory_graph({"node_id": "m-a"})
                )
                expand_result = asyncio.run(
                    service.tool_memory_expand({"node_id": "m-a"})
                )
        self.assertFalse(get_result["found"])
        self.assertFalse(graph_result["found"])
        self.assertFalse(expand_result["found"])

    def test_processed_bit_denies_other_scope_without_side_effects(self) -> None:
        from agent_gateway.services.memory import hot

        fake_hot = mock.Mock()
        fake_hot.get.return_value = {
            "id": "m-b",
            "metadata": {
                "owner_scope_id": self.bob.scope_id,
                "visibility_scope_id": self.bob.scope_id,
                "processed": 0,
            },
        }
        with mock.patch.object(hot, "get_hot_memory", return_value=fake_hot):
            denied = hot.set_processed_bit(
                "m-b",
                0,
                1,
                context=TenantContext("acme", "alice", self._tmp.name),
                scope_filter=self.fa,
            )
        self.assertFalse(denied)
        fake_hot.vector_store.client.set_payload.assert_not_called()
        fake_hot.get.return_value = {
            "id": "m-a",
            "metadata": {
                "owner_scope_id": self.alice.scope_id,
                "visibility_scope_id": self.alice.scope_id,
                "processed": 0,
            },
        }
        with mock.patch.object(hot, "get_hot_memory", return_value=fake_hot):
            allowed = hot.set_processed_bit(
                "m-a",
                0,
                1,
                context=TenantContext("acme", "alice", self._tmp.name),
                scope_filter=self.fa,
            )
        self.assertTrue(allowed)
        fake_hot.vector_store.client.set_payload.assert_called_once()

    def test_lexical_arm_only_scans_readable_scope(self) -> None:
        with store.connect(self.db) as connection:
            for node_id, scope, text in (
                ("a-node", self.alice, "alice shared keyword"),
                ("b-node", self.bob, "bob shared keyword"),
            ):
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, type, status, "
                    "content_hash, title, source_file, created_at, updated_at, metadata, "
                    "owner_scope_id, visibility_scope_id) "
                    "VALUES (?, 'hot','','active',?,?,'','2026-01-01','2026-01-01',?,?,?)",
                    (
                        node_id,
                        node_id,
                        text,
                        '{"fact": "' + text + '"}',
                        scope.scope_id,
                        scope.scope_id,
                    ),
                )
        arm = LexicalMemoryArm(
            db_path=self.db,
            layers=("hot",),
            context=TenantContext("acme", "alice", self._tmp.name),
            scope_filter=self.fa,
        )
        result = arm.retrieve(Query(text="keyword", root_text="keyword"), 10)
        self.assertEqual({item.id for item in result.items}, {"a-node"})

    def test_cold_arm_drops_other_scope_payloads(self) -> None:
        from agent_gateway.services.retrieval.arms import recall as recall_arms

        point_a = SimpleNamespace(
            id="pa",
            score=0.9,
            payload={
                "content": "alice cold",
                "scope_id": self.alice.scope_id,
                "archived": False,
            },
        )
        point_b = SimpleNamespace(
            id="pb",
            score=0.95,
            payload={
                "content": "bob cold",
                "scope_id": self.bob.scope_id,
                "archived": False,
            },
        )
        qdrant = mock.Mock()
        qdrant.query_points.return_value = SimpleNamespace(points=[point_a, point_b])
        with (
            mock.patch.object(recall_arms, "_qdrant_client", return_value=qdrant),
            mock.patch.object(
                recall_arms,
                "_layout",
                return_value=SimpleNamespace(cold_collection="cold"),
                create=True,
            ),
            mock.patch(
                "agent_gateway.core.embedder.embed_query",
                return_value=SimpleNamespace(tolist=lambda: [0.1]),
            ),
            mock.patch.object(recall_arms, "update_cold_heat"),
        ):
            arm = ColdMemoryArm(
                min_score=0.1,
                context=TenantContext("acme", "alice", self._tmp.name),
                scope_filter=self.fa,
            )
            result = arm.retrieve(Query(text="cold"), 10)
        self.assertEqual([item.id for item in result.items], ["pa"])

    def test_cold_arm_returns_canonical_node_id_and_heats_point(self) -> None:
        from agent_gateway.services.retrieval.arms import recall as recall_arms

        point = SimpleNamespace(
            id="pa",
            score=0.9,
            payload={
                "content": "alice cold",
                "scope_id": self.alice.scope_id,
                "archived": False,
            },
        )
        qdrant = mock.Mock()
        qdrant.query_points.return_value = SimpleNamespace(points=[point])
        with (
            mock.patch.object(recall_arms, "_qdrant_client", return_value=qdrant),
            mock.patch.object(
                recall_arms,
                "_layout",
                return_value=SimpleNamespace(cold_collection="cold"),
                create=True,
            ),
            mock.patch(
                "agent_gateway.core.embedder.embed_query",
                return_value=SimpleNamespace(tolist=lambda: [0.1]),
            ),
            mock.patch.object(
                recall_arms,
                "_canonical_cold_ids",
                return_value={"pa": "cold:canonical:pa"},
            ),
            mock.patch.object(recall_arms, "update_cold_heat") as heat,
        ):
            arm = ColdMemoryArm(
                min_score=0.1,
                context=TenantContext("acme", "alice", self._tmp.name),
                scope_filter=self.fa,
            )
            result = arm.retrieve(Query(text="cold"), 10)
        self.assertEqual([item.id for item in result.items], ["cold:canonical:pa"])
        heat.assert_called_once_with("pa", arm._context)

    def test_episode_expansion_filters_scope_payloads(self) -> None:
        from agent_gateway.services.retrieval.arms import recall as recall_arms

        seed = RetrievedItem(
            id="seed",
            kind="memory",
            score=0.9,
            score_kind="dense",
            layer="hot",
            extra={"episode_id": "ep1"},
        )
        points = [
            SimpleNamespace(
                id="a-sib",
                payload={
                    "data": "alice sibling",
                    "status": "active",
                    "scope_id": self.alice.scope_id,
                },
                vector=None,
            ),
            SimpleNamespace(
                id="b-sib",
                payload={
                    "data": "bob sibling",
                    "status": "active",
                    "scope_id": self.bob.scope_id,
                },
                vector=None,
            ),
        ]

        class _Client:
            def __init__(self) -> None:
                self.kwargs: dict[str, Any] = {}

            def scroll(self, **kwargs: Any) -> tuple[list[Any], None]:
                self.kwargs = kwargs
                return points, None

        client = _Client()
        expanded = recall_arms._expand_episode_layer(
            [seed],
            None,
            0.1,
            layer="hot",
            client=client,
            collection="hot",
            accept=lambda payload: True,
            content_key="data",
            extra_fields=lambda payload, episode_id: {},
            warning="test",
            context=TenantContext("acme", "alice", self._tmp.name),
            scope_filter=self.fa,
        )
        self.assertEqual([item.id for item in expanded], ["a-sib"])
        scroll_filter = client.kwargs["scroll_filter"]
        self.assertTrue(scroll_filter.should)

    def test_autocalibrate_scan_filters_scope_and_payload(self) -> None:
        points = [
            SimpleNamespace(
                id="p1",
                payload={
                    "content": "alice calibration body",
                    "scope_id": self.alice.scope_id,
                },
            ),
            SimpleNamespace(
                id="p2",
                payload={
                    "content": "bob calibration body",
                    "scope_id": self.bob.scope_id,
                },
            ),
        ]

        class _Client:
            def __init__(self) -> None:
                self.kwargs: dict[str, Any] = {}

            def scroll(self, **kwargs: Any) -> tuple[list[Any], None]:
                self.kwargs = kwargs
                return points, None

        client = _Client()
        samples = autocalibrate._scan_samples(
            client,
            "cold",
            text_key="content",
            label="cold",
            query_filter=autocalibrate._cold_scope_filter(self.fa),
            scope_filter=self.fa,
        )
        self.assertEqual([sample[0] for sample in samples], ["p1"])
        self.assertIsNotNone(client.kwargs["scroll_filter"])
        self.assertFalse(
            autocalibrate._payload_visible({"scope_id": self.bob.scope_id}, self.fa)
        )
        self.assertTrue(
            autocalibrate._payload_visible(
                {"metadata": {"scope_id": self.alice.scope_id}}, self.fa
            )
        )

    def test_hot_arm_scope_modes_use_mem0_wildcard_and_scope_visibility(self) -> None:
        public = tenant_public_scope_id("acme")
        rows = [
            {
                "id": "private",
                "memory": "alice private needle",
                "score": 0.9,
                "metadata": {"owner_scope_id": self.alice.scope_id, "user_id": "alice"},
            },
            {
                "id": "public",
                "memory": "shared needle",
                "score": 0.8,
                "metadata": {"owner_scope_id": public, "user_id": "alice"},
            },
        ]

        class FakeHot:
            filters: dict[str, Any] = {}

            def search(self, _query: str, **kwargs: Any) -> list[dict[str, Any]]:
                self.filters = dict(kwargs.get("filters") or {})
                return rows

        hot = FakeHot()
        authorized = ScopeFilter(
            "acme",
            (self.bob.scope_id, public),
            self.bob.scope_id,
            mode="authorized",
        )
        bob = Principal(
            tenant_id="acme",
            user_id="bob",
            readable_scope_ids=(self.bob.scope_id, public),
            active_scope_id=self.bob.scope_id,
            mode="jwt",
        )
        ref = ScopeRef("acme", self.bob.scope_id, "bob")
        with (
            bind_identity(bob, ref, authorized),
            mock.patch.object(runtime_state, "get_hot_memory", return_value=hot),
            mock.patch(
                "agent_gateway.services.retrieval.arms.recall.memory_store.get_nodes",
                return_value={},
            ),
        ):
            result = HotMemoryArm(min_score=0.0, scope_filter=authorized).retrieve(
                Query(text="needle", language="en", root_text="needle"), 5
            )
        self.assertEqual(hot.filters["user_id"], "*")
        self.assertEqual([item.id for item in result.items], ["public"])

    def test_wiki_arm_ignores_plain_notes_under_jwt(self) -> None:
        root = Path(self._tmp.name) / "notes"
        ctx = TenantContext("acme", "alice", self._tmp.name)
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        alice_dir = root / "scopes" / self.alice.scope_id
        bob_dir = root / "scopes" / self.bob.scope_id
        (alice_dir / "wiki").mkdir(parents=True)
        (bob_dir / "wiki").mkdir(parents=True)
        (alice_dir / "a.md").write_text("alpha beta", encoding="utf-8")
        (bob_dir / "b.md").write_text("alpha beta", encoding="utf-8")
        with (
            mock.patch("agent_gateway.core.config.notes_dir", return_value=str(root)),
            bind_identity(jwt, self.alice, self.fa),
        ):
            result = WikiArm(0.5, context=ctx).retrieve(Query(text="alpha"), 5)
        self.assertEqual([item.id for item in result.items], [])

    def test_semantic_arm_hides_legacy_unscoped_entities_in_jwt(self) -> None:
        now = "2026-06-01T00:00:00"
        with store.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO memory_nodes (node_id, layer, status, content_hash, "
                "title, created_at, updated_at, owner_scope_id, visibility_scope_id) "
                "VALUES ('m1', 'hot', 'active', 'h', '林晓不吃苦瓜', ?, ?, ?, ?)",
                (
                    now,
                    now,
                    self.alice.scope_id,
                    self.alice.scope_id,
                ),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, scope_id, created_at, "
                "updated_at) VALUES ('e1', '林晓', 'person', '', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO entity_mentions (entity_id, memory_id, confidence, "
                "created_at) VALUES ('e1', 'm1', 1.0, ?)",
                (now,),
            )
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        arm = SemanticArm(db_path=self.db)
        with bind_identity(jwt, self.alice, self.fa):
            result = arm.retrieve(Query(text="林晓最近怎么样"), 5)
        self.assertEqual(result.items, [])

    def test_calibration_override_key_is_scope_scoped(self) -> None:
        jwt_a = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        jwt_b = Principal(
            tenant_id="acme",
            user_id="bob",
            readable_scope_ids=(self.bob.scope_id,),
            active_scope_id=self.bob.scope_id,
            mode="jwt",
        )
        with bind_identity(jwt_a, self.alice, self.fa):
            key_a = thresholds.override_key("tag")
        with bind_identity(jwt_b, self.bob, self.fb):
            key_b = thresholds.override_key("tag")
        self.assertEqual(key_a, f"tag@{self.alice.scope_id}")
        self.assertEqual(key_b, f"tag@{self.bob.scope_id}")
        self.assertNotEqual(key_a, key_b)
        self.assertEqual(thresholds.override_key("tag"), "tag")

    def test_lexical_arm_hides_legacy_rows_in_jwt(self) -> None:
        now = "2026-06-01T00:00:00"
        with store.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO memory_nodes (node_id, layer, status, content_hash, "
                "title, metadata, created_at, updated_at, owner_scope_id, "
                "visibility_scope_id) VALUES ('legacy-1', 'hot', 'active', 'h', "
                "'legacy', ?, ?, ?, '', '')",
                (
                    json.dumps({"fact": "legacy secret keyword", "user_id": "alice"}),
                    now,
                    now,
                ),
            )
        jwt = Principal(
            tenant_id="acme",
            user_id="bob",
            readable_scope_ids=(self.bob.scope_id,),
            active_scope_id=self.bob.scope_id,
            mode="jwt",
        )
        arm = LexicalMemoryArm(db_path=self.db, layers=("hot",), scope_filter=self.fb)
        with bind_identity(jwt, self.bob, self.fb):
            result = arm.retrieve(Query(text="legacy secret keyword"), 5)
        self.assertEqual(result.items, [])

    def test_runtime_activate_keeps_request_context(self) -> None:
        base_ctx = TenantContext("acme", "alice", self._tmp.name)
        request_ctx = TenantContext("acme", "bob", self._tmp.name)
        runtime = MemoryRuntime(StorageLayout.from_config(base_ctx), base_ctx)
        with bind_tenant_context(request_ctx), runtime.activate():
            active = current_tenant_context()
            assert active is not None
            self.assertEqual(active.user_id, "bob")

    def test_admin_guard_blocks_jwt_maintenance_routes(self) -> None:
        ctx = TenantContext("acme", "alice", self._tmp.name)
        service = MemoryService(ctx, cast(Any, mock.MagicMock()))
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        with bind_identity(jwt, self.alice, self.fa):
            denied = service._admin_denied()
        assert denied is not None
        self.assertEqual(denied.status_code, 403)
        admin = Principal(
            tenant_id="acme",
            user_id="alice",
            roles=("admin",),
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        with bind_identity(admin, self.alice, self.fa):
            self.assertIsNone(service._admin_denied())
        unbound = service._admin_denied()
        assert unbound is not None
        self.assertEqual(unbound.status_code, 403)


if __name__ == "__main__":
    unittest.main()
