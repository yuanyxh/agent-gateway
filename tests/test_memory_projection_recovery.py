"""Fault-injection and recovery tests for outbox-first memory writes."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import ExitStack
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from mcp.types import TextContent
from starlette.requests import Request

from agent_gateway.core.settings import STATUS_ARCHIVED, STATUS_DELETED
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import (
    archive,
    entities,
    hot,
    lifecycle,
    link,
    network_build,
    projection,
    retention,
    store,
    write_sync,
)
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.memory.sync_store import SyncStore
from agent_gateway.services.mcp import server_memory
from agent_gateway.services.memory import service as memory_service_module


def _context(
    root: Path, tenant_id: str = "local", user_id: str = "u1"
) -> TenantContext:
    return TenantContext(tenant_id, user_id, str(root))


def _hot_mock(memory_id: str = "m1") -> mock.Mock:
    hot_mock = mock.Mock()
    hot_mock.add.return_value = {"results": [{"id": memory_id}]}
    hot_mock.get.return_value = {"metadata": {}}
    return hot_mock


def _hot_patches(hot_mock: mock.Mock) -> list[Any]:
    return [
        mock.patch.object(hot, "get_hot_memory", return_value=hot_mock),
        mock.patch.object(hot, "_active_similar", return_value=[]),
        mock.patch.object(hot, "_mark_superseded", return_value=([], [])),
        mock.patch.object(hot, "_mark_cold_stale", return_value=0),
    ]


def _enter(stack: ExitStack, patches: list[Any]) -> None:
    for item in patches:
        stack.enter_context(item)


def _force_ready(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "UPDATE memory_projection_outbox SET next_attempt_at=0 WHERE state='pending'"
        )
        connection.commit()
    finally:
        connection.close()


def _request(payload: dict[str, Any]) -> Request:
    body = json.dumps(payload).encode()
    messages: list[dict[str, Any]] = [
        {"type": "http.request", "body": body, "more_body": False}
    ]

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/api/memory/add_knowledge",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }
    return Request(scope, receive)


async def _forget(arguments: dict[str, Any]) -> list[TextContent]:
    with bind_tenant_context(TenantContext.default_local()):
        return await server_memory._handle_forget(arguments)


class HotWriteRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = _context(self.root)
        self.sync = SyncStore(self.ctx)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def test_intent_failure_rejects_primary_write(self) -> None:
        hot_mock = _hot_mock()
        _enter(self.stack, _hot_patches(hot_mock))
        with mock.patch.object(
            SyncStore, "enqueue_intent", side_effect=RuntimeError("outbox down")
        ):
            result = hot._write_memory(
                {"content": "fact"}, "2026-01-01T00:00:00", context=self.ctx
            )
        self.assertFalse(result["success"])
        self.assertIn("outbox unavailable", result["error"])
        hot_mock.add.assert_not_called()

    def test_qdrant_failure_keeps_intent_visible(self) -> None:
        hot_mock = _hot_mock()
        hot_mock.add.side_effect = RuntimeError("qdrant down")
        _enter(self.stack, _hot_patches(hot_mock))
        with self.assertRaises(RuntimeError):
            hot._write_memory(
                {"content": "fact"}, "2026-01-01T00:00:00", context=self.ctx
            )
        _force_ready(self.sync.path)
        jobs = self.sync.claim(10)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["state"], "leased")
        self.assertEqual(jobs[0]["layer"], "hot")
        self.assertTrue(jobs[0]["last_error"].startswith("qdrant down"))

    def test_projection_failure_defers_then_drain_converges(self) -> None:
        hot_mock = _hot_mock("m1")
        _enter(self.stack, _hot_patches(hot_mock))
        with mock.patch.object(
            link, "record_hot_memory", side_effect=RuntimeError("graph down")
        ):
            result = hot._write_memory(
                {"content": "fact"}, "2026-01-01T00:00:00", context=self.ctx
            )
        self.assertTrue(result["success"])
        self.assertEqual(result["memory_id"], "m1")
        self.assertTrue(
            any("projection deferred" in item for item in result["warnings"])
        )
        metadata = hot_mock.add.call_args.kwargs["metadata"]
        self.assertIsNone(
            store.get_node("m1", db_path=str(self.root / "memory_graph.sqlite"))
        )
        _force_ready(self.sync.path)
        payload = {
            "id": "m1",
            "memory": "fact",
            "metadata": metadata,
            "created_at": "2026-01-01T00:00:00",
        }
        drained = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: payload,
        )
        self.assertEqual(drained["succeeded"], 1)
        self.assertEqual(drained["remaining"], 0)
        node = store.get_node("m1", db_path=str(self.root / "memory_graph.sqlite"))
        assert node is not None
        self.assertEqual(node["metadata"]["fact"], "fact")

    def test_dedupe_primary_failure_rejects_and_keeps_intent(self) -> None:
        hot_mock = _hot_mock("old")
        similar = [
            {
                "id": "old",
                "score": 0.99,
                "fact": "fact",
                "context": "",
                "episode_id": "",
            }
        ]
        patches = [
            mock.patch.object(hot, "get_hot_memory", return_value=hot_mock),
            mock.patch.object(hot, "_active_similar", return_value=similar),
            mock.patch.object(hot, "_mark_superseded", return_value=([], [])),
            mock.patch.object(hot, "_mark_cold_stale", return_value=0),
        ]
        _enter(self.stack, patches)
        hot_mock.get.return_value = {"metadata": {"importance": 9}}
        with mock.patch.object(hot, "_update_metadata", return_value=False):
            result = hot._write_memory(
                {"content": "fact", "importance": 5},
                "2026-01-01T00:00:00",
                context=self.ctx,
            )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "metadata update failed")
        _force_ready(self.sync.path)
        job = self.sync.claim(10)[0]
        self.assertEqual(job["source_id"], "old")
        self.assertEqual(job["layer"], "hot")

    def test_status_intent_failure_skips_primary(self) -> None:
        hot_mock = _hot_mock()
        hot_mock.get.return_value = {"metadata": {"status": "active"}}
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=hot_mock),
            mock.patch.object(hot, "_update_metadata") as update,
            mock.patch.object(
                SyncStore, "enqueue_intent", side_effect=RuntimeError("down")
            ),
        ):
            result = hot.set_memory_status(["m1"], STATUS_DELETED, context=self.ctx)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["failed"], 1)
        update.assert_not_called()

    def test_status_primary_failure_keeps_intent(self) -> None:
        hot_mock = _hot_mock()
        hot_mock.get.return_value = {"metadata": {"status": "active"}}
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=hot_mock),
            mock.patch.object(hot, "_update_metadata", return_value=False),
        ):
            result = hot.set_memory_status(["m1"], STATUS_DELETED, context=self.ctx)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["failed"], 1)
        _force_ready(self.sync.path)
        job = self.sync.claim(10)[0]
        self.assertEqual(job["source_id"], "m1")
        self.assertEqual(job["operation"], "status")

    def test_status_projection_failure_defers_then_drain_converges(self) -> None:
        hot_mock = _hot_mock()
        hot_mock.get.return_value = {"metadata": {"status": "active"}}
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=hot_mock),
            mock.patch.object(hot, "_update_metadata", return_value=True),
            mock.patch.object(
                link, "record_hot_status", side_effect=RuntimeError("graph down")
            ),
            mock.patch.object(entities, "reconcile_superseded_memories"),
        ):
            result = hot.set_memory_status(["m1"], STATUS_ARCHIVED, context=self.ctx)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["projection_deferred"], 1)
        _force_ready(self.sync.path)
        payload = {
            "id": "m1",
            "memory": "fact",
            "metadata": {"status": "archived"},
        }
        drained = projection.drain_queue(
            self.ctx,
            limit=10,
            payload_provider=lambda layer, source: payload,
        )
        self.assertEqual(drained["succeeded"], 1)
        node = store.get_node("m1", db_path=str(self.root / "memory_graph.sqlite"))
        assert node is not None
        self.assertEqual(node["status"], "archived")


class ArchiveAndPurgeRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = _context(self.root)
        self.sync = SyncStore(self.ctx)
        self.db = str(self.root / "graph.sqlite")

    def _archive_hot(self) -> mock.Mock:
        vector_store = mock.Mock()
        vector_store.collection_name = "mem0"
        vector_store._create_filter.return_value = None
        points = [
            SimpleNamespace(id="p1", payload={"status": "active", "archived": False}),
            SimpleNamespace(id="p2", payload={"status": "active", "archived": False}),
        ]
        vector_store.client.scroll.return_value = (points, None)
        hot_mock = mock.Mock()
        hot_mock.vector_store = vector_store
        return hot_mock

    def test_archive_half_failure_keeps_failed_intent(self) -> None:
        hot_mock = self._archive_hot()
        client = hot_mock.vector_store.client

        def set_payload(**kwargs: Any) -> None:
            if kwargs["points"] == ["p2"]:
                raise RuntimeError("write failed")

        client.set_payload.side_effect = set_payload
        with (
            mock.patch.object(retention, "is_expired", return_value=True),
            mock.patch.object(link, "record_hot_status"),
            mock.patch.object(entities, "reconcile_superseded_memories"),
            mock.patch.object(archive, "_mark_cold_stale_for"),
            mock.patch.object(
                archive,
                "relocate_archived_points",
                return_value={"relocated": 0, "failed": 0},
            ),
        ):
            archived, _, _ = archive.run_archive_sync_impl(
                hot_mock,
                None,
                datetime(2026, 12, 19),
                db_path=self.db,
                context=self.ctx,
            )
        self.assertEqual(archived, 1)
        stats = self.sync.queue_stats()
        self.assertEqual(stats["done"], 1)
        self.assertEqual(stats["remaining"], 1)

    def test_archive_intent_failure_skips_primary_write(self) -> None:
        hot_mock = self._archive_hot()
        with (
            mock.patch.object(retention, "is_expired", return_value=True),
            mock.patch.object(link, "record_hot_status"),
            mock.patch.object(entities, "reconcile_superseded_memories"),
            mock.patch.object(archive, "_mark_cold_stale_for"),
            mock.patch.object(
                archive,
                "relocate_archived_points",
                return_value={"relocated": 0, "failed": 0},
            ),
            mock.patch.object(
                SyncStore, "enqueue_intent", side_effect=RuntimeError("outbox down")
            ),
        ):
            archived, _, _ = archive.run_archive_sync_impl(
                hot_mock,
                None,
                datetime(2026, 12, 19),
                db_path=self.db,
                context=self.ctx,
            )
        self.assertEqual(archived, 0)
        hot_mock.vector_store.client.set_payload.assert_not_called()

    def _seed_purge_node(self) -> None:
        store.upsert_node(
            "m1",
            layer="hot",
            status="archived",
            title="body",
            metadata={"point_id": "m1"},
            db_path=self.db,
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_activation (node_id, tier, purge_after) "
                "VALUES ('m1', 'archive', '2020-01-01T00:00:00')"
            )

    def _purge(self, hot_mock: mock.Mock) -> dict[str, Any]:
        with (
            mock.patch.object(lifecycle, "_hot", return_value=hot_mock),
            mock.patch.object(lifecycle, "_qdrant", return_value=None),
            mock.patch.object(lifecycle, "_log_purged"),
            mock.patch.object(
                network_build,
                "reconcile_network",
                return_value={"empty_neurons": 0},
            ),
        ):
            return lifecycle.purge_expired(db_path=self.db, context=self.ctx)

    def test_purge_tombstone_failure_fails_closed(self) -> None:
        self._seed_purge_node()
        hot_mock = _hot_mock()
        with mock.patch.object(
            SyncStore, "record_tombstone", side_effect=RuntimeError("tombstone down")
        ):
            result = self._purge(hot_mock)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["failed"], 1)
        hot_mock.delete.assert_not_called()
        self.assertIsNotNone(store.get_node("m1", db_path=self.db))

    def test_purge_outbox_failure_fails_closed(self) -> None:
        self._seed_purge_node()
        hot_mock = _hot_mock()
        with mock.patch.object(
            SyncStore, "enqueue_intent", side_effect=RuntimeError("outbox down")
        ):
            result = self._purge(hot_mock)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["failed"], 1)
        hot_mock.delete.assert_not_called()
        self.assertIsNotNone(store.get_node("m1", db_path=self.db))
        self.assertEqual(len(self.sync.list_tombstones()), 1)

    def test_purge_success_writes_tombstone_and_acks(self) -> None:
        self._seed_purge_node()
        hot_mock = _hot_mock()
        result = self._purge(hot_mock)
        self.assertEqual(result["deleted"], 1)
        self.assertIsNone(store.get_node("m1", db_path=self.db))
        confirmed = self.sync.list_tombstones(status="confirmed")
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["primary_deleted"], 1)
        self.assertEqual(self.sync.queue_stats()["done"], 1)


class ColdWriteRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.env = mock.patch.dict(
            os.environ, {"GATEWAY_HOME": str(self.root), "GATEWAY_USER_ID": "u1"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.ctx = _context(self.root)
        self.sync = SyncStore(self.ctx)

    def test_cold_forget_intent_failure_skips_primary(self) -> None:
        qdrant = mock.Mock()
        with (
            mock.patch.object(server_memory, "get_qdrant", return_value=qdrant),
            mock.patch.object(
                write_sync, "begin", side_effect=RuntimeError("outbox down")
            ),
        ):
            out: list[TextContent] = asyncio.run(
                _forget({"layer": "cold", "point_id": "p1"})
            )
        payload = out[0].text
        self.assertIn('"success": false', payload)
        qdrant.set_payload.assert_not_called()

    def test_cold_forget_qdrant_failure_keeps_intent(self) -> None:
        qdrant = mock.Mock()
        qdrant.set_payload.side_effect = RuntimeError("qdrant down")
        with mock.patch.object(server_memory, "get_qdrant", return_value=qdrant):
            out: list[TextContent] = asyncio.run(
                _forget({"layer": "cold", "point_id": "p1"})
            )
        self.assertIn('"success": false', out[0].text)
        self.assertEqual(self.sync.queue_stats()["remaining"], 1)
        _force_ready(self.sync.path)
        job = self.sync.claim(10)[0]
        self.assertEqual(job["source_id"], "p1")
        self.assertEqual(job["layer"], "cold")

    def test_cold_forget_projection_failure_defers(self) -> None:
        qdrant = mock.Mock()
        with (
            mock.patch.object(server_memory, "get_qdrant", return_value=qdrant),
            mock.patch.object(
                memory_store,
                "find_node_by_point_id",
                return_value={"node_id": "cold-1"},
            ),
            mock.patch.object(memory_store, "set_status", return_value=True),
            mock.patch.object(entities, "reconcile_superseded_memories"),
            mock.patch.object(
                projection, "apply_record", side_effect=RuntimeError("graph down")
            ),
        ):
            out: list[TextContent] = asyncio.run(
                _forget({"layer": "cold", "point_id": "p1"})
            )
        self.assertIn('"success": true', out[0].text)
        self.assertEqual(self.sync.queue_stats()["remaining"], 1)

    def _cold_service(self, qdrant: mock.Mock) -> Any:
        runtime: Any = SimpleNamespace(
            layout=SimpleNamespace(cold_collection="cold"),
            get_qdrant=lambda: qdrant,
        )
        return memory_service_module.MemoryService(self.ctx, runtime)

    def test_cold_upsert_intent_failure_returns_visible_error(self) -> None:
        qdrant = mock.Mock()
        body = {"content": "cold fact"}
        with (
            mock.patch.object(
                memory_service_module,
                "embed_doc",
                return_value=SimpleNamespace(tolist=lambda: [0.1]),
            ),
            mock.patch.object(
                SyncStore, "enqueue_intent", side_effect=RuntimeError("outbox down")
            ),
        ):
            response = asyncio.run(
                self._cold_service(qdrant).memory_add_knowledge(body)
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("outbox unavailable", str(response.body))
        qdrant.upsert.assert_not_called()

    def test_cold_upsert_projection_failure_defers(self) -> None:
        qdrant = mock.Mock()
        body = {"content": "cold fact"}
        with (
            mock.patch.object(
                memory_service_module,
                "embed_doc",
                return_value=SimpleNamespace(tolist=lambda: [0.1]),
            ),
            mock.patch.object(
                memory_service_module,
                "_cold_episode_id",
                return_value="ep",
            ),
            mock.patch.object(
                getattr(memory_service_module, "memory_link"),
                "inherit_source_dimensions",
                return_value={},
            ),
            mock.patch.object(
                memory_link,
                "record_cold_memory",
                side_effect=RuntimeError("graph down"),
            ),
            mock.patch.object(memory_service_module, "spawn_contradiction_check"),
        ):
            response = asyncio.run(
                self._cold_service(qdrant).memory_add_knowledge(body)
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("projection_deferred", str(response.body))
        qdrant.upsert.assert_called_once()
        self.assertEqual(self.sync.queue_stats()["remaining"], 1)

    def test_cold_upsert_payload_carries_scope_and_protected(self) -> None:
        qdrant = mock.Mock()
        body = {"content": "cold fact", "protected": True}
        with (
            mock.patch.object(
                memory_service_module,
                "embed_doc",
                return_value=SimpleNamespace(tolist=lambda: [0.1]),
            ),
            mock.patch.object(
                memory_service_module,
                "_cold_episode_id",
                return_value="ep",
            ),
            mock.patch.object(
                getattr(memory_service_module, "memory_link"),
                "inherit_source_dimensions",
                return_value={},
            ),
            mock.patch.object(memory_link, "record_cold_memory"),
            mock.patch.object(memory_service_module, "spawn_contradiction_check"),
        ):
            response = asyncio.run(
                self._cold_service(qdrant).memory_add_knowledge(body)
            )
        self.assertEqual(response.status_code, 200)
        point = qdrant.upsert.call_args.kwargs["points"][0]
        payload = point.payload
        self.assertTrue(payload["scope_id"])
        self.assertEqual(payload["owner_scope_id"], payload["scope_id"])
        self.assertEqual(payload["visibility_scope_id"], payload["scope_id"])
        self.assertIs(payload["protected"], True)


if __name__ == "__main__":
    unittest.main()
