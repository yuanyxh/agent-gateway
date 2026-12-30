"""Regression coverage for deep-review stage 4 and stage 5 fixes."""

from __future__ import annotations


import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from mcp.types import TextContent

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agent_gateway.core import config, settings as core_settings
from agent_gateway.core import embedder as server_embed
from agent_gateway.core.models import DEFAULT_MODEL_ID, index_name, model_tag
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.mcp import server_memory
from agent_gateway.services.edge import routes as server_app
from agent_gateway.services.memory import service as memory_service_module
from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.memory import (
    anchors,
    entities,
    entity_merge,
    fact_relevance,
    hot,
    store,
)
from agent_gateway.services.memory import anchor_recall  # noqa: E402
from agent_gateway.services.mesh.api import build_mesh_routes, remote_token_middleware
from agent_gateway.services.mesh.registry import FileRegistry
from agent_gateway.services.mesh.router import Router
from agent_gateway.services.mesh.transport import DirectoryTransport
from agent_gateway.services.retrieval import rebuild
from agent_gateway.services.summarize import refine as summarize_refine
from agent_gateway.services.summarize import storage as summarize_storage
from agent_gateway.services.summarize import summary_llm
from agent_gateway.services.summarize import summarize as summarize_main
from scripts import check_overfitting, reconcile_memory_facts
from agent_gateway.services.summarize import constants as sum_constants  # noqa: E402
from agent_gateway.services.summarize import summary_llm as sum_llm  # noqa: E402

SLASH_TMP = "/" + "tmp"


ALT_MODEL_ID = "jinaai/jina-embeddings-v2-base-zh"  # overfit-allow: 测试异模型重建路径


def _point(
    point_id: str,
    payload: dict[str, Any],
    vector: list[float] | None = None,
) -> SimpleNamespace:
    point = SimpleNamespace(id=point_id, payload=payload)
    if vector is not None:
        point.vector = vector
    return point


class _UnitEncoder:
    embedding_size = 2

    def __init__(self, fail: bool = False) -> None:
        self.inputs: list[str] = []
        self.fail = fail

    def embed(self, documents: Iterable[str]) -> Iterator[list[float]]:
        docs = list(documents)
        self.inputs.extend(docs)
        if self.fail:
            raise RuntimeError("embed failed")
        for _ in docs:
            yield [0.4, 0.5]


class _Response:
    def __init__(self, status_code: int, body: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self) -> Any:
        return self._body


def _v6_db(path: str, rows: list[tuple[str, str, str, str, str]]) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE memory_edges (
          edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
          from_id TEXT NOT NULL,
          to_id TEXT NOT NULL,
          type TEXT NOT NULL,
          predicate TEXT NOT NULL DEFAULT '',
          weight REAL DEFAULT 1.0,
          created_at TEXT NOT NULL,
          metadata TEXT,
          valid_from TEXT,
          valid_to TEXT,
          supports INTEGER DEFAULT 1,
          contradicts INTEGER DEFAULT 0,
          category TEXT NOT NULL DEFAULT 'other',
          slot TEXT NOT NULL DEFAULT '',
          polarity TEXT NOT NULL DEFAULT '',
          confidence REAL,
          UNIQUE(from_id, to_id, type, predicate)
        );
        PRAGMA user_version=6;
        """
    )
    connection.executemany(
        "INSERT INTO memory_edges (from_id, to_id, type, predicate, created_at, "
        "metadata, valid_from, supports, category, slot, polarity, confidence) "
        "VALUES (?, ?, 'fact', ?, 't', ?, 't', 1, 'other', ?, '', 0.9)",
        rows,
    )
    connection.commit()
    connection.close()


class RebuildStage4Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = rebuild.status()

    def tearDown(self) -> None:
        rebuild._set(**self.state)
        self._tmp.cleanup()

    def _make_collection(
        self,
        client: QdrantClient,
        name: str,
        point_id: int = 1,
        payload: dict[str, Any] | None = None,
    ) -> None:
        client.create_collection(
            name, vectors_config=VectorParams(size=2, distance=Distance.COSINE)
        )
        client.upsert(
            name,
            points=[
                PointStruct(
                    id=point_id,
                    vector=[0.1, 0.2],
                    payload=payload or {"content": "hello"},
                )
            ],
        )

    def test_default_model_cold_rebuild_runs_end_to_end(self) -> None:
        client = QdrantClient(path=str(self.root / "cold"))
        try:
            old_source = index_name("knowledge_base", model_tag(ALT_MODEL_ID))
            self._make_collection(client, old_source, payload={"content": "legacy"})
            self._make_collection(client, "source", payload={"content": "ignored"})
            with (
                mock.patch.object(
                    rebuild, "configured_model_id", return_value=DEFAULT_MODEL_ID
                ),
                mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()),
            ):
                rebuild._run(
                    "cold",
                    DEFAULT_MODEL_ID,
                    client,
                    None,
                    str(self.root),
                    str(self.root / "cache"),
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done")
            result = state["results"][0]
            self.assertEqual(result["target"], "knowledge_base")
            self.assertEqual(result["source"], old_source)
            target_points, _ = client.scroll("knowledge_base")
            assert target_points[0].payload is not None
            self.assertEqual(target_points[0].payload["content"], "legacy")
            source_points, _ = client.scroll(old_source)
            assert source_points[0].payload is not None
            self.assertEqual(source_points[0].payload["content"], "legacy")
        finally:
            client.close()

    def test_non_default_target_all_keeps_old_hot_index(self) -> None:
        cold_client = QdrantClient(path=str(self.root / "cold"))
        hot_qdrant = self.root / "hot"
        hot_qdrant.mkdir()
        live_path = hot_qdrant / "mem0"
        live_client = QdrantClient(path=str(live_path))
        try:
            self._make_collection(
                cold_client, "knowledge_base", payload={"content": "cold"}
            )
            live_client.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
            live_client.upsert(
                "mem0",
                points=[
                    PointStruct(
                        id="00000000-0000-0000-0000-000000000001",
                        vector=[0.1, 0.2],
                        payload={"data": "hot-old"},
                    )
                ],
            )
            hot_store = SimpleNamespace(collection_name="mem0", client=live_client)
            new_model = ALT_MODEL_ID
            with (
                mock.patch.object(
                    rebuild, "configured_model_id", return_value=DEFAULT_MODEL_ID
                ),
                mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()),
            ):
                rebuild._run(
                    "all",
                    new_model,
                    cold_client,
                    hot_store,
                    str(hot_qdrant),
                    str(self.root / "cache"),
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done", state.get("error"))
            hot_result = next(r for r in state["results"] if "target_path" in r)
            self.assertEqual(hot_result["source"], str(live_path))
            self.assertTrue(str(hot_result["target_path"]).endswith("mem0_jinazh768"))
            cold_points, _ = cold_client.scroll("knowledge_base_jinazh768")
            assert cold_points[0].payload is not None
            self.assertEqual(cold_points[0].payload["content"], "cold")
            old_points, _ = cold_client.scroll("knowledge_base")
            assert old_points[0].payload is not None
            self.assertEqual(old_points[0].payload["content"], "cold")
            live_points, _ = live_client.scroll("mem0")
            assert live_points[0].payload is not None
            self.assertEqual(live_points[0].payload["data"], "hot-old")
            target = QdrantClient(path=str(hot_result["target_path"]))
            try:
                new_points, _ = target.scroll("mem0", with_vectors=True)
                assert new_points[0].payload is not None
                self.assertEqual(new_points[0].payload["data"], "hot-old")
                self.assertEqual(new_points[0].vector, [0.4, 0.5])
            finally:
                target.close()
        finally:
            live_client.close()
            cold_client.close()

    def test_cold_source_excludes_target_temp_and_alias(self) -> None:
        client = QdrantClient(path=str(self.root / "source-exclusion"))
        try:
            target = "knowledge_base_jinazh768"
            self._make_collection(client, "knowledge_base", payload={"content": "a"})
            self._make_collection(client, target)
            self._make_collection(client, "knowledge_base__rebuild_dead")
            self._make_collection(client, "knowledge_base_aliased")
            from qdrant_client.models import CreateAlias, CreateAliasOperation

            client.update_collection_aliases(
                [
                    CreateAliasOperation(
                        create_alias=CreateAlias(
                            collection_name="knowledge_base_aliased",
                            alias_name="knowledge_base_alias",
                        )
                    )
                ]
            )
            self.assertEqual(
                rebuild._cold_source_name(client, target), "knowledge_base"
            )
        finally:
            client.close()

    def test_first_rebuild_alias_failure_restores_target(self) -> None:
        client = QdrantClient(path=str(self.root / "rollback"))
        try:
            self._make_collection(client, "old", payload={"content": "old"})
            self._make_collection(client, "new", payload={"content": "new"})
            with mock.patch.object(
                client,
                "update_collection_aliases",
                side_effect=RuntimeError("alias write failed"),
            ):
                with self.assertRaises(RuntimeError):
                    rebuild._replace_collection(client, "old", "new")
            points, _ = client.scroll("old")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
            self.assertFalse(
                [n for n in rebuild._collection_names(client) if "__rebuild_prev_" in n]
            )
        finally:
            client.close()

    def test_run_supports_only_target_as_in_place_source(self) -> None:
        client = QdrantClient(path=str(self.root / "same"))
        try:
            target = "knowledge_base_jinazh768"
            self._make_collection(client, target, payload={"content": "old"})
            with mock.patch.object(rebuild, "_encoder", return_value=_UnitEncoder()):
                rebuild._run(
                    "cold",
                    ALT_MODEL_ID,
                    client,
                    None,
                    str(self.root),
                    str(self.root),
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done", state.get("error"))
            self.assertEqual(state["results"][0]["source"], target)
            points, _ = client.scroll(target)
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
        finally:
            client.close()


class V7MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "memory_graph.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v6_preference_slot_becomes_multi_value_and_keeps_anchor_null(self) -> None:
        _v6_db(
            self.db,
            [
                ("u", "o1", "likes", "{}", "preference"),
                ("u", "o2", "lives", "{}", "residence"),
            ],
        )
        with store.connect(self.db) as connection:
            columns = {
                row[1]: row
                for row in connection.execute("PRAGMA table_info(memory_edges)")
            }
            rows = connection.execute(
                "SELECT slot, functional, anchor_worthy FROM memory_edges ORDER BY edge_id"
            ).fetchall()
        self.assertIn("functional", columns)
        self.assertEqual(rows[0], ("", 0, None))
        self.assertEqual(rows[1], ("residence", None, None))
        self.assertEqual(
            len(list(Path(self._tmp.name).glob("memory_graph.pre-v7-*.sqlite"))), 1
        )

    def test_functional_flag_controls_slot_closing(self) -> None:
        with store.connect(self.db) as connection:
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "likes",
                    "object": "甲",
                    "slot": "preference",
                },
                "m1",
                now="2026-12-01T00:00:00",
            )
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "likes",
                    "object": "乙",
                    "slot": "preference",
                },
                "m2",
                now="2026-12-02T00:00:00",
            )
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "moved",
                    "object": "北京",
                    "slot": "residence",
                    "functional": False,
                },
                "m3",
                now="2026-12-03T00:00:00",
            )
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "moved",
                    "object": "上海",
                    "slot": "residence",
                    "functional": False,
                },
                "m4",
                now="2026-12-04T00:00:00",
            )
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "live_in",
                    "object": "广州",
                    "slot": "residence",
                },
                "m5",
                now="2026-12-05T00:00:00",
            )
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "live_in",
                    "object": "乙城",
                    "slot": "residence",
                },
                "m6",
                now="2026-12-06T00:00:00",
            )
            rows = connection.execute(
                "SELECT predicate, valid_to FROM memory_edges ORDER BY edge_id"
            ).fetchall()
        by_predicate: dict[str, list[str | None]] = {}
        for predicate, valid_to in rows:
            by_predicate.setdefault(predicate, []).append(valid_to)
        self.assertEqual(by_predicate["likes"], [None, None])
        self.assertEqual(by_predicate["moved"], [None, None])
        self.assertEqual(
            sorted(x is None for x in by_predicate["live_in"]), [False, True]
        )

    def test_merge_and_reconcile_respect_multi_value_slots(self) -> None:
        with store.connect(self.db) as connection:
            now = "2026-12-01T00:00:00"
            for eid, name in (
                ("e-src", "旧称"),
                ("e-dst", "新称"),
                ("e-a", "甲"),
                ("e-b", "乙"),
            ):
                connection.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at) VALUES (?, ?, '', '[]', '{}', ?, ?)",
                    (eid, name, now, now),
                )
            for from_id, to_id, slot, functional in (
                ("e-src", "e-a", "preference", 0),
                ("e-dst", "e-b", "preference", 0),
            ):
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "created_at, metadata, valid_from, supports, category, slot, "
                    "polarity, confidence, functional) "
                    "VALUES (?, ?, 'fact', 'likes', ?, '{\"evidence\": []}', ?, 1, "
                    "'preference', ?, '', 0.9, ?)",
                    (from_id, to_id, now, now, slot, functional),
                )
            connection.commit()
        entity_merge.merge_entities("e-src", "e-dst", db_path=self.db)
        with store.connect(self.db) as connection:
            active = connection.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id='e-dst' "
                "AND valid_to IS NULL"
            ).fetchone()[0]
            self.assertEqual(active, 2)
            self.assertEqual(
                reconcile_memory_facts._resolve_subject_conflicts(
                    connection, "e-dst", "2026-12-02T00:00:00"
                ),
                0,
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                "created_at, metadata, valid_from, supports, category, slot, "
                "polarity, confidence, functional) "
                "VALUES ('e-dst', 'e-x', 'fact', 'live', 't', '{}', 't', 1, "
                "'profile', 'preference', '', 0.9, 0), "
                "('e-dst', 'e-y', 'fact', 'live', 't', '{}', 't', 1, "
                "'profile', 'preference', '', 0.9, 0)"
            )
            self.assertEqual(
                reconcile_memory_facts._resolve_subject_conflicts(
                    connection, "e-dst", "2026-12-02T00:00:00"
                ),
                0,
            )


class SummarizeStage4Tests(unittest.TestCase):
    def test_failure_and_terminal_skip_semantics(self) -> None:
        stats = {
            "groups_total": 4,
            "ok": 0,
            "dup_skip": 0,
            "too_short": 1,
            "too_low_quality": 1,
            "kw_fail": 1,
            "gen_fail": 1,
            "failed_groups": 1,
            "completed": 3,
        }
        self.assertFalse(summarize_main._all_groups_written([], stats))
        stats["gen_fail"] = 0
        stats["failed_groups"] = 0
        stats["completed"] = 4
        self.assertTrue(summarize_main._all_groups_written([], stats))
        self.assertFalse(
            summarize_main._all_groups_written(
                [{"written": True, "cold_synced": False}],
                {"groups_total": 1, "completed": 1, "failed_groups": 0},
            )
        )

    def test_refine_kw_fail_is_terminal_but_gen_fail_retries(self) -> None:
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
                        "keywords": [],
                        "keyword_status": "empty",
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
            mock.patch.object(summarize_refine, "write_error_log"),
        ):
            _, stats = summarize_refine._run_refine([{"topic": "t", "facts": "f"}], "")
        self.assertEqual(stats["kw_empty"], 1)
        self.assertEqual(stats["failed_groups"], 0)
        self.assertEqual(stats["completed"], 1)

        with (
            mock.patch.object(sum_constants, "extracts_dir", return_value=Path("/tmp")),
            mock.patch.object(
                summarize_refine, "_existing_extract_tops", return_value=set()
            ),
            mock.patch.object(
                summarize_refine,
                "_resolve_group_targets",
                return_value={0: {"keywords": ["k"], "hits": [], "target": None}},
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
            mock.patch.object(summarize_refine, "_decide_merge", return_value=None),
            mock.patch.object(summarize_refine, "_gen_new", return_value=None),
            mock.patch.object(summarize_refine, "write_error_log"),
        ):
            _, stats = summarize_refine._run_refine([{"topic": "t", "facts": "f"}], "")
        self.assertEqual(stats["gen_fail"], 1)
        self.assertEqual(stats["failed_groups"], 1)

    def test_main_cold_failure_blocks_then_retry_marks_processed(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="summarize-stage4-"))
        extracts = root / "Extracts"
        extracts.mkdir()
        cache_home = root / "home"
        cache_home.mkdir()
        sync_db = root / "cold_sync.sqlite"
        marked: list[list[str]] = []

        def make_write() -> list[dict[str, Any]]:
            return [
                {
                    "topic": "t",
                    "action": "new",
                    "dir": "",
                    "title": "标题",
                    "content": "这是一段足够长的摘要正文内容",
                }
            ]

        def stats() -> dict[str, Any]:
            return {"groups_total": 1, "ok": 1, "completed": 1, "failed_groups": 0}

        def run_main(response: _Response) -> None:
            with (
                mock.patch.object(sum_llm, "is_llm_configured", return_value=True),
                mock.patch.object(
                    summarize_main, "_acquire_single_instance", return_value=True
                ),
                mock.patch.object(
                    summarize_main, "_throttle_ai_run", return_value=True
                ),
                mock.patch.object(summarize_main, "_mark_run_success"),
                mock.patch.object(summarize_main, "_print_report_v2"),
                mock.patch.object(summarize_main, "git_commit", return_value=True),
                mock.patch.object(summarize_main, "_run_phase3", return_value={}),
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
                    side_effect=lambda groups, tree: (make_write(), stats()),
                ),
                mock.patch.object(
                    summarize_main,
                    "_mark_processed",
                    side_effect=lambda ids: marked.append(list(ids)),
                ),
                mock.patch.object(sum_constants, "extracts_dir", return_value=extracts),
                mock.patch.object(sum_constants, "extracts_dir", return_value=extracts),
                mock.patch.object(sum_constants, "extracts_dir", return_value=extracts),
                mock.patch.object(sum_constants, "cold_sync_db", return_value=sync_db),
                mock.patch.object(
                    sum_constants, "gateway_home_dir", return_value=cache_home
                ),
                mock.patch.object(summary_llm._HTTP, "post", return_value=response),
            ):
                summarize_main.main()

        def pending() -> list[dict[str, Any]]:
            with mock.patch.object(sum_constants, "cold_sync_db", return_value=sync_db):
                return summarize_storage.pending_cold_syncs()

        try:
            run_main(_Response(500, text="cold unavailable"))
            self.assertEqual(marked, [])
            self.assertTrue((extracts / "标题.md").is_file())
            self.assertEqual(len(pending()), 1)

            run_main(_Response(200, body={"success": True}))
            self.assertEqual(marked, [["m1"]])
            self.assertEqual(pending(), [])
        finally:
            for path in sorted(root.rglob("*"), reverse=True):
                if path.is_file() or path.is_symlink():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
            root.rmdir()


class EntitiesStage4Tests(unittest.TestCase):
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

    def test_reopen_filters_retired_evidence_and_archives_closed_flags(self) -> None:
        fact = {"subject": "用户", "predicate": "likes", "object": "茶"}
        with store.connect(self.db) as connection:
            self._node(connection, "m1")
            self._node(connection, "m2")
            self._node(connection, "m3")
            entities.merge_fact(connection, fact, "m1", now="2026-12-01T00:00:00")
            entities.merge_fact(connection, fact, "m2", now="2026-12-02T00:00:00")
            connection.execute(
                "UPDATE memory_nodes SET status='superseded' WHERE node_id IN ('m1','m2')"
            )
        entities.reconcile_superseded_memories(
            ["m1", "m2"],
            db_path=self.db,
            now="2026-12-03T00:00:00",
            reason="superseded",
        )
        with store.connect(self.db) as connection:
            closed = connection.execute(
                "SELECT valid_to FROM memory_edges WHERE type='fact'"
            ).fetchone()[0]
            self.assertIsNotNone(closed)
            entities.merge_fact(connection, fact, "m3", now="2026-12-04T00:00:00")
            row = connection.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges "
                "WHERE type='fact'"
            ).fetchone()
        meta = json.loads(row[2])
        self.assertIsNone(row[0])
        self.assertEqual(row[1], 1)
        self.assertEqual(meta["evidence"], ["m3"])
        self.assertNotIn("closed_reason", meta)
        self.assertNotIn("closed_at", meta)
        self.assertNotIn("superseded_memory_ids", meta)
        self.assertEqual(meta["reopen_count"], 1)
        self.assertEqual(meta["reopen_history"][-1]["inactive_evidence"], ["m1", "m2"])

    def test_set_memory_status_active_restores_fact_evidence(self) -> None:
        fact = {"subject": "用户", "predicate": "likes", "object": "茶"}
        with store.connect(self.db) as connection:
            self._node(connection, "m1")
            self._node(connection, "m2")
            entities.merge_fact(connection, fact, "m1", now="2026-12-01T00:00:00")
            entities.merge_fact(connection, fact, "m2", now="2026-12-02T00:00:00")
            connection.execute(
                "UPDATE memory_nodes SET status='deleted' WHERE node_id IN ('m1','m2')"
            )
        entities.reconcile_superseded_memories(
            ["m1", "m2"], db_path=self.db, now="2026-12-03T00:00:00", reason="deleted"
        )
        fake_hot = mock.Mock()
        fake_hot.get.return_value = {
            "metadata": {"status": "deleted", core_settings.PROCESSED_FIELD: 0}
        }
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=fake_hot),
            mock.patch.object(hot, "_update_metadata", return_value=True),
            mock.patch.object(hot, "_mark_cold_stale", return_value=0),
        ):
            result = hot.set_memory_status(["m1"], "active", db_path=self.db)
        self.assertEqual(result["updated"], 1)
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges WHERE type='fact'"
            ).fetchone()
        meta = json.loads(row[2])
        self.assertIsNone(row[0])
        self.assertEqual(row[1], 1)
        self.assertEqual(meta["evidence"], ["m1"])
        self.assertIn("reopen_history", meta)

    def test_hot_status_reconcile_failure_is_recorded_without_failing_write(
        self,
    ) -> None:
        fact = {"subject": "用户", "predicate": "likes", "object": "茶"}
        with store.connect(self.db) as connection:
            self._node(connection, "m1")
            entities.merge_fact(connection, fact, "m1", now="2026-12-01T00:00:00")
        fake_hot = mock.Mock()
        fake_hot.get.return_value = {"metadata": {core_settings.STATUS_FIELD: "active"}}
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=fake_hot),
            mock.patch.object(hot, "_update_metadata", return_value=True),
            mock.patch.object(hot, "_mark_cold_stale", return_value=0),
            mock.patch.object(
                entities,
                "reconcile_superseded_memories",
                side_effect=RuntimeError("graph locked"),
            ),
        ):
            result = hot.set_memory_status(["m1"], "deleted", db_path=self.db)
        self.assertEqual(result["updated"], 1)
        pending = entities.pending_reconciles(self.db)
        self.assertEqual([item["memory_id"] for item in pending], ["m1"])
        self.assertEqual(pending[0]["reason"], "deleted")

    def test_entity_merge_rebuilds_active_evidence_and_cleans_closed_flags(
        self,
    ) -> None:
        now = "2026-12-01T00:00:00"
        with store.connect(self.db) as connection:
            self._node(connection, "a1")
            self._node(connection, "a2", "superseded")
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at) VALUES "
                "('s','源','', '[]','{}',?,?), ('t','目标','','[]','{}',?,?), "
                "('o','对象','','[]','{}',?,?)",
                (now, now, now, now, now, now),
            )
            closed_meta = json.dumps(
                {
                    "evidence": ["a1", "a2"],
                    "closed_reason": "superseded_evidence",
                    "closed_at": now,
                    "superseded_memory_ids": ["a2"],
                    "superseded_evidence": ["a2"],
                }
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
                "created_at, metadata, valid_from, valid_to, supports, contradicts, "
                "category, slot, polarity, confidence) "
                "VALUES ('t','o','fact','p',1,?,?,?, ?,5,0,'','','',0.9), "
                "('s','o','fact','p',1,?,'{\"evidence\": [\"a1\", \"a2\"]}',?, NULL, "
                "4,0,'','','',0.9)",
                (now, closed_meta, now, now, now, now),
            )
            connection.commit()
        entity_merge.merge_entities("s", "t", db_path=self.db)
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT supports, metadata, valid_to FROM memory_edges "
                "WHERE from_id='t' AND to_id='o' AND predicate='p'"
            ).fetchone()
        meta = json.loads(row[1])
        self.assertIsNone(row[2])
        self.assertEqual(row[0], 1)
        self.assertEqual(meta["evidence"], ["a1"])
        for key in (
            "closed_reason",
            "closed_at",
            "superseded_memory_ids",
            "superseded_evidence",
        ):
            self.assertNotIn(key, meta)

    def test_reconcile_and_anchor_chunk_helpers_cover_large_ids(self) -> None:
        self.assertEqual(
            [
                len(chunk)
                for chunk in reconcile_memory_facts._chunks(
                    [str(i) for i in range(1201)]
                )
            ],
            [500, 500, 201],
        )
        self.assertEqual(
            [
                len(chunk)
                for chunk in anchors._sql_chunks([str(i) for i in range(1001)])
            ],
            [500, 500, 1],
        )
        with store.connect(self.db) as connection:
            for index in range(503):
                connection.execute(
                    "INSERT INTO memory_nodes "
                    "(node_id, layer, type, status, content_hash, title, source_file, "
                    "created_at, updated_at, metadata) VALUES "
                    "(?, 'hot', '', 'active', ?, ?, '', 't', 't', '{}')",
                    (f"n{index}", str(index), f"n{index}"),
                )
        with store.connect(self.db) as connection:
            statuses = entities._node_statuses(
                connection, [f"n{i}" for i in range(503)]
            )
        self.assertEqual(len(statuses), 503)


class LoopbackSecurityTests(unittest.TestCase):
    def test_derive_remote_security_covers_loopback_hosts_and_ipv6(self) -> None:
        hosts, origins = server_app._derive_remote_security(
            "http://127.0.0.1:9001", "127.0.0.1", 9001
        )
        for host in ("127.0.0.1:9001", "localhost:9001", "[::1]:9001"):
            self.assertIn(host, hosts)
            self.assertIn(f"http://{host}", origins)
        hosts6, origins6 = server_app._derive_remote_security(
            "http://[::1]:9001", "::1", 9001
        )
        self.assertIn("[::1]:9001", hosts6)
        self.assertIn("http://[::1]:9001", origins6)
        self.assertFalse(any("[[::1]]" in item for item in hosts6 + origins6))

    def test_loopback_middleware_requires_trusted_host_and_origin(self) -> None:
        async def ping(request: Request) -> JSONResponse:
            return JSONResponse({"ok": True})

        app = Starlette(routes=[Route("/api/ping", ping, methods=["GET"])])
        hosts = ["127.0.0.1:9001", "localhost:9001"]
        origins = ["http://127.0.0.1:9001", "http://localhost:9001"]
        wrapped = remote_token_middleware(
            app, "", allowed_hosts=hosts, allowed_origins=origins
        )
        local = TestClient(
            wrapped,
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        )
        remote = TestClient(wrapped, base_url="http://127.0.0.1:9001")
        try:
            self.assertEqual(local.get("/api/ping").status_code, 200)
            self.assertEqual(
                local.get(
                    "/api/ping", headers={"Host": "evil.example:9001"}
                ).status_code,
                421,
            )
            self.assertEqual(
                local.get(
                    "/api/ping", headers={"Origin": "http://evil.example"}
                ).status_code,
                403,
            )
            self.assertEqual(remote.get("/api/ping").status_code, 401)
            token_wrapped = remote_token_middleware(
                app, "secret", allowed_hosts=hosts, allowed_origins=origins
            )
            token_remote = TestClient(token_wrapped, base_url="http://127.0.0.1:9001")
            try:
                self.assertEqual(token_remote.get("/api/ping").status_code, 401)
                self.assertEqual(
                    token_remote.get(
                        "/api/ping", headers={"Authorization": "Bearer secret"}
                    ).status_code,
                    200,
                )
            finally:
                token_remote.close()
        finally:
            local.close()
            remote.close()

    def test_mesh_routes_apply_trusted_host_origin_to_local_requests(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="mesh-stage4-"))
        try:
            registry = FileRegistry(root / "mesh", "gw")
            router = Router(
                registry, DirectoryTransport(root / "inbox"), gateway_id="gw"
            )
            routes = build_mesh_routes(
                router,
                "",
                "gw",
                "http://127.0.0.1:9001",
                trusted_hosts=["127.0.0.1:9001"],
                trusted_origins=["http://127.0.0.1:9001"],
            )
            client = TestClient(
                Starlette(routes=routes),
                base_url="http://127.0.0.1:9001",
                client=("127.0.0.1", 50000),
            )
            try:
                self.assertEqual(client.get("/mesh/health").status_code, 200)
                self.assertEqual(
                    client.get(
                        "/mesh/health", headers={"Host": "evil.example:9001"}
                    ).status_code,
                    401,
                )
                self.assertEqual(
                    client.get(
                        "/mesh/health", headers={"Origin": "http://evil.example"}
                    ).status_code,
                    401,
                )
            finally:
                client.close()
        finally:
            for path in sorted(root.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
            if root.exists():
                root.rmdir()


class RecentMemoriesTests(unittest.TestCase):
    def test_scroll_returns_more_than_5000_and_skips_bad_records(self) -> None:
        now = datetime.now().isoformat()
        points = [
            _point(
                f"m{i}",
                {"data": f"row {i}", "created_at": now, "status": "active"},
            )
            for i in range(5001)
        ]
        points.append(_point("bad", {"data": "bad", "created_at": "not-a-date"}))
        points.append(
            _point(
                "hidden",
                {"data": "hidden", "created_at": now, "status": "deleted"},
            )
        )

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            def scroll(self, **kwargs: Any) -> tuple[list[SimpleNamespace], int | None]:
                self.calls += 1
                offset = int(kwargs.get("offset") or 0)
                limit = int(kwargs.get("limit") or 1000)
                page = points[offset : offset + limit]
                next_offset = offset + limit if offset + limit < len(points) else None
                return page, next_offset

        store_obj = SimpleNamespace(
            client=Client(),
            collection_name="mem0",
            _create_filter=lambda filters: None,
        )
        hot = SimpleNamespace(vector_store=store_obj, get_all=lambda **kwargs: [])
        runtime: Any = SimpleNamespace(get_hot_memory=lambda: hot)
        service = memory_service_module.MemoryService(
            TenantContext.default_local(),
            runtime,
        )
        payload = service._recent_memories_payload(since_str="", limit=100, offset=0)
        self.assertEqual(payload["total"], 5001)
        self.assertEqual(payload["count"], 100)
        self.assertTrue(payload["has_more"])
        self.assertEqual(payload["next_offset"], 100)
        self.assertEqual(payload["remaining"], 4901)
        self.assertEqual(payload["invalid_created_at"], 1)
        self.assertEqual(payload["paging"]["mode"], "scroll")
        tail = service._recent_memories_payload(since_str="", limit=100, offset=5000)
        self.assertEqual(tail["count"], 1)
        self.assertFalse(tail["has_more"])

    def test_recent_memories_tolerates_bad_created_at_with_log(self) -> None:
        now = (datetime.now() - timedelta(hours=1)).isoformat()
        hot = SimpleNamespace(
            vector_store=SimpleNamespace(
                client=SimpleNamespace(
                    scroll=lambda **kwargs: (
                        [
                            _point("ok", {"data": "a", "created_at": now}),
                            _point("bad", {"data": "b", "created_at": "bad"}),
                        ],
                        None,
                    )
                ),
                collection_name="mem0",
            )
        )
        runtime: Any = SimpleNamespace(get_hot_memory=lambda: hot)
        service = memory_service_module.MemoryService(
            TenantContext.default_local(),
            runtime,
        )
        with self.assertLogs("server", level="WARNING") as logs:
            payload = service._recent_memories_payload()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["invalid_created_at"], 1)
        self.assertTrue(any("invalid created_at" in line for line in logs.output))


class _Stage4FakeReranker:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores

    def score_pairs(self, query_text: str, texts: list[str]) -> list[float]:
        result: list[float] = []
        for text in texts:
            score = -1.0
            for marker, value in self.scores.items():
                if marker in text:
                    score = value
            result.append(score)
        return result


class AnchorTruncationStage4Tests(unittest.TestCase):
    def _facts(self) -> list[dict[str, Any]]:
        return [
            {
                "edge_id": i,
                "predicate": f"p{i}",
                "object": f"o{i}",
                "evidence_count": 1,
                "confidence": 0.8,
                "valid_from": "2026-12-01T00:00:00",
            }
            for i in range(1, 6)
        ]

    def test_relevance_filtered_is_separate_from_remaining_and_reasons(self) -> None:
        facts = self._facts()
        meta: dict[str, Any] = {}
        reranker = _Stage4FakeReranker({"p1 ": 3.0, "p2 ": 2.0})
        with mock.patch.object(
            fact_relevance.rerank, "get_reranker", return_value=reranker
        ):
            selected, degraded = anchor_recall.select_relevant_facts(
                facts, "查询", limit=1, meta=meta
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1])
        self.assertEqual(meta["relevance_filtered"], 3)
        self.assertEqual(meta["limit_remaining"], 1)
        self.assertEqual(meta["facts_remaining"], 1)
        self.assertEqual(meta["relevance"]["rerank_positive"], 2)
        self.assertEqual(meta["relevance"]["filtered"], 3)

    def test_recall_meta_aggregates_related_and_multi_reasons(self) -> None:
        profile = {
            "entity_id": "e1",
            "name": "用户",
            "facts": self._facts(),
            "memories": [],
            "related": [{"entity_id": "e2"}],
            "related_truncated": True,
            "related_remaining": 2,
            "unjudged_count": 0,
        }
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = str(Path(tmp.name) / "g.sqlite")
        with store.connect(db):
            pass
        meta: dict[str, Any] = {}
        reranker = _Stage4FakeReranker({"p1 ": 3.0, "p2 ": 2.0})
        with (
            mock.patch.object(
                anchors,
                "resolve_anchors",
                return_value=[
                    {
                        "entity_id": "e1",
                        "name": "用户",
                        "matched_alias": "我",
                        "match_kind": "alias",
                        "score": 1.0,
                    }
                ],
            ),
            mock.patch.object(anchors, "anchor_profile", return_value=profile),
            mock.patch.object(
                config, "memory_anchors_recall_max_facts", return_value=1
            ),
            mock.patch.object(server_embed, "embed_texts", return_value=[]),
            mock.patch.object(
                fact_relevance.rerank, "get_reranker", return_value=reranker
            ),
        ):
            anchor_recall.recall_anchors(
                "我", fuzzy=False, query_text="查询", db_path=db, meta=meta
            )
        self.assertEqual(meta["relevance_filtered"], 3)
        self.assertEqual(meta["limit_remaining"], 1)
        self.assertEqual(meta["facts_remaining"], 1)
        self.assertEqual(meta["related_truncated"], True)
        self.assertEqual(meta["related_remaining"], 2)
        self.assertEqual(meta["remaining"], 3)
        self.assertEqual(set(meta["truncated_by"].split(",")), {"limit", "relevance"})
        self.assertEqual(meta["relevance_engine"], "reranker")
        self.assertFalse(meta["relevance_degraded"])
        self.assertEqual(meta["relevance"]["anchors"][0]["anchor"], "用户")

    def test_server_recall_payload_exposes_multiple_truncation_reasons(self) -> None:
        class FakePipeline:
            def run_query(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                return {
                    "results": [],
                    "related": [],
                    "candidates": [],
                    "status": "empty",
                    "filtered": 0,
                    "errors": [],
                    "trace_id": "t",
                }

        def fake_recall(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
            meta = kwargs.get("meta")
            assert isinstance(meta, dict)
            meta.update(
                {
                    "relevance_filtered": 2,
                    "related_truncated": True,
                    "related_remaining": 1,
                    "facts_remaining": 0,
                    "limit_remaining": 0,
                    "remaining": 1,
                    "truncated": True,
                    "relevance": {
                        "engine": "reranker",
                        "degraded": False,
                        "anchors": [],
                    },
                }
            )
            return [], 0

        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_recall_tools,
                "_build_recall_pipeline",
                return_value=FakePipeline(),
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(config, "memory_anchors_fuzzy_match", return_value=False),
            mock.patch.object(
                server_recall_tools, "memory_neuron_eval_freeze", return_value=True
            ),
            mock.patch.object(anchor_recall, "recall_anchors", side_effect=fake_recall),
        ):

            async def call_recall() -> list[TextContent]:
                return await server_recall_tools._handle_recall(
                    {"keywords": ["x"], "max_chars": 24000}
                )

            with bind_tenant_context(TenantContext.default_local()):
                blocks = asyncio.run(call_recall())
        payload = json.loads(blocks[0].text)
        self.assertEqual(payload["truncated_by"], "limit,relevance")
        self.assertEqual(payload["remaining"], 1)
        self.assertNotIn("anchors_relevance", payload)
        self.assertIn("Local relevance selection", payload["truncation_hint"])
        self.assertIn("Increase anchor fact/related limits", payload["truncation_hint"])


class AnchorBackfillStage4Tests(unittest.TestCase):
    def test_v6_upgrade_without_rejudge_keeps_facts_unjudged(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = str(Path(tmp.name) / "memory_graph.sqlite")
        _v6_db(db, [("old-from", "old-to", "likes", "{}", "preference")])
        with store.connect(db) as connection:
            connection.execute(
                "UPDATE memory_edges SET anchor_worthy=NULL, functional=0, slot=''"
            )
        anchors.ensure_default_anchors("u", db_path=db, refresh_embedding=False)
        self_id = anchors.canonical_entity_id("用户")
        with store.connect(db) as connection:
            entities.merge_fact(
                connection,
                {
                    "subject": "用户",
                    "predicate": "likes",
                    "object": "青禾",
                    "category": "preference",
                },
                "m1",
                now="2026-12-01T00:00:00",
            )
            connection.execute(
                "INSERT OR IGNORE INTO entities (entity_id, name, type, aliases, "
                "metadata, created_at, updated_at) "
                "VALUES ('e1','用户','person','[]','{}','t','t')"
            )
            connection.execute(
                "INSERT OR IGNORE INTO anchors (entity_id, kind, owner_user_id, priority, "
                "status, protected, implicit, use_count, created_at, updated_at, "
                "metadata) VALUES (?, 'person', 'u', 10, 'active', 1, 1, 0, 't', 't', '{}')",
                (self_id,),
            )
            connection.execute(
                "UPDATE memory_edges SET from_id=?, anchor_worthy=NULL, "
                "slot='preference', functional=0 WHERE type='fact'",
                (self_id,),
            )
        stats = store.anchor_judgment_stats(db)
        self.assertEqual(stats["unjudged"], 2)
        self.assertTrue(stats["needs_backfill"])
        profile = anchors.anchor_profile("用户", user_id="u", db_path=db)
        assert profile is not None
        self.assertEqual(profile["facts"], [])
        self.assertEqual(profile["unjudged_count"], 2)
        meta: dict[str, Any] = {}
        with self.assertLogs("server", level="WARNING") as logs:
            anchor_recall.recall_anchors(
                "我",
                user_id="u",
                fuzzy=False,
                query_text="",
                db_path=db,
                meta=meta,
            )
        self.assertTrue(any("anchor_worthy" in line for line in logs.output))
        joined = "\n".join(logs.output)
        self.assertIn(
            "automatic rejudge will process them with bounded retry/backoff", joined
        )
        self.assertIn("ratio=", joined)
        self.assertNotIn("backfill_memory_facts.py", joined)
        self.assertTrue(meta["anchor_backfill_required"])
        self.assertEqual(meta["unjudged_fact_count"], 2)


class AnchorWarningCopyTests(unittest.TestCase):
    def test_startup_warning_points_to_auto_rejudge(self) -> None:
        with self.assertLogs("server", level="WARNING") as logs:
            server_app._warn_unjudged_facts(
                {"unjudged": 57, "total": 39552, "ratio": 0.0014}
            )
        joined = "\n".join(logs.output)
        self.assertIn(
            "[anchors] anchor_worthy is NULL for 57/39552 active fact edges "
            "(ratio=0.0014); automatic rejudge will process them with "
            "bounded retry/backoff",
            joined,
        )
        self.assertNotIn("backfill_memory_facts.py", joined)


class TestIsolationTests(unittest.TestCase):
    def test_import_tests_overrides_external_production_paths(self) -> None:
        env = dict(os.environ)
        env["GATEWAY_HOME"] = f"{SLASH_TMP}/fake-production-home"
        env["QDRANT_PATH"] = f"{SLASH_TMP}/fake-production-home/qdrant"
        env.pop("AGENT_GATEWAY_TEST_HOME", None)
        env.pop("AGENT_GATEWAY_TEST_QDRANT_PATH", None)
        code = (
            "import json, os, tests; "
            "print(json.dumps({'home': os.environ['GATEWAY_HOME'], "
            "'qdrant': os.environ['QDRANT_PATH']}))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertNotEqual(data["home"], f"{SLASH_TMP}/fake-production-home")
        self.assertNotEqual(data["qdrant"], f"{SLASH_TMP}/fake-production-home/qdrant")

    def test_direct_test_script_entry_uses_isolation(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="direct-test-entry-"))
        try:
            tests_dir = root / "tests"
            tests_dir.mkdir()
            script = tests_dir / "test_probe.py"
            script.write_text(
                "import os\nprint(os.environ['GATEWAY_HOME'])\nprint(os.environ['QDRANT_PATH'])\n",
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["GATEWAY_HOME"] = f"{SLASH_TMP}/fake-production-home"
            env["QDRANT_PATH"] = f"{SLASH_TMP}/fake-production-home/qdrant"
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            env.pop("AGENT_GATEWAY_TEST_HOME", None)
            env.pop("AGENT_GATEWAY_TEST_QDRANT_PATH", None)
            out = subprocess.run(
                [sys.executable, str(script)],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            lines = out.stdout.strip().splitlines()
            self.assertNotEqual(lines[-2], f"{SLASH_TMP}/fake-production-home")
            self.assertNotEqual(lines[-1], f"{SLASH_TMP}/fake-production-home/qdrant")
        finally:
            for path in sorted(root.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
            root.rmdir()


class OverfittingCheckerTests(unittest.TestCase):
    def _scan(
        self, root: Path, rel: str, content: str, terms: tuple[str, ...] = ()
    ) -> list[check_overfitting.Finding]:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        report = check_overfitting.ScanReport()
        check_overfitting.scan_file(str(root), str(path), list(terms), report)
        return report.findings

    def test_p0_cannot_be_suppressed_by_allow_comment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_path = "/".join(
                ["", "Users", "realperson", "Documents", "demo-workspace", "a"]
            )
            findings = self._scan(
                root,
                "tests/test_p0.py",
                f"x = '{bad_path}'  # overfit-allow: ok\n",
            )
            self.assertTrue(
                any(f.severity == "P0" and f.kind == "personal-path" for f in findings)
            )
            findings = self._scan(
                root,
                "prompts/p.txt",
                "use gpt-4o  # overfit-allow: ok\n",
            )
            self.assertTrue(
                any(
                    f.severity == "P0" and f.kind == "model-in-prompt" for f in findings
                )
            )

    def test_allow_only_applies_to_same_line_and_source_config_models_are_checked(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            findings = self._scan(
                root,
                "src/agent_gateway/x.py",
                "# overfit-allow: previous line\nvalue = 'gpt-4o'\n",
            )
            self.assertTrue(any(f.kind == "model-in-source" for f in findings))
            findings = self._scan(
                root,
                "src/agent_gateway/y.py",
                "value = 'gpt-4o'  # overfit-allow: same line\n",
            )
            self.assertFalse(any(f.kind == "model-in-source" for f in findings))
            findings = self._scan(
                root,
                "config/app.yaml",
                "model: claude-sonnet-4\n",  # overfit-allow: 测试配置模型检查样本
            )
            self.assertTrue(any(f.kind == "model-in-config" for f in findings))
            (root / "scripts").mkdir()
            (root / check_overfitting.MODEL_WHITELIST_CONTRACT).write_text(
                json.dumps({"paths": {"src/agent_gateway/w.py": "registry"}}),
                encoding="utf-8",
            )
            findings = self._scan(
                root,
                "src/agent_gateway/w.py",
                "MODEL = 'gpt-4o'\n",  # overfit-allow: 测试白名单样本
            )
            self.assertFalse(any(f.kind == "model-in-source" for f in findings))


if __name__ == "__main__":
    unittest.main()
