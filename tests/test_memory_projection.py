"""Tests for pure projection mapping, transactional apply, queue drain and scans."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import link, projection, store
from agent_gateway.services.memory.sync_store import SyncStore


def _context(
    root: Path, tenant_id: str = "local", user_id: str = "u1"
) -> TenantContext:
    return TenantContext(tenant_id, user_id, str(root))


def _hot_payload(memory_id: str, content: str = "fact", **meta: Any) -> dict[str, Any]:
    return {
        "id": memory_id,
        "memory": content,
        "metadata": {"status": "active", **meta},
        "created_at": "2026-01-01T00:00:00",
    }


def _cold_payload(
    point_id: str, content: str = "cold fact", source_file: str = "doc.md"
) -> dict[str, Any]:
    return {
        "id": point_id,
        "content": content,
        "source_file": source_file,
        "created_at": "2026-01-01T00:00:00",
        "metadata": {"importance": 7},
    }


class ProjectionMappingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = _context(self.root)

    def test_hot_mapping_is_pure_and_deterministic(self) -> None:
        payload = _hot_payload(
            "m1",
            "fact\nContext: why",
            project="p",
            tags=["a"],
            custom="keep",
            supersedes=["m0"],
        )
        first = projection.project_payload(self.ctx, "hot", payload, generation=5)
        second = projection.project_payload(self.ctx, "hot", payload, generation=5)

        self.assertEqual(first.node_id, "m1")
        self.assertEqual(first.title, "fact")
        self.assertEqual(first.metadata["context"], "why")
        self.assertEqual(first.metadata["project"], "p")
        self.assertEqual(first.metadata["custom"], "keep")
        self.assertEqual(first.digest, second.digest)
        self.assertEqual(first.generation, 5)
        self.assertEqual(first.tenant_id, "local")
        self.assertEqual(
            {(edge.from_id, edge.to_id, edge.type) for edge in first.edges},
            {("m1", "m0", "supersedes")},
        )
        self.assertFalse(Path(self.root / "memory_graph.sqlite").exists())

    def test_status_projection_carries_supersede_edge(self) -> None:
        record = projection.project_status(
            self.ctx, "hot", "m1", "superseded", superseded_by="m2", generation=9
        )
        self.assertTrue(record.partial)
        self.assertEqual(record.status, "superseded")
        self.assertEqual(record.edges[0].from_id, "m2")
        self.assertEqual(record.edges[0].to_id, "m1")
        self.assertEqual(record.metadata["superseded_by"], "m2")

    def test_cold_mapping_uses_stable_node_id(self) -> None:
        payload = _cold_payload("p1", "body", "a.md")
        record = projection.project_payload(self.ctx, "cold", payload, generation=1)
        self.assertEqual(record.layer, "cold")
        self.assertEqual(record.metadata["point_id"], "p1")
        self.assertTrue(record.node_id.startswith("cold:"))
        self.assertEqual(record.status, "active")

    def test_unscoped_cold_payload_keeps_legacy_node_id(self) -> None:
        payload = _cold_payload("p1", "body", "a.md")
        record = projection.project_payload(self.ctx, "cold", payload, generation=1)
        body_hash = store.content_hash("body")
        self.assertEqual(record.node_id, store.cold_node_id("a.md", body_hash))
        self.assertEqual(record.owner_scope_id, "personal:u1")
        self.assertEqual(record.visibility_scope_id, "personal:u1")
        scoped = _cold_payload("p2", "body", "a.md")
        scoped["metadata"]["scope_id"] = "personal:u1"
        scoped_record = projection.project_payload(
            self.ctx, "cold", scoped, generation=2
        )
        self.assertEqual(
            scoped_record.node_id,
            store.cold_node_id("a.md", body_hash, "personal:u1"),
        )

    def test_missing_importance_source_is_derived_from_score(self) -> None:
        hot = projection.project_payload(
            self.ctx, "hot", _hot_payload("h9", "fact", importance=8), generation=1
        )
        self.assertEqual(hot.metadata["importance_source"], "scored")
        unscored = projection.project_payload(
            self.ctx, "hot", _hot_payload("h5", "fact", importance=5), generation=2
        )
        self.assertEqual(unscored.metadata["importance_source"], "default")
        cold = projection.project_payload(
            self.ctx, "cold", _cold_payload("c9", "fact"), generation=3
        )
        self.assertEqual(cold.metadata["importance_source"], "scored")

    def test_explicit_default_source_cannot_hide_non_default_score(self) -> None:
        record = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("h7", "fact", importance=7, importance_source="default"),
            generation=4,
        )
        self.assertEqual(record.metadata["importance_source"], "scored")

    def test_cold_projection_keeps_protected_flag(self) -> None:
        payload = _cold_payload("p1", "body", "a.md")
        payload["protected"] = True
        record = projection.project_payload(self.ctx, "cold", payload, generation=1)
        self.assertTrue(record.metadata["protected"])
        default_record = projection.project_payload(
            self.ctx, "cold", _cold_payload("p2", "body", "a.md"), generation=2
        )
        self.assertFalse(default_record.metadata["protected"])


class ApplyProjectionTest(unittest.TestCase):
    def test_status_projection_persists_and_clears_superseded_by(self) -> None:
        store.upsert_node(
            "m1",
            layer="hot",
            status="active",
            metadata={"status": "active", "fact": "old"},
            db_path=self.db,
        )
        superseded = projection.project_status(
            self.ctx, "hot", "m1", "superseded", superseded_by="m2", generation=2
        )
        projection.apply_record(self.ctx, superseded, db_path=self.db)
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["status"], "superseded")
        self.assertEqual(node["metadata"]["superseded_by"], "m2")
        self.assertEqual(node["metadata"]["fact"], "old")
        restored = projection.project_status(
            self.ctx, "hot", "m1", "active", generation=3
        )
        projection.apply_record(self.ctx, restored, db_path=self.db)
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["status"], "active")
        self.assertEqual(node["metadata"]["superseded_by"], "")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = _context(self.root)
        self.db = str(self.root / "graph.sqlite")

    def _record(self, **meta: Any) -> projection.ProjectedRecord:
        return projection.project_payload(
            self.ctx, "hot", _hot_payload("m1", "fact", **meta), generation=10
        )

    def test_apply_is_idempotent_and_generation_ordered(self) -> None:
        record = self._record(project="p")
        self.assertTrue(projection.apply_record(self.ctx, record, db_path=self.db))
        self.assertFalse(projection.apply_record(self.ctx, record, db_path=self.db))
        newer = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "newer", project="q"),
            generation=20,
        )
        self.assertTrue(projection.apply_record(self.ctx, newer, db_path=self.db))
        older = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "older", project="r"),
            generation=15,
        )
        self.assertFalse(projection.apply_record(self.ctx, older, db_path=self.db))
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["metadata"]["project"], "q")
        self.assertEqual(node["title"], "newer")

    def test_edge_failure_rolls_back_node(self) -> None:
        record = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "fact", supersedes=["m0"]),
            generation=10,
        )
        with mock.patch.object(
            projection, "_insert_edges", side_effect=RuntimeError("edge boom")
        ):
            with self.assertRaises(RuntimeError):
                projection.apply_record(self.ctx, record, db_path=self.db)
        self.assertIsNone(store.get_node("m1", db_path=self.db))
        self.assertTrue(projection.apply_record(self.ctx, record, db_path=self.db))
        node = store.get_node("m1", db_path=self.db)
        self.assertIsNotNone(node)

    def test_owned_edges_replaced_and_semantic_edges_preserved(self) -> None:
        store.upsert_node(
            "m1",
            layer="hot",
            status="active",
            title="legacy",
            metadata={"semantic": "keep"},
            db_path=self.db,
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, created_at, metadata) "
                "VALUES ('m1', 'anchor', 'fact', '', '2026-01-01', '{}')"
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, created_at, metadata) "
                "VALUES ('m1', 'old', 'supersedes', '', '2026-01-01', '{}')"
            )
        record = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "updated", supersedes=["new"]),
            generation=10,
        )
        projection.apply_record(self.ctx, record, db_path=self.db)
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["metadata"]["semantic"], "keep")
        self.assertIn(projection.PROJECTION_DIGEST_KEY, node["metadata"])
        with store.connect(self.db) as connection:
            edges = {
                (row[0], row[1], row[2])
                for row in connection.execute(
                    "SELECT from_id, to_id, type FROM memory_edges"
                ).fetchall()
            }
        self.assertIn(("m1", "anchor", "fact"), edges)
        self.assertIn(("m1", "new", "supersedes"), edges)
        self.assertNotIn(("m1", "old", "supersedes"), edges)

    def test_cold_reprojection_keeps_legacy_point_ids(self) -> None:
        first = projection.project_payload(
            self.ctx, "cold", _cold_payload("p1", "same", "a.md"), generation=1
        )
        projection.apply_record(self.ctx, first, db_path=self.db)
        second = projection.project_payload(
            self.ctx, "cold", _cold_payload("p2", "same", "a.md"), generation=2
        )
        projection.apply_record(self.ctx, second, db_path=self.db)
        node = store.get_node(first.node_id, db_path=self.db)
        assert node is not None
        self.assertEqual(node["metadata"]["point_id"], "p2")
        self.assertIn("p1", node["metadata"]["legacy_ids"])

    def test_two_tenants_with_same_source_id_stay_isolated(self) -> None:
        left = _context(self.root / "left", "tenant-a", "ua")
        right = _context(self.root / "right", "tenant-b", "ub")
        left_record = projection.project_payload(
            left, "hot", _hot_payload("same", "left body"), generation=1
        )
        right_record = projection.project_payload(
            right, "hot", _hot_payload("same", "right body"), generation=1
        )
        self.assertTrue(projection.apply_record(left, left_record))
        self.assertTrue(projection.apply_record(right, right_record))
        left_node = store.get_node(
            "same", db_path=str(self.root / "left" / "memory_graph.sqlite")
        )
        right_node = store.get_node(
            "same", db_path=str(self.root / "right" / "memory_graph.sqlite")
        )
        assert left_node is not None and right_node is not None
        self.assertEqual(left_node["title"], "left body")
        self.assertEqual(right_node["title"], "right body")
        self.assertEqual(left_node["metadata"]["projection_tenant_id"], "tenant-a")
        self.assertEqual(right_node["metadata"]["projection_tenant_id"], "tenant-b")
        shared = str(self.root / "shared.sqlite")
        self.assertTrue(projection.apply_record(left, left_record, db_path=shared))
        self.assertFalse(projection.apply_record(right, right_record, db_path=shared))
        shared_node = store.get_node("same", db_path=shared)
        assert shared_node is not None
        self.assertEqual(shared_node["title"], "left body")

    def test_old_v10_metadata_and_partial_status_coexist(self) -> None:
        store.upsert_node(
            "legacy",
            layer="hot",
            status="active",
            title="old",
            metadata={"status": "active", "semantic_key": {"nested": True}},
            db_path=self.db,
        )
        record = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("legacy", "new body", project="p"),
            generation=10,
        )
        projection.apply_record(self.ctx, record, db_path=self.db)
        status = projection.project_status(
            self.ctx, "hot", "legacy", "archived", generation=11
        )
        projection.apply_record(self.ctx, status, db_path=self.db)
        node = store.get_node("legacy", db_path=self.db)
        assert node is not None
        self.assertEqual(node["status"], "archived")
        self.assertEqual(node["metadata"]["status"], "archived")
        self.assertEqual(node["metadata"]["semantic_key"], {"nested": True})
        self.assertEqual(node["metadata"]["project"], "p")

    def test_reprojection_clears_removed_primary_fields_and_keeps_graph_local(
        self,
    ) -> None:
        first = self._record(custom="stale", project="p")
        projection.apply_record(self.ctx, first, db_path=self.db)
        store.batch_update_metadata(
            [("m1", {"relevance": 0.5, "scored_at": "2026-01-01"})],
            db_path=self.db,
        )
        second = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "fact", project="p"),
            generation=20,
        )
        projection.apply_record(self.ctx, second, db_path=self.db)
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertNotIn("custom", node["metadata"])
        self.assertEqual(node["metadata"]["project"], "p")
        self.assertEqual(node["metadata"]["relevance"], 0.5)
        self.assertEqual(node["metadata"]["scored_at"], "2026-01-01")

    def test_episode_lookup_uses_expression_index(self) -> None:
        record = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "fact", episode_id="ep-1"),
            generation=10,
        )
        projection.apply_record(self.ctx, record, db_path=self.db)
        other = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m2", "fact", episode_id="ep-1"),
            generation=11,
        )
        projection.apply_record(self.ctx, other, db_path=self.db)
        with store.connect(self.db) as connection:
            plan_rows = connection.execute(
                "EXPLAIN QUERY PLAN SELECT node_id FROM memory_nodes "
                "WHERE json_valid(metadata) AND "
                "json_extract(metadata, '$.episode_id')=? AND node_id!=? "
                "AND layer='hot' LIMIT 200",
                ("ep-1", "m1"),
            ).fetchall()
            edges = connection.execute(
                "SELECT from_id, to_id, type FROM memory_edges "
                "WHERE from_id='m2' AND type='episode'"
            ).fetchall()
        plan = " ".join(str(row[3]) for row in plan_rows)
        self.assertIn("idx_nodes_episode", plan)
        self.assertEqual([tuple(row) for row in edges], [("m2", "m1", "episode")])

    def test_status_projection_preserves_owned_edges_and_restore_clears_incoming(
        self,
    ) -> None:
        base = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m0", "base", episode_id="ep"),
            generation=1,
        )
        projection.apply_record(self.ctx, base, db_path=self.db)
        memory = projection.project_payload(
            self.ctx,
            "hot",
            _hot_payload("m1", "newer", episode_id="ep", supersedes=["m0"]),
            generation=2,
        )
        projection.apply_record(self.ctx, memory, db_path=self.db)
        superseded = projection.project_status(
            self.ctx,
            "hot",
            "m1",
            "superseded",
            superseded_by="m2",
            generation=3,
        )
        projection.apply_record(self.ctx, superseded, db_path=self.db)
        with store.connect(self.db) as connection:
            edges = {
                (row[0], row[1], row[2])
                for row in connection.execute(
                    "SELECT from_id, to_id, type FROM memory_edges"
                ).fetchall()
            }
        self.assertIn(("m1", "m0", "supersedes"), edges)
        self.assertIn(("m1", "m0", "episode"), edges)
        self.assertIn(("m2", "m1", "supersedes"), edges)
        restored = projection.project_status(
            self.ctx, "hot", "m1", "active", generation=4
        )
        projection.apply_record(self.ctx, restored, db_path=self.db)
        with store.connect(self.db) as connection:
            edges = {
                (row[0], row[1], row[2])
                for row in connection.execute(
                    "SELECT from_id, to_id, type FROM memory_edges"
                ).fetchall()
            }
        self.assertIn(("m1", "m0", "supersedes"), edges)
        self.assertIn(("m1", "m0", "episode"), edges)
        self.assertNotIn(("m2", "m1", "supersedes"), edges)

    def test_flat_scan_keeps_status_metadata(self) -> None:
        nested = _hot_payload("m1", "fact")
        nested["metadata"]["status"] = "archived"
        projection.apply_record(
            self.ctx,
            projection.project_payload(self.ctx, "hot", nested, generation=1),
            db_path=self.db,
        )
        flat = {
            "id": "m1",
            "memory": "fact",
            "status": "archived",
            "episode_id": "ep",
            "user_id": "u1",
            "created_at": "2026-01-01T00:00:00",
        }
        projection.apply_record(
            self.ctx,
            projection.project_payload(self.ctx, "hot", flat, generation=2),
            db_path=self.db,
        )
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["metadata"]["status"], "archived")

    def test_link_projection_failure_is_not_swallowed(self) -> None:
        with mock.patch.object(
            projection, "project_one", side_effect=RuntimeError("projection down")
        ):
            with self.assertRaises(RuntimeError):
                link.record_hot_memory(
                    "m1",
                    "fact",
                    {"status": "active"},
                    db_path=self.db,
                    context=self.ctx,
                )


class _Provider:
    def __init__(
        self, pages: dict[str, list[tuple[list[dict[str, Any]], str | None]]]
    ) -> None:
        self.pages = pages
        self.calls: list[tuple[str, str, int]] = []

    def __call__(
        self, layer: str, cursor: str, limit: int
    ) -> tuple[list[dict[str, Any]], str | None]:
        self.calls.append((layer, cursor, limit))
        key = cursor or ""
        queue = self.pages.get(f"{layer}:{key}")
        if not queue:
            return [], None
        return queue.pop(0)


class DrainAndScanTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = _context(self.root)
        self.db = str(self.root / "graph.sqlite")
        self.store = SyncStore(self.ctx)

    def test_drain_projects_and_acks(self) -> None:
        job = self.store.enqueue_intent("hot", "m1", "upsert", 10, "digest")
        payload = _hot_payload("m1", "drained", project="p")
        result = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: payload if source == "m1" else None,
            db_path=self.db,
        )
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["succeeded"], 1)
        self.assertEqual(result["remaining"], 0)
        job_row = self.store.get_job(job)
        assert job_row is not None
        self.assertEqual(job_row["state"], "done")
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["metadata"]["project"], "p")

    def test_drain_missing_payload_keeps_retryable(self) -> None:
        job = self.store.enqueue_intent("hot", "m1", "upsert", 10, "digest")
        result = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: None,
            db_path=self.db,
        )
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["remaining"], 1)
        row = self.store.get_job(job)
        assert row is not None
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertGreater(float(row["next_attempt_at"]), float(row["updated_at"]))

    def test_drain_delete_requires_tombstone_and_missing_primary(self) -> None:
        node_record = projection.project_payload(
            self.ctx, "hot", _hot_payload("m1", "body"), generation=1
        )
        projection.apply_record(self.ctx, node_record, db_path=self.db)
        tombstone_id = self.store.record_tombstone(
            "hot", "m1", node_id="m1", reason="test"
        )
        job = self.store.enqueue_intent("hot", "m1", "delete", 5, "")
        present = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: {"id": source},
            db_path=self.db,
        )
        self.assertEqual(present["failed"], 1)
        self.assertIsNotNone(store.get_node("m1", db_path=self.db))
        row = self.store.get_job(job)
        assert row is not None
        self.assertEqual(row["state"], "pending")
        self.assertIsNotNone(self.store.pending_tombstone("hot", "m1"))
        self.store.ack(job)
        job = self.store.enqueue_intent("hot", "m1", "delete", 6, "")
        gone = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: None,
            db_path=self.db,
        )
        self.assertEqual(gone["succeeded"], 1)
        self.assertIsNone(store.get_node("m1", db_path=self.db))
        tombstone = self.store.get_tombstone(tombstone_id)
        assert tombstone is not None
        self.assertEqual(tombstone["status"], "confirmed")
        done_row = self.store.get_job(job)
        assert done_row is not None
        self.assertEqual(done_row["state"], "done")

    def test_drain_older_generation_ack_without_overwrite(self) -> None:
        newer = projection.project_payload(
            self.ctx, "hot", _hot_payload("m1", "new", project="new"), generation=20
        )
        projection.apply_record(self.ctx, newer, db_path=self.db)
        job = self.store.enqueue_intent("hot", "m1", "upsert", 10, "old")
        result = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: _hot_payload(
                "m1", "old", project="old"
            ),
            db_path=self.db,
        )
        self.assertEqual(result["succeeded"], 1)
        done_row = self.store.get_job(job)
        assert done_row is not None
        self.assertEqual(done_row["state"], "done")
        node = store.get_node("m1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["title"], "new")

    def test_drain_heartbeat_keeps_long_job_lease(self) -> None:
        self.store.enqueue_intent("hot", "m1", "upsert", 10, "digest")
        payload = _hot_payload("m1", "slow")
        started = threading.Event()
        release = threading.Event()
        real_apply = projection.apply_record

        def slow_apply(*args: Any, **kwargs: Any) -> bool:
            started.set()
            release.wait(2.0)
            return real_apply(*args, **kwargs)

        result: dict[str, Any] = {}

        def run_drain() -> None:
            result["value"] = projection.drain_queue(
                self.ctx,
                limit=10,
                payload_provider=lambda layer, source: payload,
                db_path=self.db,
                lease_s=0.2,
                renew_interval_s=0.05,
            )

        with mock.patch.object(projection, "apply_record", side_effect=slow_apply):
            worker = threading.Thread(target=run_drain)
            worker.start()
            self.assertTrue(started.wait(1.0))
            time.sleep(0.45)
            self.assertEqual(
                self.store.claim(1, lease_s=10.0, owner="other-worker"), []
            )
            release.set()
            worker.join(2.0)
        self.assertEqual(result["value"]["succeeded"], 1)
        self.assertEqual(self.store.queue_stats()["remaining"], 0)

    def test_scan_lease_blocks_concurrent_scan(self) -> None:
        self.assertTrue(
            self.store.acquire_scan_lease("other-worker", "scan-active", lease_s=60)
        )
        provider = _Provider({"hot:": [([_hot_payload("m1", "one")], None)]})
        report = projection.scan_primary(
            self.ctx,
            scan_id="scan-new",
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(report["status"], "busy")
        self.assertFalse(report["truncated"] is False)
        self.assertEqual(report["lease_holder"]["owner"], "other-worker")
        self.assertEqual(provider.calls, [])
        self.assertFalse(self.store.acquire_scan_lease("third-worker", "scan-x"))
        self.assertTrue(self.store.release_scan_lease("other-worker"))
        self.assertIsNone(self.store.scan_lease_holder())

    def test_scan_pages_holds_and_releases_lease(self) -> None:
        provider = _Provider({"hot:": [([_hot_payload("m1", "one")], None)]})
        report = projection.scan_pages(
            self.ctx,
            pages=1,
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["pages_run"], 1)
        self.assertIsNone(self.store.scan_lease_holder())
        self.assertTrue(
            self.store.acquire_scan_lease("next-worker", "scan-next", lease_s=60)
        )
        self.assertTrue(self.store.release_scan_lease("next-worker"))

    def test_scan_pagination_resume_and_seen(self) -> None:
        provider = _Provider(
            {
                "hot:": [([_hot_payload("m1", "one")], "m2")],
                "hot:m2": [([_hot_payload("m2", "two")], None)],
            }
        )
        first = projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            page_size=1,
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(first["status"], "running")
        self.assertTrue(first["truncated"])
        self.assertEqual(first["next_cursor"], '{"layer_index":0,"offset":"m2"}')
        second = projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            page_size=1,
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(second["status"], "complete")
        self.assertEqual(second["total_processed"], 2)
        self.assertEqual(provider.calls[1][1], "m2")
        scan = self.store.get_scan("scan-1")
        assert scan is not None
        self.assertEqual(scan["status"], "complete")
        self.assertEqual(self.store.scan_seen("scan-1"), {("hot", "m1"), ("hot", "m2")})
        self.assertIsNotNone(store.get_node("m2", db_path=self.db))

    def test_two_round_orphan_is_isolated_not_deleted(self) -> None:
        store.upsert_node(
            "ghost",
            layer="hot",
            status="active",
            title="ghost",
            metadata={"projection_tenant_id": "local"},
            db_path=self.db,
        )
        provider = _Provider({"hot:": [([], None)], "cold:": [([], None)]})
        first = projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: False,
        )
        self.assertEqual(first["orphans"]["candidates"], 1)
        orphan = self.store.get_orphan("hot", "ghost")
        assert orphan is not None
        self.assertEqual(orphan["rounds"], 1)
        second = projection.scan_primary(
            self.ctx,
            scan_id="scan-2",
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: False,
        )
        self.assertEqual(second["orphans"]["isolated"], 1)
        orphan = self.store.get_orphan("hot", "ghost")
        assert orphan is not None
        self.assertEqual(orphan["status"], "isolated")
        self.assertIsNotNone(store.get_node("ghost", db_path=self.db))
        self.assertEqual(self.store.list_tombstones(), [])

    def test_scan_finalize_rolls_back_orphans_on_error(self) -> None:
        store.upsert_node(
            "ghost",
            layer="hot",
            status="active",
            title="ghost",
            metadata={"projection_tenant_id": "local"},
            db_path=self.db,
        )
        provider = _Provider({"hot:": [([], None)]})
        projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: False,
        )
        with sqlite3.connect(str(self.store.path)) as connection:
            connection.execute(
                "CREATE TRIGGER fail_finalize BEFORE UPDATE ON "
                "memory_projection_scans WHEN NEW.status='complete' "
                "BEGIN SELECT RAISE(ABORT, 'boom'); END"
            )
        provider = _Provider({"hot:": [([], None)]})
        with self.assertRaises(sqlite3.IntegrityError):
            projection.scan_primary(
                self.ctx,
                scan_id="scan-2",
                layers=("hot",),
                primary_provider=provider,
                sync_store=self.store,
                db_path=self.db,
                point_checker=lambda layer, source: False,
            )
        orphan = self.store.get_orphan("hot", "ghost")
        assert orphan is not None
        self.assertEqual(orphan["status"], "candidate")
        self.assertEqual(orphan["rounds"], 1)
        scan = self.store.get_scan("scan-2")
        assert scan is not None
        self.assertEqual(scan["status"], "running")

    def test_orphan_point_recheck_resolves_candidate(self) -> None:
        store.upsert_node("ghost", layer="hot", status="active", db_path=self.db)
        provider = _Provider({"hot:": [([], None)]})
        projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
        )
        projection.scan_primary(
            self.ctx,
            scan_id="scan-2",
            layers=("hot",),
            primary_provider=provider,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: source == "ghost",
        )
        self.assertIsNone(self.store.get_orphan("hot", "ghost"))

    def test_subset_layer_scan_keeps_other_layer_orphans(self) -> None:
        store.upsert_node(
            "h1",
            layer="hot",
            status="active",
            metadata={"projection_tenant_id": "local"},
            db_path=self.db,
        )
        store.upsert_node(
            "c1",
            layer="cold",
            status="active",
            metadata={"projection_tenant_id": "local"},
            db_path=self.db,
        )
        full = _Provider({"hot:": [([], None)], "cold:": [([], None)]})
        projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            layers=("hot", "cold"),
            primary_provider=full,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: False,
        )
        projection.scan_primary(
            self.ctx,
            scan_id="scan-1",
            layers=("hot", "cold"),
            primary_provider=full,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: False,
        )
        hot_only = _Provider({"hot:": [([], None)]})
        second = projection.scan_primary(
            self.ctx,
            scan_id="scan-2",
            layers=("hot",),
            primary_provider=hot_only,
            sync_store=self.store,
            db_path=self.db,
            point_checker=lambda layer, source: False,
        )
        cold_orphan = self.store.get_orphan("cold", "c1")
        assert cold_orphan is not None
        self.assertEqual(cold_orphan["status"], "candidate")
        self.assertEqual(cold_orphan["rounds"], 1)
        hot_orphan = self.store.get_orphan("hot", "h1")
        assert hot_orphan is not None
        self.assertEqual(hot_orphan["status"], "isolated")
        self.assertEqual(second["orphans"]["isolated"], 1)
        scan = self.store.get_scan("scan-2")
        assert scan is not None
        self.assertEqual(scan["orphan_candidates"], 1)
        self.assertEqual(scan["isolated_orphans"], 1)

    def test_scan_dry_run_writes_nothing(self) -> None:
        provider = _Provider({"hot:": [([_hot_payload("m1", "one")], None)]})
        result = projection.scan_primary(
            self.ctx,
            layers=("hot",),
            primary_provider=provider,
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["status"], "dry_run")
        self.assertFalse((self.root / "data" / "memory_sync.sqlite").exists())
        self.assertIsNone(store.get_node("m1", db_path=self.db))

    def test_scan_error_keeps_cursor_for_retry(self) -> None:
        def failing(
            layer: str, cursor: str, limit: int
        ) -> tuple[list[dict[str, Any]], str | None]:
            raise RuntimeError("primary down")

        result = projection.scan_primary(
            self.ctx,
            scan_id="scan-err",
            layers=("hot",),
            primary_provider=failing,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["truncated"])
        scan = self.store.get_scan("scan-err")
        assert scan is not None
        self.assertEqual(scan["error"], "primary down")
        self.assertEqual(scan["cursor"], "")

    def test_reconcile_confirms_tombstone_without_job(self) -> None:
        record = projection.project_payload(
            self.ctx, "hot", _hot_payload("m1", "body"), generation=1
        )
        projection.apply_record(self.ctx, record, db_path=self.db)
        self.store.record_tombstone("hot", "m1", node_id="m1")
        out = projection.reconcile_once(
            self.ctx,
            payload_provider=lambda layer, source: None,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(out["tombstones"]["confirmed"], 1)
        self.assertIsNone(store.get_node("m1", db_path=self.db))

    def test_reconcile_clears_backed_off_delete_job_after_tombstone(self) -> None:
        record = projection.project_payload(
            self.ctx, "hot", _hot_payload("m1", "body"), generation=1
        )
        projection.apply_record(self.ctx, record, db_path=self.db)
        self.store.record_tombstone("hot", "m1", node_id="m1")
        job = self.store.enqueue_intent("hot", "m1", "delete", 2, "")
        self.store.claim(10)
        self.store.fail(job, "graph delete failed")
        out = projection.reconcile_once(
            self.ctx,
            payload_provider=lambda layer, source: None,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(out["tombstones"]["confirmed"], 1)
        self.assertEqual(out["remaining"], 0)
        done_row = self.store.get_job(job)
        assert done_row is not None
        self.assertEqual(done_row["state"], "done")
        self.assertIsNone(store.get_node("m1", db_path=self.db))

    def test_reconcile_processes_delete_job_atomically(self) -> None:
        record = projection.project_payload(
            self.ctx, "hot", _hot_payload("m1", "body"), generation=1
        )
        projection.apply_record(self.ctx, record, db_path=self.db)
        self.store.record_tombstone("hot", "m1", node_id="m1")
        job = self.store.enqueue_intent("hot", "m1", "delete", 2, "")
        out = projection.reconcile_once(
            self.ctx,
            payload_provider=lambda layer, source: None,
            sync_store=self.store,
            db_path=self.db,
        )
        self.assertEqual(out["succeeded"], 1)
        done_row = self.store.get_job(job)
        assert done_row is not None
        self.assertEqual(done_row["state"], "done")
        self.assertIsNone(store.get_node("m1", db_path=self.db))


if __name__ == "__main__":
    unittest.main()
