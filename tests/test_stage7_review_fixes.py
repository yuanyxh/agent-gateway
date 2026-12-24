"""Regression coverage for postfix review fixes (stage 7)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import uuid
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient

from agent_gateway.core import settings as core_settings
from agent_gateway.core.models import DEFAULT_MODEL_ID, index_name, model_tag
from agent_gateway.services.edge import routes as server_app
from agent_gateway.services.memory import runtime as memory_runtime
from agent_gateway.services.memory import archive as memory_archive
from agent_gateway.services.memory import entities
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.mesh.api import build_mesh_routes, remote_token_middleware
from agent_gateway.services.mesh.registry import FileRegistry
from agent_gateway.services.mesh.router import Router
from agent_gateway.services.mesh.transport import DirectoryTransport
from agent_gateway.services.retrieval import rebuild
from agent_gateway.services.summarize import refine as summarize_refine
from agent_gateway.services.summarize import storage as summarize_storage
from agent_gateway.services.summarize import summarize as summarize_main
from agent_gateway.services.summarize import constants as sum_constants  # noqa: E402
from agent_gateway.services.summarize import summary_llm as sum_llm  # noqa: E402

ALT_MODEL_ID = "jinaai/jina-embeddings-v2-base-zh"  # overfit-allow: 测试异模型重建路径


class _UnitEncoder:
    embedding_size = 2

    def __init__(self) -> None:
        self.inputs: list[str] = []

    def embed(self, documents: Iterable[str]) -> Iterator[list[float]]:
        docs = list(documents)
        self.inputs.extend(docs)
        for _ in docs:
            yield [0.4, 0.5]


def _make_collection(
    client: QdrantClient,
    name: str,
    point_id: int = 1,
    payload: dict[str, Any] | None = None,
    vector: tuple[float, float] = (0.1, 0.2),
) -> None:
    client.create_collection(
        name, vectors_config=VectorParams(size=2, distance=Distance.COSINE)
    )
    client.upsert(
        name,
        points=[
            PointStruct(
                id=point_id,
                vector=list(vector),
                payload=payload or {"content": "hello"},
            )
        ],
    )


def _payload_contents(points: Iterable[Any]) -> list[Any]:
    contents: list[Any] = []
    for point in points:
        assert point.payload is not None
        contents.append(point.payload["content"])
    return contents


def _reset_rebuild_state() -> None:
    rebuild._set(
        running=False,
        target="",
        model="",
        done=0,
        total=0,
        error="",
        stage="",
        results=[],
    )


class AliasRestartAndRebuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = rebuild.status()

    def tearDown(self) -> None:
        rebuild._set(**self.state)
        self._tmp.cleanup()

    def test_rebuild_alias_survives_restart_and_cold_hot_usable(self) -> None:
        cold_dir = self.root / "cold"
        cold_client = QdrantClient(path=str(cold_dir))
        try:
            _make_collection(cold_client, "knowledge_base", payload={"content": "old"})
            _reset_rebuild_state()
            with (
                mock.patch.object(
                    rebuild, "configured_model_id", return_value=DEFAULT_MODEL_ID
                ),
                mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()),
            ):
                rebuild._run(
                    "cold",
                    DEFAULT_MODEL_ID,
                    cold_client,
                    None,
                    str(cold_dir),
                    str(self.root / "cache"),
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done", state.get("error"))
            self.assertIn("knowledge_base", rebuild._aliases(cold_client))
        finally:
            cold_client.close()

        cold_restart = QdrantClient(path=str(cold_dir))
        try:
            layout: Any = SimpleNamespace(
                cold_collection=memory_archive._layout(None).cold_collection,
                embedder_dims=2,
            )
            ready, _error = memory_runtime.prepare_cold_layer(cold_restart, layout)
            self.assertTrue(ready)
            points, _ = cold_restart.scroll("knowledge_base")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
            cold_restart.upsert(
                "knowledge_base",
                points=[
                    PointStruct(id=2, vector=[0.5, 0.5], payload={"content": "new"})
                ],
            )
            points, _ = cold_restart.scroll("knowledge_base")
            self.assertEqual(set(_payload_contents(points)), {"old", "new"})
        finally:
            cold_restart.close()

        hot_root = self.root / "hot"
        hot_path = hot_root / "mem0"
        hot_root.mkdir()
        live_client = QdrantClient(path=str(hot_path))
        try:
            live_client.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
            live_client.upsert(
                "mem0",
                points=[
                    PointStruct(
                        id="00000000-0000-0000-0000-000000000001",
                        vector=[0.1, 0.2],
                        payload={"data": "hot-old", "user_id": ""},
                    )
                ],
            )
            hot_store = SimpleNamespace(collection_name="mem0", client=live_client)
            _reset_rebuild_state()
            with (
                mock.patch.object(
                    rebuild, "configured_model_id", return_value=DEFAULT_MODEL_ID
                ),
                mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()),
            ):
                rebuild._run(
                    "hot",
                    DEFAULT_MODEL_ID,
                    None,
                    hot_store,
                    str(hot_root),
                    str(self.root / "cache"),
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done", state.get("error"))
            self.assertIn("mem0", rebuild._aliases(live_client))
        finally:
            live_client.close()

        from mem0.vector_stores.qdrant import Qdrant as Mem0Qdrant

        restart_store = Mem0Qdrant(
            collection_name="mem0",
            embedding_model_dims=2,
            path=str(hot_path),
            on_disk=True,
        )
        try:
            new_id = str(uuid.uuid4())
            restart_store.insert(
                vectors=[[0.9, 0.1]],
                payloads=[{"data": "hot-new", "user_id": ""}],
                ids=[new_id],
            )
            points, _ = restart_store.client.scroll("mem0", with_payload=True)
            self.assertEqual(
                {p.payload["data"] for p in points}, {"hot-old", "hot-new"}
            )
        finally:
            restart_store.client.close()

    def test_second_cold_rebuild_keeps_data_appended_to_active_alias(self) -> None:
        client = QdrantClient(path=str(self.root / "cold-second"))
        try:
            target = index_name("knowledge_base", model_tag(ALT_MODEL_ID))
            _make_collection(
                client, "knowledge_base", point_id=1, payload={"content": "legacy"}
            )
            _reset_rebuild_state()
            with (
                mock.patch.object(
                    rebuild, "configured_model_id", return_value=ALT_MODEL_ID
                ),
                mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()),
            ):
                rebuild._run(
                    "cold",
                    ALT_MODEL_ID,
                    client,
                    None,
                    str(self.root),
                    str(self.root / "cache"),
                )
            self.assertEqual(rebuild.status()["stage"], "done")
            self.assertIn(target, rebuild._aliases(client))
            client.upsert(
                target,
                points=[
                    PointStruct(
                        id=2, vector=[0.5, 0.5], payload={"content": "appended"}
                    )
                ],
            )
            _reset_rebuild_state()
            with (
                mock.patch.object(
                    rebuild, "configured_model_id", return_value=ALT_MODEL_ID
                ),
                mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()),
            ):
                rebuild._run(
                    "cold",
                    ALT_MODEL_ID,
                    client,
                    None,
                    str(self.root),
                    str(self.root / "cache"),
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done", state.get("error"))
            self.assertNotEqual(state["results"][0]["source"], "knowledge_base")
            points, _ = client.scroll(target)
            self.assertEqual(set(_payload_contents(points)), {"legacy", "appended"})
            legacy_points, _ = client.scroll("knowledge_base")
            self.assertEqual(_payload_contents(legacy_points), ["legacy"])
        finally:
            client.close()


class SummarizeKeywordAndPendingTests(unittest.TestCase):
    def test_extract_keywords_failure_vs_explicit_empty(self) -> None:
        group = {"topic": "t", "facts": "f"}
        with mock.patch.object(summarize_refine, "_llm_json", return_value=None):
            self.assertEqual(
                summarize_refine._extract_keywords_result(group), ([], "failed")
            )
        with mock.patch.object(summarize_refine, "_llm_json", return_value={}):
            self.assertEqual(
                summarize_refine._extract_keywords_result(group), ([], "failed")
            )
        with mock.patch.object(
            summarize_refine, "_llm_json", return_value={"keywords": []}
        ):
            self.assertEqual(
                summarize_refine._extract_keywords_result(group), ([], "empty")
            )
        with mock.patch.object(
            summarize_refine, "_llm_json", return_value={"keywords": ["alpha"]}
        ):
            self.assertEqual(
                summarize_refine._extract_keywords_result(group),
                (["alpha"], "ok"),
            )

    def test_main_kw_fail_zero_writes_does_not_mark_processed(self) -> None:
        marked: list[list[str]] = []
        written: list[object] = []
        with tempfile.TemporaryDirectory() as tmp:
            extracts = Path(tmp) / "Extracts"
            with (
                mock.patch.object(
                    sum_llm, "configured_api_key", return_value="test-key"
                ),
                mock.patch.object(sum_constants, "extracts_dir", return_value=extracts),
                mock.patch.object(
                    summarize_main, "_acquire_single_instance", return_value=True
                ),
                mock.patch.object(
                    summarize_main, "_throttle_ai_run", return_value=True
                ),
                mock.patch.object(
                    summarize_main, "retry_pending_cold_syncs", return_value={}
                ),
                mock.patch.object(
                    summarize_main,
                    "fetch_memories",
                    return_value=[{"id": "m1", "content": "fact one", "metadata": {}}],
                ),
                mock.patch.object(
                    summarize_main, "_filter_processed", side_effect=lambda x: x
                ),
                mock.patch.object(
                    summarize_main, "_filter_by_tags", side_effect=lambda x: x
                ),
                mock.patch.object(
                    summarize_main, "_filter_memory_quality", side_effect=lambda x: x
                ),
                mock.patch.object(
                    summarize_main, "scan_notes_structure", return_value=""
                ),
                mock.patch.object(
                    summarize_main,
                    "_run_aggregate_v2",
                    return_value=([{"topic": "t", "facts": "f"}], 1),
                ),
                mock.patch.object(
                    summarize_main,
                    "_run_refine",
                    return_value=(
                        [],
                        {
                            "groups_total": 1,
                            "kw_fail": 1,
                            "completed": 0,
                            "failed_groups": 1,
                        },
                    ),
                ),
                mock.patch.object(
                    summarize_main,
                    "_mark_processed",
                    side_effect=lambda ids: marked.append(list(ids)),
                ),
                mock.patch.object(
                    summarize_main,
                    "_write_articles_v2",
                    side_effect=lambda *args, **kwargs: written.append(args),
                ),
            ):
                summarize_main.main()
        self.assertEqual(marked, [])
        self.assertEqual(written, [])

    def test_kw_fail_retries_while_kw_empty_is_terminal(self) -> None:
        def common_patches() -> tuple[AbstractContextManager[Any], ...]:
            return (
                mock.patch.object(
                    sum_constants, "extracts_dir", return_value=Path("/tmp")
                ),
                mock.patch.object(
                    summarize_refine, "_existing_extract_tops", return_value=set()
                ),
                mock.patch.object(
                    summarize_refine,
                    "_pre_aggregate_same_target",
                    side_effect=lambda groups, resolved: (
                        groups,
                        resolved,
                        {"topic_merged": 0, "topic_blocked": 0},
                    ),
                ),
                mock.patch.object(summarize_refine, "write_error_log"),
            )

        with ExitStack() as stack:
            for patcher in common_patches():
                stack.enter_context(patcher)
            stack.enter_context(
                mock.patch.object(
                    summarize_refine,
                    "_resolve_group_targets",
                    return_value={
                        0: {
                            "keywords": [],
                            "keyword_status": "failed",
                            "hits": [],
                            "target": None,
                        }
                    },
                )
            )
            _, stats = summarize_refine._run_refine([{"topic": "t", "facts": "f"}], "")
        self.assertEqual(stats["kw_fail"], 1)
        self.assertEqual(stats["failed_groups"], 1)
        self.assertEqual(stats["completed"], 0)
        self.assertFalse(summarize_main._all_groups_written([], stats))

        with ExitStack() as stack:
            for patcher in common_patches():
                stack.enter_context(patcher)
            stack.enter_context(
                mock.patch.object(
                    summarize_refine,
                    "_resolve_group_targets",
                    return_value={
                        0: {
                            "keywords": [],
                            "keyword_status": "empty",
                            "hits": [],
                            "target": None,
                        }
                    },
                )
            )
            _, stats = summarize_refine._run_refine([{"topic": "t", "facts": "f"}], "")
        self.assertEqual(stats["kw_empty"], 1)
        self.assertEqual(stats["failed_groups"], 0)
        self.assertEqual(stats["completed"], 1)
        self.assertTrue(summarize_main._all_groups_written([], stats))

    def test_fallback_dropped_keeps_new_and_completes_group(self) -> None:
        short_new = {
            "dir": "",
            "title": "标题",
            "content": "作" * 200,
        }
        with (
            mock.patch.object(sum_constants, "extracts_dir", return_value=Path("/tmp")),
            mock.patch.object(
                summarize_refine, "_existing_extract_tops", return_value=set()
            ),
            mock.patch.object(
                summarize_refine,
                "_resolve_group_targets",
                return_value={
                    0: {
                        "keywords": ["alpha"],
                        "keyword_status": "ok",
                        "hits": [],
                        "target": None,
                    }
                },
            ),
            mock.patch.object(
                summarize_refine,
                "_pre_aggregate_same_target",
                side_effect=lambda groups, resolved: (
                    groups,
                    resolved,
                    {"topic_merged": 0, "topic_blocked": 0},
                ),
            ),
            mock.patch.object(summarize_refine, "_gen_new", return_value=short_new),
            mock.patch.object(summarize_refine, "write_error_log"),
        ):
            results, stats = summarize_refine._run_refine(
                [{"topic": "t", "facts": "f"}], ""
            )
        self.assertEqual(len(results), 1)
        self.assertEqual(stats["fallback_dropped"], 1)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["failed_groups"], 0)
        self.assertEqual(stats["completed"], 1)

    def test_empty_source_pending_does_not_block_other_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cold_sync.sqlite"
            with (
                mock.patch.object(sum_constants, "cold_sync_db", return_value=db),
                mock.patch.object(
                    sum_constants, "gateway_home_dir", return_value=Path(tmp)
                ),
            ):
                summarize_storage.record_cold_sync_pending(
                    "summary-a", "notes/a.md", "Extracts", source_memory_ids=[]
                )
                self.assertFalse(summarize_storage.pending_cold_sync_blocks(["m1"]))
                summarize_storage.record_cold_sync_pending(
                    "summary-b", "notes/b.md", "Extracts", source_memory_ids=["m1"]
                )
                self.assertTrue(summarize_storage.pending_cold_sync_blocks(["m1"]))
                self.assertFalse(summarize_storage.pending_cold_sync_blocks(["m2"]))

    def test_pending_cold_sync_dead_letters_after_attempt_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cold_sync.sqlite"
            with (
                mock.patch.object(sum_constants, "cold_sync_db", return_value=db),
                mock.patch.object(
                    sum_constants, "gateway_home_dir", return_value=Path(tmp)
                ),
                mock.patch.object(
                    summarize_storage, "write_to_cold_layer", return_value=False
                ),
                mock.patch.object(summarize_storage, "write_error_log") as error_log,
            ):
                summarize_storage.record_cold_sync_pending(
                    "summary-a", "notes/a.md", "Extracts", source_memory_ids=["m1"]
                )
                summaries = [
                    summarize_storage.retry_pending_cold_syncs()
                    for _ in range(summarize_storage.MAX_COLD_SYNC_ATTEMPTS)
                ]
                self.assertEqual(
                    [s["pending"] for s in summaries],
                    [1] * summarize_storage.MAX_COLD_SYNC_ATTEMPTS,
                )
                self.assertEqual(summaries[-1]["dead_lettered"], 1)
                self.assertEqual(summaries[-1]["remaining"], 0)
                self.assertEqual(summaries[-2]["dead_lettered"], 0)
                self.assertEqual(summaries[-2]["remaining"], 1)
                self.assertEqual(summarize_storage.pending_cold_syncs(), [])
                dead = summarize_storage.cold_sync_dead_letters()
                self.assertEqual(len(dead), 1)
                self.assertEqual(dead[0]["content"], "summary-a")
                self.assertEqual(dead[0]["attempts"], 5)
                self.assertTrue(
                    any(
                        call.kwargs.get("code") == "COLD_SYNC_DEAD_LETTER"
                        for call in error_log.call_args_list
                    )
                )
                self.assertFalse(summarize_storage.pending_cold_sync_blocks(["m1"]))


class ReconcileReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "memory_graph.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _node(
        self, connection: sqlite3.Connection, node_id: str, status: str = "active"
    ) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO memory_nodes "
            "(node_id, layer, type, status, content_hash, title, source_file, "
            "created_at, updated_at, metadata) VALUES "
            "(?, 'hot', '', ?, ?, '', '', 't', 't', '{}')",
            (node_id, status, node_id),
        )

    def test_pending_reconcile_failure_keeps_ledger_then_replay_clears(self) -> None:
        fact = {"subject": "用户", "predicate": "likes", "object": "茶"}
        with memory_store.connect(self.db) as connection:
            self._node(connection, "m1")
            entities.merge_fact(connection, fact, "m1", now="2026-12-01T00:00:00")
            connection.execute(
                "UPDATE memory_nodes SET status='deleted' WHERE node_id='m1'"
            )
        entities.record_pending_reconcile(["m1"], reason="deleted", db_path=self.db)
        with mock.patch.object(
            entities,
            "reconcile_superseded_memories",
            side_effect=RuntimeError("graph busy"),
        ):
            failed = entities.replay_pending_reconciles(db_path=self.db)
        self.assertEqual(failed["failed"], 1)
        self.assertEqual(failed["remaining"], 1)
        self.assertEqual(
            [item["memory_id"] for item in entities.pending_reconciles(self.db)],
            ["m1"],
        )
        replayed = entities.replay_pending_reconciles(db_path=self.db)
        self.assertEqual(replayed["replayed"], 1)
        self.assertEqual(replayed["failed"], 0)
        self.assertEqual(replayed["remaining"], 0)
        self.assertEqual(entities.pending_reconciles(self.db), [])
        with memory_store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT valid_to, metadata FROM memory_edges WHERE type='fact'"
            ).fetchone()
        self.assertIsNotNone(row[0])
        self.assertEqual(json.loads(row[1])["closed_reason"], "deleted")

    def test_pending_restore_replays_closed_fact(self) -> None:
        fact = {"subject": "用户", "predicate": "likes", "object": "茶"}
        with memory_store.connect(self.db) as connection:
            self._node(connection, "m1", "active")
            entities.merge_fact(connection, fact, "m1", now="2026-12-01T00:00:00")
            edge_id = connection.execute(
                "SELECT edge_id FROM memory_edges WHERE type='fact'"
            ).fetchone()[0]
            entities._close_fact_edge(
                connection, edge_id, "2026-12-02T00:00:00", "deleted"
            )
        entities.record_pending_reconcile(["m1"], reason="restore", db_path=self.db)
        result = entities.replay_pending_reconciles(db_path=self.db)
        self.assertEqual(result["restored"], 1)
        self.assertEqual(result["remaining"], 0)
        with memory_store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT valid_to, metadata FROM memory_edges WHERE type='fact'"
            ).fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(json.loads(row[1])["evidence"], ["m1"])


class ColdStaleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "memory_graph.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_auto_archive_marks_stale_only_when_all_sources_retired(self) -> None:
        with memory_store.connect(self.db) as connection:
            for node_id, status in (("m1", "archived"), ("m2", "active")):
                connection.execute(
                    "INSERT INTO memory_nodes "
                    "(node_id, layer, type, status, content_hash, title, source_file, "
                    "created_at, updated_at, metadata) VALUES "
                    "(?, 'hot', '', ?, ?, '', '', 't', 't', '{}')",
                    (node_id, status, node_id),
                )
        point = SimpleNamespace(
            id="c1",
            payload={
                core_settings.COLD_SOURCE_MEMORY_IDS_FIELD: ["m1", "m2"],
            },
        )
        qdrant = mock.Mock()
        qdrant.scroll.return_value = ([point], None)
        marked = memory_archive._mark_cold_stale_for(
            ["m1"], qdrant, require_all_sources=True, db_path=self.db
        )
        self.assertEqual(marked, 0)
        qdrant.set_payload.assert_not_called()

        with memory_store.connect(self.db) as connection:
            connection.execute(
                "UPDATE memory_nodes SET status='archived' WHERE node_id='m2'"
            )
        qdrant = mock.Mock()
        qdrant.scroll.return_value = ([point], None)
        marked = memory_archive._mark_cold_stale_for(
            ["m1"], qdrant, require_all_sources=True, db_path=self.db
        )
        self.assertEqual(marked, 1)
        qdrant.set_payload.assert_called_once_with(
            collection_name=memory_archive._layout(None).cold_collection,
            payload={core_settings.COLD_STALE_FIELD: True},
            points=["c1"],
        )


class RemoteHostAuthTests(unittest.TestCase):
    def test_token_allows_lan_host_but_keeps_origin_check(self) -> None:
        async def ping(request: Request) -> JSONResponse:
            return JSONResponse({"ok": True})

        app = Starlette(routes=[Route("/api/ping", ping, methods=["GET"])])
        wrapped = remote_token_middleware(
            app,
            "secret",
            allowed_hosts=["127.0.0.1:9001"],
            allowed_origins=["http://127.0.0.1:9001"],
        )
        remote = TestClient(
            wrapped,
            base_url="http://192.168.1.10:9001",
            client=("192.168.1.10", 50000),
        )
        try:
            self.assertEqual(remote.get("/api/ping").status_code, 421)
            self.assertEqual(
                remote.get(
                    "/api/ping", headers={"Authorization": "Bearer secret"}
                ).status_code,
                200,
            )
            self.assertEqual(
                remote.get(
                    "/api/ping",
                    headers={
                        "Authorization": "Bearer secret",
                        "Origin": "http://evil.example",
                    },
                ).status_code,
                403,
            )
        finally:
            remote.close()

    def test_mesh_routes_allow_token_authenticated_lan_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = FileRegistry(root / "mesh", "gw")
            router = Router(
                registry, DirectoryTransport(root / "inbox"), gateway_id="gw"
            )
            routes = build_mesh_routes(
                router,
                "secret",
                "gw",
                "http://192.168.1.10:9001",
                trusted_hosts=["127.0.0.1:9001"],
                trusted_origins=["http://127.0.0.1:9001"],
            )
            app = Starlette(routes=routes)
            client = TestClient(
                app,
                base_url="http://192.168.1.10:9001",
                client=("192.168.1.10", 50000),
            )
            try:
                self.assertEqual(client.get("/mesh/health").status_code, 401)
                self.assertEqual(
                    client.get(
                        "/mesh/health",
                        headers={"Authorization": "Bearer secret"},
                    ).status_code,
                    200,
                )
            finally:
                client.close()

    def test_advertise_url_warning_only_when_non_loopback_unset(self) -> None:
        with self.assertLogs("server", level="WARNING") as logs:
            warned = server_app._warn_advertise_url_if_needed("0.0.0.0", "")
        self.assertTrue(warned)
        self.assertTrue(any("advertiseUrl" in line for line in logs.output))
        self.assertFalse(
            server_app._warn_advertise_url_if_needed(
                "0.0.0.0", "http://192.168.1.10:9001"
            )
        )
        self.assertFalse(server_app._warn_advertise_url_if_needed("127.0.0.1", ""))


if __name__ == "__main__":
    unittest.main()
