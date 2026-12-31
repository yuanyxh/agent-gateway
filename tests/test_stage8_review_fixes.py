"""Regression coverage for task 7 review fixes (stage 8)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from typing import Any
from unittest import mock

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from agent_gateway.core import settings as core_settings
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import JsonValue, require_object
from agent_gateway.core.models import DEFAULT_MODEL_ID
from agent_gateway.services.edge.app import build_asgi as mcp_server_build_asgi
from agent_gateway.services.edge import routes as server_app
from agent_gateway.services.memory import entities
from agent_gateway.services.memory import hot as memory_hot
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.mesh.api import remote_token_middleware
from agent_gateway.services.retrieval import rebuild
from agent_gateway.services.summarize import refine as summarize_refine
from agent_gateway.services.summarize import storage as summarize_storage
from agent_gateway.services.summarize import summarize as summarize_main
from agent_gateway.services.summarize import constants as sum_constants  # noqa: E402

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def _payload(response: Any) -> dict[str, JsonValue]:
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return require_object(json.loads(line[5:].strip()), "sse")
        raise AssertionError("no SSE data event")
    return require_object(response.json(), "response")


def _mcp_app(
    token: str,
    *,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> ASGIApp:
    hosts = allowed_hosts or ["127.0.0.1:9001"]
    origins = allowed_origins or ["http://127.0.0.1:9001"]
    app = mcp_server_build_asgi(
        Starlette(),
        allow_remote=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    return remote_token_middleware(
        app, token, allowed_hosts=hosts, allowed_origins=origins
    )


class McpRemoteTokenTests(unittest.TestCase):
    def test_mcp_paths_allow_token_lan_host_and_reject_non_token_or_evil_origin(
        self,
    ) -> None:
        for path in ("/", "/mcp"):
            with self.subTest(path=path):
                app = _mcp_app("secret")
                remote = TestClient(
                    app,
                    base_url="http://192.168.1.10:9001",
                    client=("192.168.1.10", 50000),
                )
                with remote:
                    ok = remote.post(
                        path,
                        json=INITIALIZE,
                        headers={**ACCEPT, "Authorization": "Bearer secret"},
                    )
                    self.assertEqual(ok.status_code, 401, ok.text)
                    self.assertIn(
                        ok.json()["error_code"], {"unauthorized", "invalid_token"}
                    )
                    no_token = remote.post(path, json=INITIALIZE, headers=ACCEPT)
                    self.assertEqual(no_token.status_code, 421)
                    evil_origin = remote.post(
                        path,
                        json=INITIALIZE,
                        headers={
                            **ACCEPT,
                            "Authorization": "Bearer secret",
                            "Origin": "http://evil.example",
                        },
                    )
                    self.assertEqual(evil_origin.status_code, 403)

    def test_lan_host_allowlisted_without_token_is_unauthorized(self) -> None:
        hosts = ["127.0.0.1:9001", "192.168.1.10:9001"]
        origins = ["http://127.0.0.1:9001", "http://192.168.1.10:9001"]
        app = _mcp_app("secret", allowed_hosts=hosts, allowed_origins=origins)
        remote = TestClient(
            app,
            base_url="http://192.168.1.10:9001",
            client=("192.168.1.10", 50000),
        )
        with remote:
            response = remote.post("/mcp", json=INITIALIZE, headers=ACCEPT)
        self.assertEqual(response.status_code, 401)

    def test_loopback_still_rejects_evil_host_and_origin(self) -> None:
        app = _mcp_app("")
        local = TestClient(
            app,
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        )
        with local:
            ok = local.post("/mcp", json=INITIALIZE, headers=ACCEPT)
            self.assertEqual(ok.status_code, 200, ok.text)
            bad_host = local.post(
                "/mcp",
                json=INITIALIZE,
                headers={**ACCEPT, "Host": "evil.example:9001"},
            )
            self.assertEqual(bad_host.status_code, 421)
            bad_origin = local.post(
                "/mcp",
                json=INITIALIZE,
                headers={**ACCEPT, "Origin": "http://evil.example"},
            )
            self.assertEqual(bad_origin.status_code, 403)


class AdvertiseUrlValidationTests(unittest.TestCase):
    def test_scheme_required_and_invalid_value_is_ignored_with_warning(self) -> None:
        self.assertEqual(server_app._valid_advertise_url("192.168.1.10:9001"), "")
        self.assertEqual(
            server_app._valid_advertise_url("http://192.168.1.10:9001"),
            "http://192.168.1.10:9001",
        )
        with self.assertLogs("server", level="WARNING") as logs:
            warned = server_app._warn_advertise_url_if_needed(
                "0.0.0.0", "192.168.1.10:9001"
            )
        self.assertTrue(warned)
        self.assertTrue(any("invalid" in line for line in logs.output))
        hosts, _ = server_app._derive_remote_security(
            "192.168.1.10:9001", "0.0.0.0", 9001
        )
        self.assertNotIn("192.168.1.10:9001", hosts)
        self.assertIn("127.0.0.1:9001", hosts)
        hosts_ok, origins_ok = server_app._derive_remote_security(
            "http://192.168.1.10:9001", "0.0.0.0", 9001
        )
        self.assertIn("192.168.1.10:9001", hosts_ok)
        self.assertIn("http://192.168.1.10:9001", origins_ok)


class HotSourceProbeTests(unittest.TestCase):
    def test_plain_mem0_dir_is_not_initialized_as_qdrant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "mem0_aaa_plain"
            plain.mkdir()
            (plain / "keep.txt").write_text("x", encoding="utf-8")
            with self.assertRaises(ValueError):
                rebuild._hot_source_path(str(root), "mem0", model_id=DEFAULT_MODEL_ID)
            self.assertFalse((plain / "meta.json").exists())
            self.assertEqual((plain / "keep.txt").read_text(encoding="utf-8"), "x")

            valid = root / "mem0_zzz_valid"
            client = QdrantClient(path=str(valid))
            try:
                client.create_collection(
                    "mem0",
                    vectors_config=VectorParams(size=2, distance=Distance.COSINE),
                )
            finally:
                client.close()
            self.assertEqual(
                rebuild._hot_source_path(str(root), "mem0", model_id=DEFAULT_MODEL_ID),
                str(valid),
            )
            self.assertFalse((plain / "meta.json").exists())

    def test_plain_target_dir_fallback_is_not_initialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "mem0"
            plain.mkdir()
            with self.assertRaises(ValueError):
                rebuild._hot_source_path(str(root), "mem0", model_id=DEFAULT_MODEL_ID)
            self.assertFalse((plain / "meta.json").exists())


class SummarizeKwFailDeadLetterTests(unittest.TestCase):
    def test_kw_fail_dead_letters_after_attempt_limit_and_success_clears(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "cold_sync.sqlite"
            errors: list[str] = []
            patches: list[AbstractContextManager[Any]] = [
                mock.patch.object(sum_constants, "cold_sync_db", return_value=db),
                mock.patch.object(sum_constants, "gateway_home_dir", return_value=root),
                mock.patch.object(sum_constants, "extracts_dir", return_value=root),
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
            ]

            def run(
                status: str,
                keywords: list[str],
                topic: str = "topic-dead",
            ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                with ExitStack() as stack:
                    for patcher in patches:
                        stack.enter_context(patcher)
                    stack.enter_context(
                        mock.patch.object(
                            summarize_refine,
                            "_resolve_group_targets",
                            return_value={
                                0: {
                                    "keywords": keywords,
                                    "keyword_status": status,
                                    "hits": [],
                                    "target": None,
                                }
                            },
                        )
                    )
                    if status == "ok":
                        stack.enter_context(
                            mock.patch.object(
                                summarize_refine, "_decide_merge", return_value=None
                            )
                        )
                        stack.enter_context(
                            mock.patch.object(
                                summarize_refine,
                                "_gen_new",
                                return_value={
                                    "dir": "",
                                    "title": "标题",
                                    "content": "\n".join(["作" * 30] * 12),
                                },
                            )
                        )
                    stack.enter_context(
                        mock.patch.object(
                            summarize_refine,
                            "write_error_log",
                            side_effect=lambda *a, **k: errors.append(k.get("code")),
                        )
                    )
                    return summarize_refine._run_refine(
                        [{"topic": topic, "facts": "f"}], ""
                    )

            _, stats1 = run("failed", [])
            _, stats2 = run("failed", [])
            self.assertEqual(stats1["kw_fail"], 1)
            self.assertEqual(stats2["kw_fail"], 1)
            self.assertFalse(summarize_main._all_groups_written([], stats2))
            _, stats3 = run("failed", [])
            self.assertEqual(stats3["kw_dead_letter"], 1)
            self.assertEqual(stats3["failed_groups"], 0)
            self.assertEqual(stats3["completed"], 1)
            self.assertTrue(summarize_main._all_groups_written([], stats3))
            self.assertIn("REFINE_KEYWORD_DEAD_LETTER", errors)
            with mock.patch.object(sum_constants, "cold_sync_db", return_value=db):
                dead = summarize_storage.kw_fail_dead_letters()
            self.assertEqual(len(dead), 1)
            self.assertEqual(dead[0]["topic"], "topic-dead")
            self.assertEqual(dead[0]["attempts"], 3)

            _, stats4 = run("failed", [], topic="topic-recover")
            _, stats5 = run("ok", ["alpha"], topic="topic-recover")
            self.assertEqual(stats4["kw_fail"], 1)
            self.assertEqual(stats5["ok"], 1)
            _, stats6 = run("failed", [], topic="topic-recover")
            self.assertEqual(stats6["kw_fail"], 1)
            self.assertEqual(stats6["kw_dead_letter"], 0)

    def test_warn_dead_letters_reports_counts(self) -> None:
        with (
            mock.patch.object(
                summarize_storage, "cold_sync_dead_letters", return_value=[{"a": 1}]
            ),
            mock.patch.object(
                summarize_storage, "kw_fail_dead_letters", return_value=[{"b": 1}]
            ),
            self.assertLogs("summarize", level="WARNING") as logs,
        ):
            counts = summarize_storage.warn_dead_letters("test")
        self.assertEqual(counts, {"cold_sync": 1, "kw_fail": 1})
        self.assertTrue(any("dead letters" in line for line in logs.output))


class ColdStaleConsolidationTests(unittest.TestCase):
    def _node(self, connection: sqlite3.Connection, node_id: str) -> None:
        connection.execute(
            "INSERT INTO memory_nodes "
            "(node_id, layer, type, status, content_hash, title, source_file, "
            "created_at, updated_at, metadata) VALUES "
            "(?, 'hot', '', 'active', ?, '', '', 't', 't', '{}')",
            (node_id, node_id),
        )

    def test_consolidation_all_sources_and_explicit_any_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = str(root / "memory_graph.sqlite")
            client = QdrantClient(path=str(root / "cold"))
            try:
                with memory_store.connect(db) as connection:
                    for node_id in ("m1", "m2", "m3", "m4"):
                        self._node(connection, node_id)
                client.create_collection(
                    StorageLayout.from_config(
                        TenantContext.default_local()
                    ).cold_collection,
                    vectors_config=VectorParams(size=2, distance=Distance.COSINE),
                )
                c1_id = "11111111-1111-1111-1111-111111111111"
                c2_id = "22222222-2222-2222-2222-222222222222"
                client.upsert(
                    StorageLayout.from_config(
                        TenantContext.default_local()
                    ).cold_collection,
                    points=[
                        PointStruct(
                            id=c1_id,
                            vector=[0.1, 0.2],
                            payload={
                                core_settings.COLD_SOURCE_MEMORY_IDS_FIELD: ["m1", "m2"]
                            },
                        ),
                        PointStruct(
                            id=c2_id,
                            vector=[0.3, 0.4],
                            payload={
                                core_settings.COLD_SOURCE_MEMORY_IDS_FIELD: ["m3", "m4"]
                            },
                        ),
                    ],
                )

                hot = mock.Mock()

                def _hot_get(memory_id: str) -> dict[str, Any]:
                    return {"memory": memory_id, "metadata": {"status": "active"}}

                hot.get.side_effect = _hot_get
                hot.vector_store.get.return_value = object()
                with (
                    mock.patch.object(memory_hot, "get_hot_memory", return_value=hot),
                    mock.patch(
                        "agent_gateway.core.runtime_state.get_qdrant",
                        return_value=client,
                    ),
                ):
                    result1 = memory_hot.set_memory_status(
                        ["m1"],
                        "archived",
                        db_path=db,
                        cold_stale_all_sources=True,
                    )
                    p1 = client.retrieve(
                        StorageLayout.from_config(
                            TenantContext.default_local()
                        ).cold_collection,
                        ids=[c1_id],
                        with_payload=True,
                    )[0].payload
                    self.assertEqual(result1["cold_stale"], 0)
                    assert p1 is not None
                    self.assertFalse(bool(p1.get(core_settings.COLD_STALE_FIELD)))
                    result2 = memory_hot.set_memory_status(
                        ["m2"],
                        "archived",
                        db_path=db,
                        cold_stale_all_sources=True,
                    )
                    p2 = client.retrieve(
                        StorageLayout.from_config(
                            TenantContext.default_local()
                        ).cold_collection,
                        ids=[c1_id],
                        with_payload=True,
                    )[0].payload
                    self.assertEqual(result2["cold_stale"], 1)
                    assert p2 is not None
                    self.assertTrue(bool(p2.get(core_settings.COLD_STALE_FIELD)))
                    memory_hot.set_memory_status(["m3"], "deleted", db_path=db)
                    p3 = client.retrieve(
                        StorageLayout.from_config(
                            TenantContext.default_local()
                        ).cold_collection,
                        ids=[c2_id],
                        with_payload=True,
                    )[0].payload
                    assert p3 is not None
                    self.assertTrue(bool(p3.get(core_settings.COLD_STALE_FIELD)))
            finally:
                client.close()


class ReplayUnknownTests(unittest.TestCase):
    def test_unknown_pending_ids_retry_then_drop_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "memory_graph.sqlite")
            entities.record_pending_reconcile(["ghost"], reason="deleted", db_path=db)
            first = entities.replay_pending_reconciles(db_path=db)
            self.assertEqual(first["failed"], 1)
            self.assertEqual(first["dropped"], 0)
            self.assertEqual(first["remaining"], 1)
            with self.assertLogs("server", level="WARNING") as logs:
                second = entities.replay_pending_reconciles(db_path=db)
            self.assertEqual(second["failed"], 0)
            self.assertEqual(second["dropped"], 1)
            self.assertEqual(second["remaining"], 0)
            self.assertEqual(entities.pending_reconciles(db), [])
            self.assertTrue(any("dropped unknown" in line for line in logs.output))


class StartupDeadLetterTests(unittest.TestCase):
    def test_startup_dead_letter_check_calls_storage_warning(self) -> None:
        with (
            mock.patch.object(
                summarize_storage,
                "cold_sync_dead_letters",
                return_value=[{"content": "x"}],
            ),
            mock.patch.object(
                summarize_storage, "kw_fail_dead_letters", return_value=[]
            ),
            self.assertLogs("summarize", level="WARNING") as logs,
        ):
            counts = server_app._warn_dead_letters_if_needed()
        self.assertEqual(counts, {"cold_sync": 1, "kw_fail": 0})
        self.assertTrue(any("dead letters" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
