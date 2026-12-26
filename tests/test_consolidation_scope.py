"""Stage 2 layered consolidation, promotion and scoped rule-level tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core import config
from agent_gateway.core.principal import Principal, ScopeError, ScopeFilter, ScopeRef
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import consolidate, hot, promotion, store
from agent_gateway.services.summarize import summary_rules


def _scope(tenant: str, user: str) -> tuple[Principal, ScopeRef, ScopeFilter]:
    principal = Principal.local(tenant, user)
    ref = ScopeRef.personal(tenant, user)
    filt = ScopeFilter(
        tenant_id=tenant,
        readable_scope_ids=(ref.scope_id,),
        active_scope_id=ref.scope_id,
        mode="personal",
    )
    return principal, ref, filt


def _node(
    node_id: str,
    scope: ScopeRef,
    *,
    created_at: str = "2026-01-01T00:00:00",
    metadata: dict[str, Any] | None = None,
) -> None:
    store.upsert_node(
        node_id,
        layer="hot",
        status="active",
        content_hash_value=node_id,
        title=node_id,
        created_at=created_at,
        updated_at=created_at,
        metadata=metadata or {"data": f"content {node_id}"},
        owner_scope_id=scope.scope_id,
        visibility_scope_id=scope.scope_id,
    )


class ConsolidationScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = str(self.root / "memory_graph.sqlite")
        self.ctx = TenantContext("acme", "alice", str(self.root))
        self.alice_p, self.alice, self.af = _scope("acme", "alice")
        self.bob_p, self.bob, self.bf = _scope("acme", "bob")
        self._bind = bind_tenant_context(self.ctx)
        self._bind.__enter__()
        self.addCleanup(self._bind.__exit__, None, None, None)

    def test_active_hot_and_summary_nodes_are_scoped(self) -> None:
        _node("a1", self.alice)
        _node("a2", self.alice, metadata={"generated_by": "consolidation"})
        _node("b1", self.bob)
        with bind_identity(self.alice_p, self.alice, self.af):
            active = consolidate.active_hot(db_path=self.db, context=self.ctx)
            summaries = consolidate._summary_nodes(self.db, self.ctx)
        self.assertEqual({node["node_id"] for node in active}, {"a1", "a2"})
        self.assertEqual([node["node_id"] for node in summaries], ["a2"])
        with bind_identity(self.bob_p, self.bob, self.bf):
            bob_active = consolidate.active_hot(db_path=self.db, context=self.ctx)
        self.assertEqual({node["node_id"] for node in bob_active}, {"b1"})

    def test_run_daily_binds_requested_scope(self) -> None:
        seen: list[str] = []

        def fake_score(*args: Any, **kwargs: Any) -> int:
            from agent_gateway.core.scope import current_scope_filter

            filt = current_scope_filter()
            seen.append(filt.active_scope_id if filt is not None else "")
            return 0

        async def fake_compress(*args: Any, **kwargs: Any) -> int:
            from agent_gateway.core.scope import current_scope_filter

            filt = current_scope_filter()
            seen.append(filt.active_scope_id if filt is not None else "")
            return 0

        async def fake_merge(**kwargs: Any) -> int:
            return 0

        async def fake_replay(**kwargs: Any) -> dict[str, Any]:
            return {"stopped": "disabled"}

        with (
            mock.patch.object(consolidate, "score_relevance", side_effect=fake_score),
            mock.patch.object(
                consolidate,
                "sample_relations",
                return_value={"pairs": [], "edges": 0, "clusters": [], "rows": {}},
            ),
            mock.patch.object(
                consolidate, "compress_clusters", side_effect=fake_compress
            ),
            mock.patch.object(consolidate, "merge_summaries", side_effect=fake_merge),
            mock.patch(
                "agent_gateway.services.memory.consolidate.replay.run_replay",
                side_effect=fake_replay,
            ),
            mock.patch.object(config, "memory_neuron_enabled", return_value=False),
        ):
            asyncio.run(
                consolidate.run_daily(
                    db_path=self.db, context=self.ctx, scope=self.alice
                )
            )
        self.assertEqual(seen, [self.alice.scope_id, self.alice.scope_id])

    def test_compress_writes_summary_in_target_scope(self) -> None:
        _node("m1", self.alice)
        _node("m2", self.alice)
        rows = {
            "m1": {"payload": {"data": "fact one"}},
            "m2": {"payload": {"data": "fact two"}},
        }

        async def fake_chat(*args: Any, **kwargs: Any) -> str:
            return json.dumps({"summary": "merged fact", "context": "ctx"})

        def fake_write(
            payload: dict[str, Any], now: str, **kwargs: Any
        ) -> dict[str, Any]:
            node_id = "summary-a"
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=node_id,
                title=node_id,
                metadata=payload,
                owner_scope_id=self.alice.scope_id,
                visibility_scope_id=self.alice.scope_id,
            )
            return {"memory_id": node_id}

        with (
            mock.patch(
                "agent_gateway.services.memory.consolidate.llm_client.is_configured",
                return_value=True,
            ),
            mock.patch(
                "agent_gateway.services.memory.consolidate.llm_client.achat",
                side_effect=fake_chat,
            ),
            mock.patch.object(hot, "_write_memory", side_effect=fake_write),
        ):
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["m1", "m2"]],
                    rows,
                    db_path=self.db,
                    context=self.ctx,
                    target_scope=self.alice,
                )
            )
        self.assertEqual(written, 1)
        node = store.get_node("summary-a", db_path=self.db)
        assert node is not None
        self.assertEqual(node["owner_scope_id"], self.alice.scope_id)

    def test_maintenance_compress_writes_member_scope_not_tenant_wide(self) -> None:
        from agent_gateway.core.scope import (
            current_scope_filter,
            tenant_wide_scope_filter,
        )

        _node("m1", self.alice)
        _node("m2", self.alice)
        rows = {
            "m1": {"payload": {"data": "fact one"}},
            "m2": {"payload": {"data": "fact two"}},
        }
        scopes: list[str] = []

        async def fake_chat(*args: Any, **kwargs: Any) -> str:
            return json.dumps({"summary": "merged fact", "context": "ctx"})

        def fake_write(
            payload: dict[str, Any], now: str, **kwargs: Any
        ) -> dict[str, Any]:
            filt = current_scope_filter()
            active = filt.active_scope_id if filt is not None else ""
            scopes.append(active)
            node_id = "summary-maint"
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=node_id,
                title=node_id,
                metadata=payload,
                owner_scope_id=active,
                visibility_scope_id=active,
            )
            return {"memory_id": node_id}

        wide = tenant_wide_scope_filter(self.ctx)
        wide_ref = ScopeRef(self.ctx.tenant_id, wide.active_scope_id)
        with (
            bind_identity(self.alice_p, wide_ref, wide),
            mock.patch(
                "agent_gateway.services.memory.consolidate.llm_client.is_configured",
                return_value=True,
            ),
            mock.patch(
                "agent_gateway.services.memory.consolidate.llm_client.achat",
                side_effect=fake_chat,
            ),
            mock.patch.object(hot, "_write_memory", side_effect=fake_write),
        ):
            written = asyncio.run(
                consolidate.compress_clusters(
                    [["m1", "m2"]],
                    rows,
                    db_path=self.db,
                    context=self.ctx,
                )
            )
        self.assertEqual(written, 1)
        self.assertEqual(scopes, [self.alice.scope_id])
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM memory_edges WHERE from_id='summary-maint' "
                "AND type='derived_from'"
            ).fetchall()
        self.assertEqual([str(item[0]) for item in row], [self.alice.scope_id] * 2)

    def test_merge_impl_binds_group_scope_under_tenant_wide_filter(self) -> None:
        from agent_gateway.core.scope import (
            current_scope_filter,
            tenant_wide_scope_filter,
        )

        wide = tenant_wide_scope_filter(self.ctx)
        wide_ref = ScopeRef(self.ctx.tenant_id, wide.active_scope_id)
        nodes = [
            {"node_id": "s1", "owner_scope_id": self.alice.scope_id, "metadata": {}},
            {"node_id": "s2", "owner_scope_id": self.alice.scope_id, "metadata": {}},
        ]
        seen: list[str] = []

        async def fake_merge(kept: list[dict[str, Any]], **kwargs: Any) -> int:
            filt = current_scope_filter()
            seen.append(filt.active_scope_id if filt is not None else "")
            return 1

        with (
            bind_identity(self.alice_p, wide_ref, wide),
            mock.patch.object(config, "memory_max_summaries", return_value=1),
            mock.patch.object(
                config, "memory_max_summaries_per_episode", return_value=0
            ),
            mock.patch(
                "agent_gateway.services.memory.consolidate.llm_client.is_configured",
                return_value=True,
            ),
            mock.patch.object(consolidate, "_summary_nodes", return_value=nodes),
            mock.patch.object(consolidate, "_merge_groups", return_value=[nodes]),
            mock.patch.object(consolidate, "_is_protected", return_value=False),
            mock.patch.object(consolidate, "_merge_group", side_effect=fake_merge),
        ):
            merged = asyncio.run(
                consolidate.merge_summaries(db_path=self.db, context=self.ctx)
            )
        self.assertEqual(merged, 1)
        self.assertEqual(seen, [self.alice.scope_id])

    def test_cross_scope_supersede_is_rejected(self) -> None:
        _node("old-a", self.alice, created_at="2026-01-01T00:00:00")
        _node("new-b", self.bob, created_at="2026-01-02T00:00:00")
        hot._supersede_older("new-b", "old-a", db_path=self.db, context=self.ctx)
        old_node = store.get_node("old-a", db_path=self.db)
        assert old_node is not None
        self.assertEqual(old_node["status"], "active")

    def test_promotion_copies_node_edge_and_audit(self) -> None:
        _node("src", self.alice)
        actor = Principal(
            tenant_id="acme",
            user_id="alice",
            roles=("admin",),
            readable_scope_ids=(
                self.alice.scope_id,
                "tenant_public:acme",
                "tenant:acme",
            ),
            writable_scope_ids=(
                self.alice.scope_id,
                "tenant_public:acme",
                "tenant:acme",
            ),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        target = ScopeRef("acme", "tenant_public:acme", "alice")
        result = promotion.promote_memories(
            self.alice,
            target,
            ["src"],
            actor,
            reason="share",
            db_path=self.db,
        )
        self.assertEqual(result.count, 1)
        self.assertEqual(result.sources, ["src"])
        promoted = store.get_node(result.promoted[0], db_path=self.db)
        assert promoted is not None
        self.assertEqual(promoted["owner_scope_id"], target.scope_id)
        self.assertEqual(promoted["promoted_from_scope_id"], self.alice.scope_id)
        self.assertEqual(promoted["metadata"]["owner_scope_id"], target.scope_id)
        self.assertEqual(promoted["metadata"]["visibility_scope_id"], target.scope_id)
        self.assertEqual(promoted["metadata"]["promotion"]["source_node_id"], "src")
        with store.connect(self.db) as connection:
            edge = connection.execute(
                "SELECT type, cross_scope, scope_id FROM memory_edges "
                "WHERE from_id=? AND to_id='src'",
                (result.promoted[0],),
            ).fetchone()
            audit = connection.execute(
                "SELECT source_scope_id, target_scope_id, source_node_id, "
                "target_node_id FROM promotion_audit WHERE promotion_id=?",
                (result.audit_ids[0],),
            ).fetchone()
        self.assertEqual(tuple(edge[:2]), ("derived_from", 1))
        self.assertEqual(edge[2], target.scope_id)
        self.assertEqual(
            tuple(audit),
            (self.alice.scope_id, target.scope_id, "src", result.promoted[0]),
        )

    def test_promotion_denies_missing_target_grant(self) -> None:
        _node("src", self.alice)
        target = ScopeRef("acme", "tenant_public:acme", "alice")
        actor = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        with self.assertRaises(ScopeError) as error:
            promotion.promote_memories(
                self.alice, target, ["src"], actor, db_path=self.db
            )
        self.assertEqual(error.exception.code, "promotion_denied")

    def test_promotion_rejects_cross_tenant(self) -> None:
        _node("src", self.alice)
        actor = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        other = ScopeRef("globex", "tenant_public:globex", "alice")
        with self.assertRaises(ScopeError) as error:
            promotion.promote_memories(
                self.alice, other, ["src"], actor, db_path=self.db
            )
        self.assertEqual(error.exception.code, "scope_invalid")

    def test_rules_levels_follow_config_and_keep_source_version(self) -> None:
        configured = [
            {"id": "org", "label": "Organization", "order": 20, "version": "2"},
            {"id": "team", "label": "Team", "order": 10, "version": "1"},
        ]
        with mock.patch.object(
            config,
            "yaml_value",
            side_effect=lambda path, default, context=None: configured,
        ):
            levels = summary_rules.rule_levels(self.ctx)
        self.assertEqual([item.id for item in levels], ["team", "org"])
        self.assertEqual(levels[0].version, "1")
        with (
            mock.patch.object(
                config,
                "yaml_value",
                side_effect=lambda path, default, context=None: configured,
            ),
            mock.patch.object(summary_rules, "RULES_MIN_CANDIDATES", 2),
            mock.patch.object(
                summary_rules,
                "_llm_chat",
                return_value=json.dumps(
                    {
                        "norms": [
                            {
                                "title": "rule one",
                                "level": "org",
                                "summary": "always do one",
                                "source": "doc",
                            },
                            {
                                "title": "rule two",
                                "level": "team",
                                "summary": "always do two",
                                "source": "doc",
                            },
                        ]
                    }
                ),
            ),
            mock.patch.object(summary_rules, "mcp_dir", return_value=self.root / "MCP"),
            mock.patch.object(
                summary_rules,
                "skills_rules_dir",
                return_value=self.root / "MCP" / "Rules",
            ),
        ):
            result = summary_rules._run_phase3(
                [{"topic": "t", "facts": "f"}], "2026-12-25", scope=self.alice
            )
            entries = summary_rules.resolve_rules(scope_filter=self.af)
        self.assertIn("norms_org.md+1", result.get("updated", ""))
        self.assertIn("norms_team.md+1", result.get("updated", ""))
        org = next(item for item in entries if item["level"] == "org")
        self.assertEqual(org["source_scope"], self.alice.scope_id)
        self.assertEqual(org["version"], "2")


if __name__ == "__main__":
    unittest.main()
