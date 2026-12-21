"""Tests for physical relocation of archived hot memories."""

import os
import sys
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
os.environ.setdefault("GATEWAY_HOME", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qdrant_client import QdrantClient  # noqa: E402
from qdrant_client.models import (  # noqa: E402
    Distance,
    Modifier,
    PointIdsList,
    PointStruct,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from agent_gateway.services.mcp import server_memory_graph  # noqa: E402
from agent_gateway.services.memory import archive as memory_archive  # noqa: E402
from agent_gateway.services.memory import hot as server_memory  # noqa: E402

NOW = datetime(2026, 12, 1)
CORE_KEYS = {
    "data",
    "hash",
    "created_at",
    "updated_at",
    "id",
    "text_lemmatized",
    "attributed_to",
    "user_id",
    "agent_id",
    "run_id",
    "actor_id",
    "role",
}


class _StubVectorStore:
    def __init__(self, client, collection_name="mem0"):
        self.client = client
        self.collection_name = collection_name

    def _create_filter(self, filters):
        return None


class _StubHot:
    def __init__(self, client, collection_name="mem0"):
        self.vector_store = _StubVectorStore(client, collection_name)

    def get(self, memory_id):
        points = self.vector_store.client.retrieve(
            collection_name=self.vector_store.collection_name,
            ids=[memory_id],
            with_payload=True,
            with_vectors=False,
        )
        if not points:
            return None
        payload = points[0].payload or {}
        meta = {key: value for key, value in payload.items() if key not in CORE_KEYS}
        return {
            "id": memory_id,
            "memory": payload.get("data", ""),
            "metadata": meta,
        }

    def delete(self, memory_id):
        client = self.vector_store.client
        points = client.retrieve(
            collection_name=self.vector_store.collection_name,
            ids=[memory_id],
            with_payload=False,
            with_vectors=False,
        )
        if not points:
            raise ValueError(f"Memory with id {memory_id} not found")
        client.delete(
            collection_name=self.vector_store.collection_name,
            points_selector=PointIdsList(points=[memory_id]),
        )


def _payload(status="active", archived=False, data="memory body", **extra):
    return {
        "data": data,
        "status": status,
        "archived": archived,
        "user_id": "user-1",
        "fact": data,
        **extra,
    }


def _make_client(testcase):
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    client = QdrantClient(path=tmp.name)
    testcase.addCleanup(client.close)
    client.create_collection(
        collection_name="mem0",
        vectors_config=VectorParams(size=4, distance=Distance.COSINE),
        sparse_vectors_config={"bm25": SparseVectorParams(modifier=Modifier.IDF)},
    )
    return client


def _insert(
    client,
    point_id=None,
    *,
    collection="mem0",
    status="active",
    archived=False,
    data="memory body",
):
    point_id = point_id or str(uuid.uuid4())
    client.upsert(
        collection_name=collection,
        points=[
            PointStruct(
                id=point_id,
                vector={
                    "": [0.1, 0.2, 0.3, 0.4],
                    "bm25": SparseVector(indices=[1], values=[0.5]),
                },
                payload=_payload(status=status, archived=archived, data=data),
            )
        ],
    )
    return point_id


class ArchiveRelocateTest(unittest.TestCase):
    def test_relocate_moves_only_archived_points(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(
            client, status="archived", archived=True, data="archived body"
        )
        active_id = _insert(client, status="active", archived=False, data="active")

        stats = memory_archive.relocate_archived_points(hot)

        self.assertEqual(stats, {"relocated": 1, "failed": 0})
        self.assertEqual(
            client.retrieve(
                collection_name="mem0", ids=[archived_id], with_payload=True
            ),
            [],
        )
        kept = client.retrieve(
            collection_name="mem0", ids=[active_id], with_payload=True
        )
        self.assertEqual(len(kept), 1)
        copied = client.retrieve(
            collection_name="mem0_archive",
            ids=[archived_id],
            with_payload=True,
            with_vectors=True,
        )
        self.assertEqual(len(copied), 1)
        self.assertEqual(copied[0].payload["data"], "archived body")
        norm = sum(value * value for value in (0.1, 0.2, 0.3, 0.4)) ** 0.5
        for actual, raw in zip(copied[0].vector[""], (0.1, 0.2, 0.3, 0.4)):
            self.assertAlmostEqual(actual, raw / norm, places=5)
        self.assertIn("bm25", copied[0].vector)

    def test_failed_copy_keeps_the_hot_point(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(client, status="archived", archived=True, data="keep")
        client.create_collection(
            collection_name="mem0_archive",
            vectors_config=VectorParams(size=2, distance=Distance.COSINE),
        )

        stats = memory_archive.relocate_archived_points(hot)

        self.assertEqual(stats["relocated"], 0)
        self.assertEqual(stats["failed"], 1)
        kept = client.retrieve(
            collection_name="mem0", ids=[archived_id], with_payload=True
        )
        self.assertEqual(len(kept), 1)

    def test_restore_active_moves_point_back_with_vector(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(client, status="archived", archived=True, data="restore")
        memory_archive.relocate_archived_points(hot)

        with (
            mock.patch.object(server_memory, "get_hot_memory", return_value=hot),
            mock.patch.object(server_memory, "_mark_cold_stale", return_value=0),
            mock.patch.object(server_memory.memory_link, "record_hot_status"),
            mock.patch.object(server_memory.memory_entities, "restore_fact_evidence"),
            mock.patch.object(
                server_memory.memory_entities, "reconcile_superseded_memories"
            ),
        ):
            result = server_memory.set_memory_status([archived_id], "active")

        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["failed"], 0)
        restored = client.retrieve(
            collection_name="mem0",
            ids=[archived_id],
            with_payload=True,
            with_vectors=True,
        )
        self.assertEqual(len(restored), 1)
        payload = restored[0].payload
        self.assertEqual(payload["status"], "active")
        self.assertFalse(payload["archived"])
        self.assertEqual(payload["data"], "restore")
        self.assertEqual(int(payload.get("processed", 0)) & 2, 0)
        norm = sum(value * value for value in (0.1, 0.2, 0.3, 0.4)) ** 0.5
        for actual, raw in zip(restored[0].vector[""], (0.1, 0.2, 0.3, 0.4)):
            self.assertAlmostEqual(actual, raw / norm, places=5)
        self.assertEqual(restored[0].vector["bm25"].indices, [1])
        self.assertEqual(restored[0].vector["bm25"].values, [0.5])
        self.assertEqual(
            client.retrieve(
                collection_name="mem0_archive", ids=[archived_id], with_payload=True
            ),
            [],
        )

    def test_archived_status_change_stays_in_archive(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(client, status="archived", archived=True, data="drop")
        memory_archive.relocate_archived_points(hot)

        with (
            mock.patch.object(server_memory, "get_hot_memory", return_value=hot),
            mock.patch.object(server_memory, "_mark_cold_stale", return_value=0),
            mock.patch.object(server_memory.memory_link, "record_hot_status"),
            mock.patch.object(
                server_memory.memory_entities, "reconcile_superseded_memories"
            ),
        ):
            result = server_memory.set_memory_status([archived_id], "deleted")

        self.assertEqual(result["updated"], 1)
        self.assertEqual(
            client.retrieve(
                collection_name="mem0", ids=[archived_id], with_payload=True
            ),
            [],
        )
        archived = client.retrieve(
            collection_name="mem0_archive", ids=[archived_id], with_payload=True
        )
        self.assertEqual(archived[0].payload["status"], "deleted")
        self.assertEqual(archived[0].payload["data"], "drop")

    def test_supersede_and_processed_bit_reach_the_archive_layer(self):
        client = _make_client(self)
        hot = _StubHot(client)
        superseded_id = _insert(client, status="archived", archived=True, data="old")
        processed_id = _insert(client, status="archived", archived=True, data="done")
        memory_archive.relocate_archived_points(hot)

        with (
            mock.patch.object(server_memory, "get_hot_memory", return_value=hot),
            mock.patch.object(server_memory.memory_link, "record_hot_status"),
            mock.patch.object(
                server_memory.memory_entities, "reconcile_superseded_memories"
            ),
        ):
            done, failed = server_memory._mark_superseded(
                [superseded_id], "new-memory", "2026-12-21T00:00:00"
            )
            bit_ok = server_memory.set_processed_bit(processed_id, 0, 1)

        self.assertEqual(done, [superseded_id])
        self.assertEqual(failed, [])
        self.assertTrue(bit_ok)
        superseded = client.retrieve(
            collection_name="mem0_archive", ids=[superseded_id], with_payload=True
        )[0].payload
        self.assertEqual(superseded["status"], "superseded")
        self.assertEqual(superseded["superseded_by"], "new-memory")
        self.assertTrue(int(superseded["processed"]) & 2)
        processed = client.retrieve(
            collection_name="mem0_archive", ids=[processed_id], with_payload=True
        )[0].payload
        self.assertTrue(int(processed["processed"]) & 1)
        self.assertEqual(
            client.retrieve(
                collection_name="mem0",
                ids=[superseded_id, processed_id],
                with_payload=True,
            ),
            [],
        )

    def test_memory_get_reads_the_archive_layer(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(
            client, status="archived", archived=True, data="archived content"
        )
        memory_archive.relocate_archived_points(hot)

        with mock.patch.object(server_memory_graph, "get_hot_memory", return_value=hot):
            content = server_memory_graph.read_node_content(
                {"layer": "hot", "node_id": archived_id}
            )

        self.assertEqual(content, "archived content")

    def test_rollback_returns_all_points(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(client, status="archived", archived=True, data="back")
        memory_archive.relocate_archived_points(hot)

        result = memory_archive.rollback_relocated(hot)

        self.assertEqual(result, {"restored": 1, "failed": 0})
        back = client.retrieve(
            collection_name="mem0",
            ids=[archived_id],
            with_payload=True,
            with_vectors=True,
        )
        self.assertEqual(len(back), 1)
        self.assertTrue(back[0].payload["archived"])
        self.assertEqual(back[0].payload["data"], "back")
        self.assertIn("", back[0].vector)
        self.assertIn("bm25", back[0].vector)
        self.assertEqual(
            client.retrieve(
                collection_name="mem0_archive", ids=[archived_id], with_payload=True
            ),
            [],
        )

    def test_rollback_keeps_newer_hot_point_and_drops_archive_copy(self):
        client = _make_client(self)
        hot = _StubHot(client)
        archived_id = _insert(client, status="archived", archived=True, data="old")
        memory_archive.relocate_archived_points(hot)
        client.upsert(
            collection_name="mem0",
            points=[
                PointStruct(
                    id=archived_id,
                    vector={"": [1.0, 0.0, 0.0, 0.0]},
                    payload=_payload(status="active", archived=False, data="new"),
                )
            ],
        )
        result = memory_archive.rollback_relocated(hot)
        self.assertEqual(result["failed"], 0)
        kept = client.retrieve(
            collection_name="mem0", ids=[archived_id], with_payload=True
        )
        self.assertEqual(kept[0].payload["data"], "new")
        self.assertEqual(
            client.retrieve(
                collection_name="mem0_archive", ids=[archived_id], with_payload=True
            ),
            [],
        )

    def test_rollback_failure_reports_failed(self):
        client = _make_client(self)
        hot = _StubHot(client)
        _insert(client, status="archived", archived=True, data="stuck")
        memory_archive.relocate_archived_points(hot)
        client.delete_collection("mem0")
        client.create_collection(
            collection_name="mem0",
            vectors_config=VectorParams(size=2, distance=Distance.COSINE),
        )
        result = memory_archive.rollback_relocated(hot)
        self.assertGreater(result["failed"], 0)

    def test_archive_pass_moves_existing_archived_points(self):
        client = _make_client(self)
        hot = _StubHot(client)
        point_id = _insert(client, status="archived", archived=True, data="legacy")
        with (
            mock.patch.object(
                memory_archive.retention, "is_expired", return_value=False
            ),
            mock.patch.object(memory_archive.memory_link, "record_hot_status"),
            mock.patch.object(
                memory_archive.memory_entities, "reconcile_superseded_memories"
            ),
        ):
            memory_archive.run_archive_sync_impl(hot, None, NOW)
        self.assertEqual(
            client.retrieve(collection_name="mem0", ids=[point_id], with_payload=True),
            [],
        )
        moved = client.retrieve(
            collection_name="mem0_archive", ids=[point_id], with_payload=True
        )
        self.assertEqual(moved[0].payload["data"], "legacy")

    def test_purge_removes_archived_copy(self):
        from agent_gateway.services.memory import lifecycle, store

        client = _make_client(self)
        hot = _StubHot(client)
        point_id = _insert(client, status="archived", archived=True, data="purge")
        duplicate_id = _insert(
            client, status="archived", archived=True, data="duplicate"
        )
        memory_archive.relocate_archived_points(hot)
        _insert(
            client,
            duplicate_id,
            status="archived",
            archived=True,
            data="duplicate",
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "memory_graph.sqlite")
            for node_id in (point_id, duplicate_id):
                store.upsert_node(
                    node_id,
                    layer="hot",
                    status="archived",
                    metadata={"point_id": node_id, "importance": 1},
                    db_path=db,
                )
            with store.connect(db) as connection:
                connection.executemany(
                    "INSERT INTO memory_activation (node_id, tier, purge_after) "
                    "VALUES (?, 'archive', ?)",
                    [
                        (point_id, "2020-01-01T00:00:00"),
                        (duplicate_id, "2020-01-01T00:00:00"),
                    ],
                )
            with (
                mock.patch.object(lifecycle, "_hot", return_value=hot),
                mock.patch.object(lifecycle, "_qdrant", return_value=None),
                mock.patch.object(lifecycle, "_log_purged"),
                mock.patch.object(
                    lifecycle.network_build,
                    "reconcile_network",
                    return_value={"empty_neurons": 0},
                ),
            ):
                result = lifecycle.purge_expired(db_path=db)
        self.assertEqual(result["deleted"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(
            client.retrieve(
                collection_name="mem0_archive",
                ids=[point_id, duplicate_id],
                with_payload=True,
            ),
            [],
        )
        self.assertEqual(
            client.retrieve(
                collection_name="mem0",
                ids=[point_id, duplicate_id],
                with_payload=True,
            ),
            [],
        )
        self.assertIsNone(store.get_node(point_id, db_path=db))

    def test_relocate_pages_through_all_archived_points(self):
        client = _make_client(self)
        hot = _StubHot(client)
        first = _insert(client, status="archived", archived=True, data="one")
        second = _insert(client, status="archived", archived=True, data="two")
        with mock.patch.object(memory_archive, "RELOCATE_BATCH_SIZE", 1):
            stats = memory_archive.relocate_archived_points(hot)
        self.assertEqual(stats, {"relocated": 2, "failed": 0})
        self.assertEqual(
            client.retrieve(
                collection_name="mem0",
                ids=[first, second],
                with_payload=True,
            ),
            [],
        )
        self.assertEqual(
            int(client.count(collection_name="mem0_archive", exact=True).count), 2
        )
        status = memory_archive.archive_status(hot)
        self.assertEqual(status, {"hot_archived": 0, "archive_points": 2})

    def test_archive_pass_relocates_newly_expired_points(self):
        client = _make_client(self)
        hot = _StubHot(client)
        point_id = _insert(client, status="active", archived=False, data="expired")

        with (
            mock.patch.object(
                memory_archive.retention, "is_expired", return_value=True
            ),
            mock.patch.object(memory_archive.memory_link, "record_hot_status"),
            mock.patch.object(
                memory_archive.memory_entities, "reconcile_superseded_memories"
            ),
        ):
            archived, _, _ = memory_archive.run_archive_sync_impl(hot, None, NOW)

        self.assertEqual(archived, 1)
        self.assertEqual(
            client.retrieve(collection_name="mem0", ids=[point_id], with_payload=True),
            [],
        )
        stored = client.retrieve(
            collection_name="mem0_archive", ids=[point_id], with_payload=True
        )
        self.assertEqual(stored[0].payload["status"], "archived")
        self.assertTrue(stored[0].payload["archived"])


if __name__ == "__main__":
    unittest.main()
