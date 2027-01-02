"""Stage 2 layered neural-network isolation tests."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core.principal import Principal, ScopeError, ScopeRef, ScopeFilter
from agent_gateway.core.scope import bind_scope_filter
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import (
    attractor,
    buffer,
    network,
    network_build,
    promotion,
    replay,
    store,
    strength,
)


class NetworkLayersTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = str(self.root / "memory_graph.sqlite")
        self.ctx = TenantContext("acme", "alice", str(self.root))
        self._bind = bind_tenant_context(self.ctx)
        self._bind.__enter__()
        self.addCleanup(self._bind.__exit__, None, None, None)
        self.dept = ScopeRef("acme", "department:eng", "alice")
        self.personal = ScopeRef.personal("acme", "alice")
        self.ns_dept = network.NetworkScope.for_scope(
            "acme", self.dept.scope_id, kind="department"
        )
        self.ns_personal = network.NetworkScope.for_scope(
            "acme", self.personal.scope_id, kind="personal"
        )

    def _seed(self, scope: ScopeRef, ns: network.NetworkScope, prefix: str) -> None:
        node_id = f"mem-{prefix}"
        store.upsert_node(
            node_id,
            layer="hot",
            status="active",
            content_hash_value=node_id,
            title=node_id,
            metadata={"data": f"data {prefix}"},
            owner_scope_id=scope.scope_id,
            visibility_scope_id=scope.scope_id,
            db_path=self.db,
        )
        neuron_id = f"neu-{prefix}"
        network.upsert_neuron(
            {
                "neuron_id": neuron_id,
                "title": neuron_id,
                "member_count": 1,
                "scope_id": scope.scope_id,
                "network_id": ns.network_id,
            },
            db_path=self.db,
        )
        network.upsert_member(neuron_id, node_id, db_path=self.db)
        network.upsert_activation(
            node_id,
            {
                "strength": 0.8,
                "tier": "active",
                "network_id": ns.network_id,
                "scope_id": scope.scope_id,
            },
            db_path=self.db,
        )

    def test_neurons_and_synapses_stay_in_their_network(self) -> None:
        self._seed(self.dept, self.ns_dept, "d1")
        self._seed(self.dept, self.ns_dept, "d2")
        self._seed(self.personal, self.ns_personal, "p1")
        self.assertTrue(
            network.upsert_synapse(
                {
                    "from_neuron": "neu-d1",
                    "to_neuron": "neu-d2",
                    "weight": 0.9,
                    "network_id": self.ns_dept.network_id,
                    "scope_id": self.dept.scope_id,
                },
                db_path=self.db,
            )
        )
        self.assertFalse(
            network.upsert_synapse(
                {
                    "from_neuron": "neu-d1",
                    "to_neuron": "neu-p1",
                    "weight": 0.9,
                },
                db_path=self.db,
            )
        )
        dept_neurons = {
            item["neuron_id"]
            for item in network.list_neurons(
                db_path=self.db, network_scope=self.ns_dept
            )
        }
        personal_neurons = {
            item["neuron_id"]
            for item in network.list_neurons(
                db_path=self.db, network_scope=self.ns_personal
            )
        }
        self.assertEqual(dept_neurons, {"neu-d1", "neu-d2"})
        self.assertEqual(personal_neurons, {"neu-p1"})
        self.assertTrue(
            network.synapses_of("neu-d1", db_path=self.db, network_scope=self.ns_dept)
        )
        self.assertFalse(
            network.synapses_of(
                "neu-d1", db_path=self.db, network_scope=self.ns_personal
            )
        )

    def test_promotion_creates_cross_scope_synapse(self) -> None:
        self._seed(self.dept, self.ns_dept, "d1")
        self._seed(self.personal, self.ns_personal, "p1")
        actor = Principal(
            tenant_id="acme",
            user_id="alice",
            roles=("admin",),
            readable_scope_ids=(self.personal.scope_id, self.dept.scope_id),
            writable_scope_ids=(self.personal.scope_id, self.dept.scope_id),
            active_scope_id=self.personal.scope_id,
            mode="jwt",
        )
        synapse_id = promotion.promote_network_edge(
            self.personal,
            self.dept,
            "neu-p1",
            "neu-d1",
            actor,
            reason="dept link",
            db_path=self.db,
        )
        self.assertGreater(synapse_id, 0)
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT cross_scope, relation, network_id FROM synapses "
                "WHERE synapse_id=?",
                (synapse_id,),
            ).fetchone()
            audit = connection.execute(
                "SELECT edge_type FROM promotion_audit ORDER BY promotion_id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], "promotion")
        self.assertEqual(row[2], self.ns_dept.network_id)
        self.assertEqual(audit[0], "synapse")
        denied = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.personal.scope_id,),
            active_scope_id=self.personal.scope_id,
            mode="jwt",
        )
        with self.assertRaises(ScopeError):
            promotion.promote_network_edge(
                self.personal,
                self.dept,
                "neu-p1",
                "neu-d1",
                denied,
                db_path=self.db,
            )

    def test_promotion_requires_neurons_in_their_scopes(self) -> None:
        self._seed(self.dept, self.ns_dept, "d1")
        self._seed(self.personal, self.ns_personal, "p1")
        actor = Principal(
            tenant_id="acme",
            user_id="alice",
            roles=("admin",),
            readable_scope_ids=(self.personal.scope_id, self.dept.scope_id),
            writable_scope_ids=(self.personal.scope_id, self.dept.scope_id),
            active_scope_id=self.personal.scope_id,
            mode="jwt",
        )
        with self.assertRaises(ScopeError):
            promotion.promote_network_edge(
                self.personal,
                self.dept,
                "neu-d1",
                "neu-p1",
                actor,
                db_path=self.db,
            )

    def test_cross_scope_edge_visible_only_with_readable_target_scope(self) -> None:
        self._seed(self.dept, self.ns_dept, "d1")
        self._seed(self.personal, self.ns_personal, "p1")
        actor = Principal(
            tenant_id="acme",
            user_id="alice",
            roles=("admin",),
            readable_scope_ids=(self.personal.scope_id, self.dept.scope_id),
            writable_scope_ids=(self.personal.scope_id, self.dept.scope_id),
            active_scope_id=self.personal.scope_id,
            mode="jwt",
        )
        synapse_id = promotion.promote_network_edge(
            self.personal,
            self.dept,
            "neu-p1",
            "neu-d1",
            actor,
            db_path=self.db,
        )
        self.assertGreater(synapse_id, 0)
        personal_only = ScopeFilter(
            "acme", (self.personal.scope_id,), self.personal.scope_id
        )
        both = ScopeFilter(
            "acme",
            (self.personal.scope_id, self.dept.scope_id),
            self.personal.scope_id,
        )
        with bind_scope_filter(personal_only):
            hidden = network.synapses_of(
                "neu-p1", db_path=self.db, network_scope=self.ns_personal
            )
        with bind_scope_filter(both):
            visible = network.synapses_of(
                "neu-p1", db_path=self.db, network_scope=self.ns_personal
            )
        self.assertEqual(hidden, [])
        self.assertEqual([row["synapse_id"] for row in visible], [synapse_id])

    def test_migrate_network_groups_only_scope_and_resumes_with_cursor(self) -> None:
        for suffix in ("1", "2"):
            node_id = f"dept-node-{suffix}"
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=node_id,
                title=node_id,
                metadata={"episode_id": "ep-dept"},
                owner_scope_id=self.dept.scope_id,
                visibility_scope_id=self.dept.scope_id,
                db_path=self.db,
            )
        store.upsert_node(
            "personal-node",
            layer="hot",
            status="active",
            content_hash_value="personal-node",
            title="personal-node",
            metadata={"episode_id": "ep-personal"},
            owner_scope_id=self.personal.scope_id,
            visibility_scope_id=self.personal.scope_id,
            db_path=self.db,
        )
        connection = sqlite3.connect(self.db)
        try:
            first = network_build.migrate_network(
                connection,
                self.ns_dept,
                limit=1,
                context=self.ctx,
            )
            self.assertTrue(first["truncated"])
            self.assertTrue(first["next_cursor"])
            second = network_build.migrate_network(
                connection,
                self.ns_dept,
                cursor=first["next_cursor"],
                limit=10,
                context=self.ctx,
            )
        finally:
            connection.close()
        self.assertEqual(first["nodes"], 1)
        self.assertEqual(second["nodes"], 1)
        with store.connect(self.db) as check:
            neurons = check.execute(
                "SELECT neuron_id, scope_id, network_id FROM neurons"
            ).fetchall()
        self.assertEqual({row[0] for row in neurons}, {f"{self.dept.scope_id}:ep-dept"})
        self.assertTrue(all(row[1] == self.dept.scope_id for row in neurons))
        self.assertTrue(all(row[2] == self.ns_dept.network_id for row in neurons))

    def test_migrate_network_degrades_duplicate_scope_prefix_neuron(self) -> None:
        store.upsert_node(
            "dup-node",
            layer="hot",
            status="active",
            content_hash_value="dup-node",
            title="dup-node",
            metadata={"episode_id": f"{self.personal.scope_id}:ep_1"},
            owner_scope_id=self.personal.scope_id,
            visibility_scope_id=self.personal.scope_id,
            db_path=self.db,
        )
        store.upsert_node(
            "healthy-node",
            layer="hot",
            status="active",
            content_hash_value="healthy-node",
            title="healthy-node",
            metadata={"episode_id": "ep_ok"},
            owner_scope_id=self.personal.scope_id,
            visibility_scope_id=self.personal.scope_id,
            db_path=self.db,
        )
        connection = sqlite3.connect(self.db)
        try:
            result = network_build.migrate_network(
                connection,
                self.ns_personal,
                limit=10,
                apply=True,
                context=self.ctx,
            )
        finally:
            connection.close()
        self.assertEqual(result["nodes"], 2)
        self.assertEqual(result["solo"], 1)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["next_cursor"], "")
        with store.connect(self.db) as check:
            neurons = dict(
                check.execute("SELECT neuron_id, scope_id FROM neurons").fetchall()
            )
        self.assertIn("solo:dup-node", neurons)
        self.assertIn(f"{self.personal.scope_id}:ep_ok", neurons)
        self.assertTrue(
            all(scope == self.ns_personal.scope_id for scope in neurons.values())
        )
        self.assertFalse(
            any(
                neuron.startswith(f"{self.personal.scope_id}:{self.personal.scope_id}:")
                for neuron in neurons
            )
        )

    def test_migrate_network_bad_node_does_not_block_cursor(self) -> None:
        for node_id, episode in (
            ("a-bad", f"{self.personal.scope_id}:ep_1"),
            ("b-ok", "ep_2"),
        ):
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=node_id,
                title=node_id,
                metadata={"episode_id": episode},
                owner_scope_id=self.personal.scope_id,
                visibility_scope_id=self.personal.scope_id,
                db_path=self.db,
            )
        connection = sqlite3.connect(self.db)
        try:
            first = network_build.migrate_network(
                connection, self.ns_personal, limit=1, apply=True, context=self.ctx
            )
            self.assertTrue(first["truncated"])
            self.assertEqual(first["next_cursor"], "a-bad")
            self.assertEqual(first["skipped"][0]["node_id"], "a-bad")
            second = network_build.migrate_network(
                connection,
                self.ns_personal,
                cursor=first["next_cursor"],
                limit=1,
                apply=True,
                context=self.ctx,
            )
        finally:
            connection.close()
        self.assertEqual(second["nodes"], 1)
        self.assertEqual(second["skipped"], [])
        with store.connect(self.db) as check:
            neurons = dict(
                check.execute("SELECT neuron_id, scope_id FROM neurons").fetchall()
            )
        self.assertIn("solo:a-bad", neurons)
        self.assertIn(f"{self.personal.scope_id}:ep_2", neurons)
        self.assertTrue(
            all(scope == self.ns_personal.scope_id for scope in neurons.values())
        )

    def test_migrate_groups_rejects_prefixed_episode_and_uses_network_scope(
        self,
    ) -> None:
        nodes = [
            {
                "node_id": "bad",
                "title": "bad",
                "layer": "hot",
                "metadata": {"episode_id": f"{self.dept.scope_id}:ep_1"},
                "owner_scope_id": self.dept.scope_id,
            },
            {
                "node_id": "good",
                "title": "good",
                "layer": "hot",
                "metadata": {"episode_id": "ep_2"},
                "owner_scope_id": self.dept.scope_id,
            },
        ]
        skipped: list[dict[str, str]] = []
        groups = network_build._migrate_groups_for_scope(
            nodes, self.dept.scope_id, skipped=skipped
        )
        self.assertEqual(set(groups), {"solo:bad", f"{self.dept.scope_id}:ep_2"})
        self.assertEqual(skipped, [{"node_id": "bad", "reason": "prefixed_episode_id"}])
        groups["solo:bad"][0]["owner_scope_id"] = self.personal.scope_id
        with store.connect(self.db) as connection:
            network_build._migrate_apply_connection(
                connection,
                self.ns_dept,
                groups,
                now=datetime.now(),
                context=self.ctx,
            )
            rows = dict(
                connection.execute("SELECT neuron_id, scope_id FROM neurons").fetchall()
            )
        self.assertTrue(all(scope == self.ns_dept.scope_id for scope in rows.values()))

    def test_attractor_replay_strength_and_buffer_are_network_scoped(self) -> None:
        self._seed(self.dept, self.ns_dept, "d1")
        self._seed(self.dept, self.ns_dept, "d2")
        self._seed(self.personal, self.ns_personal, "p1")
        self._seed(self.personal, self.ns_personal, "p2")
        for left, right, ns, scope in (
            ("neu-d1", "neu-d2", self.ns_dept, self.dept),
            ("neu-p1", "neu-p2", self.ns_personal, self.personal),
        ):
            network.upsert_synapse(
                {
                    "from_neuron": left,
                    "to_neuron": right,
                    "weight": 0.9,
                    "network_id": ns.network_id,
                    "scope_id": scope.scope_id,
                },
                db_path=self.db,
            )
        result = attractor.activate(
            {"neu-d1": 1.0},
            db_path=self.db,
            network_scope=self.ns_dept,
            context=self.ctx,
        )
        activated = {row["neuron_id"] for row in result["activated"]}
        self.assertIn("neu-d1", activated)
        self.assertNotIn("neu-p1", activated)
        self.assertNotIn("neu-p2", activated)

        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO replay_runs (run_id, kind, started_at, network_id, "
                "scope_id, metadata) VALUES ('r1', 'daily', ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(),
                    self.ns_dept.network_id,
                    self.dept.scope_id,
                    '{"calls": 5}',
                ),
            )
            connection.execute(
                "INSERT INTO replay_runs (run_id, kind, started_at, network_id, "
                "scope_id, metadata) VALUES ('r2', 'daily', ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(),
                    self.ns_personal.network_id,
                    self.personal.scope_id,
                    '{"calls": 3}',
                ),
            )
        self.assertEqual(replay.calls_today(self.db, network_scope=self.ns_dept), 5)
        self.assertEqual(replay.calls_today(self.db, network_scope=self.ns_personal), 3)
        seeds = replay.sample_seeds(
            db_path=self.db, network_scope=self.ns_personal, context=self.ctx
        )
        self.assertEqual({row["neuron_id"] for row in seeds}, {"neu-p1", "neu-p2"})

        start = datetime(2026, 1, 1)
        earlier = start - timedelta(days=1)
        strength.apply_decay(
            now=earlier,
            db_path=self.db,
            context=self.ctx,
            network_scope=self.ns_dept,
        )
        strength.apply_decay(
            now=earlier,
            db_path=self.db,
            context=self.ctx,
            network_scope=self.ns_personal,
        )
        dec = strength.apply_decay(
            now=start + timedelta(days=200),
            db_path=self.db,
            context=self.ctx,
            network_scope=self.ns_dept,
        )
        self.assertEqual(dec["synapse_rows"], 1)
        with store.connect(self.db) as connection:
            weights = {
                row[0]: float(row[1])
                for row in connection.execute(
                    "SELECT from_neuron, weight FROM synapses"
                ).fetchall()
            }
        self.assertLess(weights["neu-d1"], 0.5)
        self.assertAlmostEqual(weights["neu-p1"], 0.9)

        now = datetime.now()
        buffer.writeback(
            [{"neuron_id": "neu-d1", "activation": 0.8}],
            now=now,
            db_path=self.db,
            context=self.ctx,
            network_scope=self.ns_dept,
        )
        buffer.writeback(
            [{"neuron_id": "neu-p1", "activation": 0.7}],
            now=now,
            db_path=self.db,
            context=self.ctx,
            network_scope=self.ns_personal,
        )
        self.assertEqual(
            buffer.read(now=now, db_path=self.db, network_scope=self.ns_dept),
            {"neu-d1": 0.8},
        )
        self.assertEqual(
            buffer.read(now=now, db_path=self.db, network_scope=self.ns_personal),
            {"neu-p1": 0.7},
        )

    def test_build_synapse_candidates_reports_cursor(self) -> None:
        groups = {
            "a": [{"node_id": "m1", "title": "one", "metadata": {}, "created_at": ""}],
            "b": [{"node_id": "m2", "title": "two", "metadata": {}, "created_at": ""}],
            "c": [
                {"node_id": "m3", "title": "three", "metadata": {}, "created_at": ""}
            ],
        }

        async def run() -> dict[str, Any]:
            with (
                mock.patch.object(network_build, "_group_nodes", return_value=groups),
                mock.patch.object(
                    network, "verify_embedder_tag", return_value=("tag", True)
                ),
                mock.patch.object(
                    network_build,
                    "group_centroids",
                    return_value=({}, 0),
                ),
                mock.patch.object(
                    network_build, "_stored_centroids", return_value=({}, 0)
                ),
            ):
                with mock.patch.object(
                    network_build,
                    "candidate_pairs",
                    return_value={"pairs": [], "budget_exhausted": False},
                ):
                    return await network_build.build_synapse_candidates(
                        db_path=self.db,
                        network_scope=self.ns_dept,
                        limit=1,
                        context=self.ctx,
                    )

        result = asyncio.run(run())
        self.assertTrue(result["truncated"])
        self.assertEqual(result["remaining"], 2)
        self.assertEqual(result["next_cursor"], "a")

    def test_migrate_network_preserves_legacy_neuron_ids_with_group_scope_override(
        self,
    ) -> None:
        from agent_gateway.services.memory import store as memory_store

        memory_store.upsert_node(
            "n1",
            layer="hot",
            status="active",
            metadata={"episode_id": "ep_legacy_1"},
            owner_scope_id=self.personal.scope_id,
            visibility_scope_id=self.personal.scope_id,
            db_path=self.db,
        )
        result = network_build.migrate_network(
            db_path=self.db,
            network_scope=self.ns_personal,
            apply=True,
            context=self.ctx,
            group_scope_id="",
        )
        self.assertEqual(result["neurons"], 1)
        with memory_store.connect(self.db, readonly=True) as conn:
            ids = [str(row[0]) for row in conn.execute("SELECT neuron_id FROM neurons")]
            scopes = [
                str(row[0]) for row in conn.execute("SELECT scope_id FROM neurons")
            ]
        self.assertEqual(ids, ["ep_legacy_1"])
        self.assertEqual(scopes, [self.personal.scope_id])

    def test_reconcile_network_aborts_when_synapse_loss_exceeds_guard(self) -> None:
        from agent_gateway.services.memory import store as memory_store

        with memory_store.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO neurons (neuron_id, scope_id, network_id, created_at, updated_at) "
                "VALUES ('n_ok', ?, ?, '2026-01-01T00:00:00', '2026-01-01T00:00:00')",
                (self.personal.scope_id, self.ns_personal.network_id),
            )
            for idx in range(60):
                conn.execute(
                    "INSERT INTO synapses (from_neuron, to_neuron, status, scope_id, network_id, "
                    "created_at, updated_at) VALUES (?, ?, 'active', ?, ?, "
                    "'2026-01-01T00:00:00', '2026-01-01T00:00:00')",
                    (
                        "n_ok" if idx == 0 else "n_gone",
                        f"n_missing_{idx}",
                        self.personal.scope_id,
                        self.ns_personal.network_id,
                    ),
                )
        result = network_build.reconcile_network(self.db, context=self.ctx)
        self.assertEqual(result.get("aborted"), "dangling_guard")
        with memory_store.connect(self.db, readonly=True) as conn:
            self.assertEqual(
                int(conn.execute("SELECT count(*) FROM synapses").fetchone()[0]), 60
            )


if __name__ == "__main__":
    unittest.main()
