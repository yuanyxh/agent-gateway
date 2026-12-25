"""Stage 2 layered memory, runtime cache and retrieval brute-force tests."""

from __future__ import annotations

import contextlib
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import numpy as np

from agent_gateway.core import embedder, prompt_loader
from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
from agent_gateway.core.scope import (
    bind_identity,
    current_scope_ref,
    scope_filter_for,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import hot, network, store
from agent_gateway.services.quality.store import QualityStore
from agent_gateway.services.retrieval.arms.lexical import LexicalMemoryArm
from agent_gateway.services.retrieval.types import Query


def _identity(tenant: str, user: str) -> tuple[Principal, ScopeRef, ScopeFilter]:
    principal = Principal.local(tenant, user)
    ref = ScopeRef.personal(tenant, user)
    filt = ScopeFilter(tenant, (ref.scope_id,), ref.scope_id)
    return principal, ref, filt


class Stage2BruteforceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db = str(self.base / "memory_graph.sqlite")
        self.ctx = TenantContext("acme", "alice", str(self.base))
        self.identities = {
            user: _identity("acme", user) for user in ("alice", "bob", "carol")
        }

    def _node(self, node_id: str, scope: ScopeRef, text: str = "") -> None:
        store.upsert_node(
            node_id,
            layer="hot",
            status="active",
            content_hash_value=node_id,
            title=node_id,
            metadata={"fact": f"needle {text or node_id}"},
            owner_scope_id=scope.scope_id,
            visibility_scope_id=scope.scope_id,
            db_path=self.db,
        )

    def test_random_cross_scope_supersede_never_changes_status(self) -> None:
        rng = random.Random(20261225)
        scopes = [self.identities[user][1] for user in self.identities]
        nodes: list[tuple[str, ScopeRef]] = []
        for index in range(36):
            scope = scopes[index % len(scopes)]
            node_id = f"node-{index}"
            self._node(node_id, scope)
            nodes.append((node_id, scope))
        with bind_tenant_context(self.ctx):
            for _ in range(120):
                (left_id, left_scope), (right_id, right_scope) = rng.sample(nodes, 2)
                if left_scope.scope_id == right_scope.scope_id:
                    continue
                with bind_identity(
                    None, left_scope, _scope_filter(self.ctx, left_scope)
                ):
                    hot._supersede_older(
                        left_id, right_id, db_path=self.db, context=self.ctx
                    )
        for node_id, _ in nodes:
            node = store.get_node(node_id, db_path=self.db)
            assert node is not None
            self.assertEqual(node["status"], "active", node_id)

    def test_concurrent_network_and_consolidation_writes_stay_in_scope(self) -> None:
        networks = {}
        for user in self.identities:
            _, ref, _ = self.identities[user]
            networks[user] = network.NetworkScope.for_scope(
                "acme", ref.scope_id, kind="personal"
            )

        def worker(user: str, index: int) -> None:
            _, ref, filt = self.identities[user]
            scope = networks[user]
            node_id = f"{user}-n-{index}"
            neuron_id = f"{user}-neu-{index}"
            with bind_identity(None, ref, filt):
                self._node(node_id, ref)
                network.upsert_neuron(
                    {
                        "neuron_id": neuron_id,
                        "title": neuron_id,
                        "scope_id": ref.scope_id,
                        "network_id": scope.network_id,
                    },
                    db_path=self.db,
                )
                network.upsert_member(neuron_id, node_id, db_path=self.db)
                network.upsert_activation(
                    node_id,
                    {
                        "strength": 0.5,
                        "network_id": scope.network_id,
                        "scope_id": ref.scope_id,
                    },
                    db_path=self.db,
                )

        jobs = [(user, index) for user in self.identities for index in range(8)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda job: worker(*job), jobs))

        cross_rejected = 0
        for user, scope in networks.items():
            _, ref, _ = self.identities[user]
            others = [item for key, item in networks.items() if key != user]
            own = network.list_neurons(db_path=self.db, network_scope=scope)
            self.assertEqual(len(own), 8, user)
            with store.connect(self.db) as connection:
                own_scopes = {
                    row[0]
                    for row in connection.execute(
                        "SELECT scope_id FROM neurons WHERE network_id=?",
                        (scope.network_id,),
                    ).fetchall()
                }
            self.assertEqual(own_scopes, {ref.scope_id})
            for index in range(8):
                other = others[index % len(others)]
                other_user = next(
                    key for key, item in networks.items() if item is other
                )
                if not network.upsert_synapse(
                    {
                        "from_neuron": f"{user}-neu-{index}",
                        "to_neuron": f"{other_user}-neu-{index}",
                        "weight": 0.9,
                    },
                    db_path=self.db,
                ):
                    cross_rejected += 1
        self.assertEqual(cross_rejected, len(jobs))
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT scope_id, network_id, COUNT(*) FROM neurons "
                "GROUP BY scope_id, network_id"
            ).fetchall()
            nodes = connection.execute(
                "SELECT owner_scope_id, COUNT(*) FROM memory_nodes "
                "GROUP BY owner_scope_id"
            ).fetchall()
        self.assertEqual(len(rows), len(networks))
        self.assertTrue(all(row[1].startswith("net:") for row in rows))
        self.assertEqual(
            {row[0]: row[1] for row in nodes},
            {self.identities[user][1].scope_id: 8 for user in self.identities},
        )

    def test_concurrent_embed_query_cache_isolated_per_scope(self) -> None:
        class ScopeEmbedder:
            def embed(self, encoded: list[str]) -> list[np.ndarray]:
                ref = current_scope_ref()
                value = float(abs(hash(ref.scope_id if ref else "")) % 1000)
                return [np.array([value], dtype=np.float32) for _ in encoded]

        layout = cast(
            Any,
            SimpleNamespace(
                embedder_model="brute",
                fastembed_cache_dir=str(self.base / "fastembed"),
                embedder_dims=1,
                embedder_spec=SimpleNamespace(encode_query=lambda text: text),
                embedder_idle_unload_seconds=0,
            ),
        )
        embedder._query_caches.clear()
        self.addCleanup(embedder._query_caches.clear)

        def run(user: str) -> float:
            principal, ref, filt = self.identities[user]
            with bind_tenant_context(self.ctx), bind_identity(principal, ref, filt):
                vec = embedder.embed_query("needle same text", layout)
                assert vec is not None
                return float(vec[0])

        with (
            mock.patch.object(
                embedder,
                "embedder_session",
                side_effect=lambda _layout: contextlib.nullcontext(ScopeEmbedder()),
            ),
            ThreadPoolExecutor(max_workers=6) as pool,
        ):
            results = list(
                pool.map(run, ["alice", "bob", "carol", "alice", "bob", "carol"])
            )
        values = dict(zip(("alice", "bob", "carol"), results[:3]))
        self.assertEqual(len(set(values.values())), 3)
        for index, user in enumerate(["alice", "bob", "carol"], start=3):
            self.assertEqual(results[index], values[user])
        self.assertEqual(
            set(embedder._query_caches),
            {
                (
                    embedder._layout_key(layout),
                    "acme",
                    self.identities[user][1].scope_id,
                )
                for user in self.identities
            },
        )

    def test_prompt_cache_isolated_across_scopes_under_concurrency(self) -> None:
        prompt_loader.clear_cache()
        self.addCleanup(prompt_loader.clear_cache)
        prompt_dir = self.base / "scoped-prompts"
        prompt_dir.mkdir()
        files = {}
        for user in ("alice", "bob"):
            path = prompt_dir / f"{user}.md"
            path.write_text(
                f"---\nname: aggregate\nplaceholders: []\njson_keys: []\n---\n{user}-only\n",
                encoding="utf-8",
            )
            files[user] = path

        def candidates(feature: str, context: Any = None) -> list[tuple[Path, None]]:
            ref = current_scope_ref()
            for user in ("alice", "bob"):
                if (
                    ref is not None
                    and ref.scope_id == self.identities[user][1].scope_id
                ):
                    return [(files[user], None)]
            return [(files["alice"], None)]

        with (
            mock.patch.object(
                prompt_loader, "_candidate_paths", side_effect=candidates
            ),
            bind_tenant_context(self.ctx),
        ):

            def run(index: int) -> tuple[str, str]:
                user = ("alice", "bob")[index % 2]
                principal, ref, filt = self.identities[user]
                with bind_identity(principal, ref, filt):
                    tpl = prompt_loader.template("aggregate", context=self.ctx)
                    return user, tpl.text

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(run, range(8)))
        for user, text in results:
            self.assertIn(f"{user}-only", text)
        self.assertEqual(len(prompt_loader._cache), 2)

    def test_random_retrieval_modes_never_leak_foreign_scope(self) -> None:
        rng = random.Random(20261225)
        principals: dict[str, Principal] = {}
        readable: dict[str, set[str]] = {}
        alice_public = "tenant_public:acme"
        bob_other_tenant = "tenant_public:globex"
        scopes = [
            self.identities["alice"][1],
            self.identities["bob"][1],
            ScopeRef("acme", alice_public, "alice"),
            ScopeRef("globex", bob_other_tenant, "carol"),
        ]
        principal = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(
                self.identities["alice"][1].scope_id,
                alice_public,
                "tenant:acme",
            ),
            active_scope_id=self.identities["alice"][1].scope_id,
            mode="jwt",
        )
        principals["alice"] = principal
        readable["alice"] = set(principal.readable_scope_ids)
        nodes: dict[str, ScopeRef] = {}
        for index in range(48):
            scope = scopes[index % len(scopes)]
            node_id = f"bf-{index}"
            self._node(node_id, scope, f"term{index % 5}")
            nodes[node_id] = scope

        with bind_tenant_context(self.ctx):
            for iteration in range(24):
                term = f"term{rng.randrange(5)}"
                mode = ("personal", "authorized", "global")[iteration % 3]
                with (
                    store.connect(self.db) as conn,
                    bind_identity(
                        principal,
                        self.identities["alice"][1],
                        scope_filter_for(principal, mode, conn),
                    ),
                ):
                    filt = scope_filter_for(principal, mode, conn)
                    arm = LexicalMemoryArm(
                        db_path=self.db,
                        layers=("hot",),
                        context=self.ctx,
                        scope_filter=filt,
                    )
                    query = Query(text=term, root_text=term)
                    first = arm.retrieve(query, 7)
                    second = arm.retrieve(query, 7)
                expected = {
                    node_id
                    for node_id, scope in nodes.items()
                    if scope.scope_id in readable["alice"]
                    and (
                        mode != "personal"
                        or scope.scope_id == self.identities["alice"][1].scope_id
                    )
                    and (mode != "global" or scope.scope_id == alice_public)
                }
                self.assertEqual(
                    [item.id for item in first.items],
                    [item.id for item in second.items],
                )
                self.assertLessEqual(len(first.items), 7)
                for item in first.items:
                    self.assertIn(item.id, expected)
                    self.assertNotEqual(nodes[item.id].tenant_id, "globex")

    def test_concurrent_quality_stats_stay_user_scoped(self) -> None:
        db = str(self.base / "quality.sqlite")
        quality = QualityStore(db)
        self.addCleanup(quality.close)
        event = {
            "trace_id": "t",
            "ok": True,
            "engine": "llm",
            "score": 75.0,
            "elapsed_ms": 3,
        }
        with bind_tenant_context(self.ctx):

            def worker(user: str) -> None:
                principal, ref, filt = self.identities[user]
                with bind_tenant_context(self.ctx), bind_identity(principal, ref, filt):
                    for _ in range(5):
                        quality.record_event(event, profile="default")

            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(worker, ["alice", "bob", "carol"]))
            counts = {}
            for user in self.identities:
                _, _, filt = self.identities[user]
                counts[user] = quality.stats(days=7, scope_filter=filt)["total"]
        self.assertEqual(counts, {"alice": 5, "bob": 5, "carol": 5})


def _scope_filter(ctx: TenantContext, ref: ScopeRef) -> ScopeFilter:
    return ScopeFilter(ctx.tenant_id, (ref.scope_id,), ref.scope_id)


if __name__ == "__main__":
    unittest.main()
