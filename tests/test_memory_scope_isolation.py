"""Stage 1 memory data-plane scope isolation tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.scope import bind_identity
from agent_gateway.services.memory import (
    archive,
    hot,
    lifecycle,
    projection,
    snapshot,
    store,
)
from agent_gateway.services.memory.service import MemoryService
from agent_gateway.services.memory.sync_store import SyncStore


def _scope(tenant: str, user: str) -> tuple[ScopeRef, ScopeFilter, Principal]:
    principal = Principal.local(tenant, user)
    ref = ScopeRef.personal(tenant, user)
    filt = ScopeFilter(tenant, (ref.scope_id,), ref.scope_id)
    return ref, filt, principal


class MemoryScopeIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "graph.sqlite")
        self.alice, self.fa, self.pa = _scope("acme", "alice")
        self.bob, self.fb, self.pb = _scope("acme", "bob")

    def test_nodes_and_edges_are_scope_filtered(self) -> None:
        with store.connect(self.db) as conn:
            store.upsert_node(
                "n-a",
                layer="hot",
                status="active",
                metadata={"fact": "alice secret"},
                db_path=self.db,
            )
            conn.execute(
                "UPDATE memory_nodes SET owner_scope_id=?, visibility_scope_id=? "
                "WHERE node_id='n-a'",
                (self.alice.scope_id, self.alice.scope_id),
            )
        self.assertIsNotNone(
            store.get_node("n-a", db_path=self.db, scope_filter=self.fa)
        )
        self.assertIsNone(store.get_node("n-a", db_path=self.db, scope_filter=self.fb))
        self.assertEqual(
            [
                n["node_id"]
                for n in store.list_nodes(db_path=self.db, scope_filter=self.fb)
            ],
            [],
        )

    def test_hot_metadata_uses_bound_scope(self) -> None:
        with bind_identity(self.pa, self.alice, self.fa):
            meta_a = hot._build_metadata({"content": "a"}, "2026-12-25T00:00:00")
        with bind_identity(self.pb, self.bob, self.fb):
            meta_b = hot._build_metadata({"content": "b"}, "2026-12-25T00:00:00")
        self.assertEqual(meta_a["owner_scope_id"], self.alice.scope_id)
        self.assertEqual(meta_b["owner_scope_id"], self.bob.scope_id)

    def test_lifecycle_and_archive_respect_scope(self) -> None:
        with mock.patch(
            "agent_gateway.services.memory.lifecycle.store.connect"
        ) as conn:
            conn.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = []
            conn.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
            lifecycle.classify_tiers(db_path=self.db, scope_filter=self.fb)
        self.assertFalse(
            archive._scope_visible(
                {"metadata": {"scope_id": self.alice.scope_id}}, self.fb
            )
        )
        self.assertTrue(
            archive._scope_visible(
                {"metadata": {"scope_id": self.alice.scope_id}}, self.fa
            )
        )

    def test_sync_store_orphans_scoped(self) -> None:
        from agent_gateway.core.tenant import TenantContext

        sync = SyncStore(TenantContext("acme", "alice", self._tmp.name))
        with bind_identity(self.pa, self.alice, self.fa):
            sync.upsert_orphan("hot", "src-a", status="pending", rounds=1, scan_id="s1")
        with bind_identity(self.pb, self.bob, self.fb):
            self.assertEqual(sync.list_orphans(), [])
            sync.upsert_orphan("hot", "src-a", status="pending", rounds=1, scan_id="s2")
            rows = sync.list_orphans()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scope_id"], self.bob.scope_id)

    def test_sync_store_tombstones_scoped(self) -> None:
        alice_sync = SyncStore(TenantContext("acme", "alice", self._tmp.name))
        bob_sync = SyncStore(TenantContext("acme", "bob", self._tmp.name))
        with bind_identity(self.pa, self.alice, self.fa):
            alice_sync.record_tombstone("hot", "src-a")
            self.assertEqual(
                [row["source_id"] for row in alice_sync.list_tombstones()], ["src-a"]
            )
        with bind_identity(self.pb, self.bob, self.fb):
            self.assertEqual(bob_sync.list_tombstones(), [])
            bob_sync.record_tombstone("hot", "src-a")
            self.assertEqual(len(bob_sync.list_tombstones()), 1)
        with bind_identity(self.pa, self.alice, self.fa):
            self.assertEqual(len(alice_sync.list_tombstones()), 1)

    def test_sync_store_does_not_claim_legacy_rows_under_jwt(self) -> None:
        sync = SyncStore(TenantContext("acme", "alice", self._tmp.name))
        sync.enqueue_intent("hot", "src-legacy", "upsert", 1, "digest")
        with sync._connection() as connection:
            connection.execute(
                "UPDATE memory_projection_outbox SET scope_id='' WHERE source_id=?",
                ("src-legacy",),
            )
            connection.commit()
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        with bind_identity(jwt, self.alice, self.fa):
            self.assertEqual(sync.claim(10, owner="jwt-worker"), [])

    def test_snapshot_export_only_target_scope(self) -> None:
        from agent_gateway.core.tenant import TenantContext

        root = Path(self._tmp.name)
        cold_dir = root / "cold"
        hot_dir = root / "hot"
        target = root / "snap"
        for path in (cold_dir, hot_dir):
            path.mkdir(exist_ok=True)
        manifest = snapshot.export_snapshot(
            str(target),
            cold_path=str(cold_dir),
            hot_path=str(hot_dir),
            context=TenantContext("acme", "alice", str(root)),
            scope_filter=self.fa,
        )
        self.assertEqual(manifest["tenant_id"], "acme")
        self.assertEqual(manifest["scope_ids"], [self.alice.scope_id])

    def test_service_memory_get_cross_scope_returns_not_found(self) -> None:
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
                result = asyncio.run(service.tool_memory_get({"node_id": "m-a"}))
        self.assertFalse(result["found"])
        self.assertEqual(result["error"], "not_found")

    def test_projection_drain_restores_job_scope(self) -> None:
        from agent_gateway.core.scope import current_scope_filter
        from agent_gateway.core.tenant import current_tenant_context

        captured: dict[str, Any] = {}
        bob_scope_id = self.bob.scope_id

        class _Store:
            def claim(self, limit: int, *, lease_s: float, owner: str) -> list[Any]:
                return [
                    {
                        "job_id": 1,
                        "scope_id": bob_scope_id,
                        "tenant_id": "acme",
                        "user_id": "bob",
                        "layer": "hot",
                        "source_id": "src",
                        "operation": "upsert",
                        "generation": 1,
                    }
                ]

            def renew(self, job_id: int, owner: str, *, lease_s: float) -> bool:
                return True

            def queue_stats(self) -> dict[str, int]:
                return {"remaining": 0, "quarantined": 0}

        def _fake_process(
            job: Any,
            scope: TenantContext,
            store_obj: Any,
            owner: str,
            connection: Any,
            payload_provider: Any,
            db_path: str | None,
            lease_s: float,
        ) -> str:
            captured["filter"] = current_scope_filter()
            captured["context"] = current_tenant_context()
            return "succeeded"

        with (
            mock.patch.object(
                projection,
                "_LeaseHeartbeat",
                lambda *args, **kwargs: contextlib.nullcontext(),
            ),
            mock.patch.object(projection, "_process_job", side_effect=_fake_process),
        ):
            result = projection.drain_queue(
                TenantContext("acme", "alice", self._tmp.name),
                sync_store=cast(Any, _Store()),
                db_path=self.db,
            )
        self.assertEqual(result["succeeded"], 1)
        bound_filter = captured["filter"]
        self.assertIsNotNone(bound_filter)
        self.assertEqual(bound_filter.active_scope_id, self.bob.scope_id)
        self.assertEqual(bound_filter.readable_scope_ids, (self.bob.scope_id,))
        bound_context = captured["context"]
        self.assertIsNotNone(bound_context)
        self.assertEqual(bound_context.user_id, "bob")

    def test_snapshot_restore_rejects_unreadable_scope_manifest(self) -> None:
        from agent_gateway.services.memory.snapshot import SnapshotError

        root = Path(self._tmp.name)
        cold_dir = root / "cold"
        hot_dir = root / "hot"
        target = root / "snap"
        for path in (cold_dir, hot_dir):
            path.mkdir(exist_ok=True)
        snapshot.export_snapshot(
            str(target),
            cold_path=str(cold_dir),
            hot_path=str(hot_dir),
            context=TenantContext("acme", "alice", str(root)),
            scope_filter=self.fa,
        )
        manifest_files = [
            path
            for path in target.rglob("*.json")
            if "scope_ids" in json.loads(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(len(manifest_files), 1)
        manifest_path = manifest_files[0]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["scope_ids"] = [self.bob.scope_id]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with bind_identity(self.pa, self.alice, self.fa):
            with self.assertRaises(SnapshotError):
                snapshot.validate_snapshot(
                    str(target), context=TenantContext("acme", "alice", str(root))
                )


if __name__ == "__main__":
    unittest.main()
