"""Regression coverage for the deep-review P0/P1 fixes."""

from __future__ import annotations


import json
import os
import sys
import tempfile
import unittest
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx
import numpy as np
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core import settings as core_settings  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.core.models import (  # noqa: E402
    configured_model_id,
    index_name,
    model_tag,
)
from agent_gateway.services.edge.app import build_asgi as edge_build_asgi  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.edge import routes as server_app  # noqa: E402
from agent_gateway.services.memory import runtime as memory_runtime  # noqa: E402
from agent_gateway.services.memory import archive as memory_archive  # noqa: E402
from agent_gateway.services.memory import entities as memory_entities  # noqa: E402
from agent_gateway.services.memory import hot as memory_hot  # noqa: E402
from agent_gateway.services.memory import link as memory_link  # noqa: E402
from agent_gateway.services.memory import retention  # noqa: E402
from agent_gateway.services.memory import store as memory_store  # noqa: E402
from agent_gateway.services.mesh import api as mesh_api  # noqa: E402
from agent_gateway.services.mesh import tools as mesh_tools  # noqa: E402
from agent_gateway.services.mesh.models import (  # noqa: E402
    MeshErrorCode,
    MeshMessage,
    ServiceCard,
)
from agent_gateway.services.mesh.registry import FileRegistry  # noqa: E402
from agent_gateway.services.mesh.router import Router  # noqa: E402
from agent_gateway.services.mesh.transport import (  # noqa: E402
    DirectoryTransport,
    HTTPTransport,
    Peer,
    TransportError,
)
from agent_gateway.services.retrieval import autocalibrate, rebuild  # noqa: E402
from agent_gateway.services.summarize import (  # noqa: E402
    storage as summarize_storage,
    summarize as summarize_main,
    writer as summarize_writer,
)
from agent_gateway.services.summarize import constants as sum_constants  # noqa: E402
from agent_gateway.services.summarize import summary_llm as sum_llm  # noqa: E402

SLASH_TMP = "/" + "tmp"


class _Encoder:
    def __init__(self, fail: bool = False) -> None:
        self.embedding_size = 2
        self.inputs: list[str] = []
        self.fail = fail

    def embed(self, documents: Iterable[str]) -> Iterator[list[float]]:
        docs = list(documents)
        self.inputs.extend(docs)
        if self.fail:
            raise RuntimeError("embed failed")
        for _ in docs:
            yield [0.4, 0.5]


def _fake_encoder(fail: bool = False) -> Any:
    return _Encoder(fail)


class WriterSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "wiki"
        self.root.mkdir()
        self.patch = mock.patch.object(
            sum_constants, "extracts_dir", return_value=self.root
        )
        self.patch.start()
        self.notes_patch = mock.patch(
            "agent_gateway.services.storage.wiki.notes_dir",
            return_value=self._tmp.name,
        )
        self.notes_patch.start()

    def tearDown(self) -> None:
        self.notes_patch.stop()
        self.patch.stop()
        self._tmp.cleanup()

    def test_sanitize_rejects_unsafe_directory_names(self) -> None:
        for bad in (
            "",
            ".",
            "..",
            "../escape",
            "a/b",
            "a\\b",
            "foo\x00bar",
            " ",
        ):
            self.assertEqual(summarize_writer._sanitize_new_dir(bad), "", bad)
        with mock.patch.object(
            sum_constants, "summary_exclude_dirs", return_value={"skip"}
        ):
            self.assertEqual(summarize_writer._sanitize_new_dir("skip"), "")
        self.assertEqual(summarize_writer._sanitize_new_dir("安全目录"), "安全目录")

    def test_inside_extracts_rejects_outside_root_and_symlink(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (self.root / "link").symlink_to(outside)
        for path in (
            Path(self._tmp.name) / "x.md",
            self.root,
            self.root / "link" / "x.md",
            self.root / ".." / "x.md",
        ):
            with self.assertRaises(ValueError):
                summarize_writer._inside_extracts(path)
        self.assertEqual(
            summarize_writer._inside_extracts(self.root / "a.md"),
            (self.root / "a.md").resolve(),
        )

    def test_exclusive_create_refuses_existing_file(self) -> None:
        path = self.root / "exists.md"
        path.write_text("old", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            summarize_writer._merge_into_file(
                path, "Title", "body", "2026-12-19", False
            )
        self.assertEqual(path.read_text(encoding="utf-8"), "old")

    def test_write_rejects_escape_and_falls_back_for_bad_new_dir(self) -> None:
        outside = Path(self._tmp.name) / "escape.md"
        errors = []
        with (
            mock.patch.object(
                summarize_writer,
                "resolve_target_file",
                side_effect=lambda td, title: (td / f"{title}.md", False),
            ),
            mock.patch.object(
                summarize_writer, "write_to_cold_layer", return_value=True
            ),
            mock.patch.object(
                summarize_writer,
                "write_error_log",
                side_effect=lambda *a, **k: errors.append(a),
            ),
        ):
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "merge",
                        "target": "../escape.md",
                        "title": "Bad",
                        "content": "bad",
                    },
                    {
                        "action": "new",
                        "dir": "../escape",
                        "title": "Good",
                        "content": "good",
                    },
                ],
                "2026-12-19",
                [],
            )
        self.assertFalse(outside.exists())
        self.assertTrue((self.root / "Good.md").exists())
        self.assertTrue(
            (self.root / "Good.md").read_text(encoding="utf-8").startswith("---\n")
        )
        self.assertTrue(errors)


class RebuildSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.encoder: Any = _Encoder()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _client(self, name: str = "cold") -> QdrantClient:
        return QdrantClient(path=str(self.root / name))

    def _make_collection(
        self,
        client: QdrantClient,
        name: str,
        point_id: int = 1,
        payload: dict[str, Any] | None = None,
    ) -> None:
        client.create_collection(
            collection_name=name,
            vectors_config=VectorParams(size=2, distance=Distance.COSINE),
        )
        client.upsert(
            collection_name=name,
            points=[
                PointStruct(
                    id=point_id,
                    vector=[0.1, 0.2],
                    payload=payload or {"content": "hello"},
                )
            ],
        )

    def test_cold_in_place_rebuild_replaces_same_collection(self) -> None:
        client = self._client()
        try:
            self._make_collection(client, "target", payload={"content": "old"})
            result = rebuild._rebuild_cold(
                client, "target", "target", self.encoder, lambda *a: None
            )
            self.assertEqual(result["written"], 1)
            points, _ = client.scroll("target")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
            self.assertTrue(client.collection_exists("target"))
        finally:
            client.close()

    def test_cold_missing_source_preserves_target(self) -> None:
        client = self._client()
        try:
            self._make_collection(client, "target", payload={"content": "old"})
            with self.assertRaises(ValueError):
                rebuild._rebuild_cold(
                    client, "missing", "target", _fake_encoder(), lambda *a: None
                )
            points, _ = client.scroll("target")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
        finally:
            client.close()

    def test_run_supports_single_index_in_place_rebuild(self) -> None:
        client = self._client("run_cold")
        saved = rebuild.status()
        try:
            tag = model_tag("same/model")
            target = index_name("knowledge_base", tag)
            self._make_collection(client, target, payload={"content": "old"})
            with (
                mock.patch.object(rebuild, "_encoder", return_value=_Encoder()),
                mock.patch.object(
                    rebuild, "configured_model_id", return_value="same/model"
                ),
            ):
                rebuild._run(
                    "cold", "same/model", client, None, str(self.root), str(self.root)
                )
            state = rebuild.status()
            self.assertEqual(state["stage"], "done", state.get("error"))
            self.assertEqual(state["results"][0]["source"], target)
            points, _ = client.scroll(target)
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
        finally:
            rebuild._set(**saved)
            client.close()

    def test_cold_embed_failure_cleans_temp_and_preserves_target(self) -> None:
        client = self._client()
        try:
            self._make_collection(client, "source")
            self._make_collection(client, "target", payload={"content": "old"})
            with self.assertRaises(RuntimeError):
                rebuild._rebuild_cold(
                    client,
                    "source",
                    "target",
                    _fake_encoder(fail=True),
                    lambda *a: None,
                )
            self.assertFalse(
                [n for n in rebuild._collection_names(client) if "__rebuild_" in n]
            )
            points, _ = client.scroll("target")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "old")
        finally:
            client.close()

    def test_cold_success_replaces_target_and_encodes_doc(self) -> None:
        client = self._client()
        try:
            self._make_collection(client, "source", payload={"content": "hello"})
            self._make_collection(client, "target", payload={"content": "old"})
            result = rebuild._rebuild_cold(
                client, "source", "target", self.encoder, lambda *a: None
            )
            self.assertEqual(result["written"], 1)
            self.assertEqual(self.encoder.inputs, ["hello"])
            points, _ = client.scroll("target")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["content"], "hello")
        finally:
            client.close()

    def test_cold_source_derived_from_config_or_inventory(self) -> None:
        client = self._client()
        try:
            tag = model_tag("custom/model")
            configured = index_name("knowledge_base", tag)
            self._make_collection(client, configured)
            self.assertEqual(
                rebuild._cold_source_name(client, "knowledge_base_target"), configured
            )
            with mock.patch.object(
                rebuild, "configured_model_id", return_value="custom/model"
            ):
                self.assertEqual(
                    rebuild._cold_source_name(client, configured), configured
                )
            client.delete_collection(configured)
            self._make_collection(client, "knowledge_base_legacy")
            with mock.patch.object(
                rebuild, "configured_model_id", return_value="missing/model"
            ):
                self.assertEqual(
                    rebuild._cold_source_name(client, "knowledge_base_other"),
                    "knowledge_base_legacy",
                )
        finally:
            client.close()

    def test_hot_source_path_skips_target_and_finds_existing_collection(self) -> None:
        root = self.root / "hot_root"
        root.mkdir()
        tag = model_tag(configured_model_id())
        target_name = index_name("mem0", tag)
        (root / target_name).mkdir()
        legacy = root / "mem0_legacy"
        legacy.mkdir()
        source = QdrantClient(path=str(legacy))
        try:
            source.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
        finally:
            source.close()
        self.assertEqual(
            Path(rebuild._hot_source_path(str(root), "mem0")).resolve(),
            legacy.resolve(),
        )
        legacy.rename(root / "other")
        (root / target_name).mkdir(exist_ok=True)
        with self.assertRaises(ValueError):
            rebuild._hot_source_path(str(root), "mem0")

    def test_hot_rebuild_replaces_target_and_copies_dense_only_payload(self) -> None:
        source_root = self.root / "hot_source"
        target_root = self.root / "hot_target"
        source_root.mkdir()
        target_root.mkdir()
        source = QdrantClient(path=str(source_root))
        try:
            source.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
            source.upsert(
                "mem0",
                points=[
                    PointStruct(
                        id="00000000-0000-0000-0000-000000000001",
                        vector=[0.1, 0.2],
                        payload={"data": "hello"},
                    )
                ],
            )
        finally:
            source.close()
        target = QdrantClient(path=str(target_root))
        try:
            target.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
            target.upsert(
                "mem0",
                points=[
                    PointStruct(
                        id="00000000-0000-0000-0000-000000000002",
                        vector=[0.3, 0.4],
                        payload={"data": "old"},
                    )
                ],
            )
            with self.assertRaises(ValueError):
                rebuild._rebuild_hot(
                    str(target_root),
                    target,
                    "mem0",
                    _fake_encoder(),
                    lambda *a: None,
                    target_path=str(target_root),
                )
            result = rebuild._rebuild_hot(
                str(source_root),
                target,
                "mem0",
                self.encoder,
                lambda *a: None,
                target_path=str(target_root),
            )
            self.assertEqual(result["written"], 1)
            self.assertEqual(self.encoder.inputs, ["hello"])
            points, _ = target.scroll("mem0")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["data"], "hello")
        finally:
            target.close()

    def test_hot_embed_failure_preserves_target(self) -> None:
        source_root = self.root / "bad_source"
        target_root = self.root / "bad_target"
        source_root.mkdir()
        target_root.mkdir()
        source = QdrantClient(path=str(source_root))
        try:
            source.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
            source.upsert(
                "mem0",
                points=[
                    PointStruct(
                        id="00000000-0000-0000-0000-000000000001",
                        vector=[0.1, 0.2],
                        payload={"data": "hello"},
                    )
                ],
            )
        finally:
            source.close()
        target = QdrantClient(path=str(target_root))
        try:
            target.create_collection(
                "mem0", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
            )
            target.upsert(
                "mem0",
                points=[
                    PointStruct(
                        id="00000000-0000-0000-0000-000000000002",
                        vector=[0.3, 0.4],
                        payload={"data": "old"},
                    )
                ],
            )
            with self.assertRaises(RuntimeError):
                rebuild._rebuild_hot(
                    str(source_root),
                    target,
                    "mem0",
                    _fake_encoder(fail=True),
                    lambda *a: None,
                    target_path=str(target_root),
                )
            self.assertFalse(
                [n for n in rebuild._collection_names(target) if "__rebuild_" in n]
            )
            points, _ = target.scroll("mem0")
            assert points[0].payload is not None
            self.assertEqual(points[0].payload["data"], "old")
        finally:
            target.close()


class MeshHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        self.registry = FileRegistry(self.root / "mesh", "gw-local")
        self.local = DirectoryTransport(self.inbox)
        self.peer = Peer(name="gw-remote", base_url="http://gw-remote", token="tok")
        remote_obj: Any = SimpleNamespace(
            peers=[self.peer],
            find=lambda service_id: None,
            deliver=lambda card, message: None,
            list_peer=lambda peer: [],
        )
        self.remote = remote_obj
        self.router = Router(
            self.registry, self.local, remote=remote_obj, gateway_id="gw-local"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def card(self, service_id: str = "ws-b", **extra: Any) -> ServiceCard:
        fields: dict[str, Any] = {
            "id": service_id,
            "name": service_id,
            "kind": "workspace",
            "endpoint": service_id,
        }
        fields.update(extra)
        return ServiceCard(**fields)

    def test_directory_mailbox_rejects_escape_and_root(self) -> None:
        for endpoint in ("../escape", "/etc/passwd", ".", "bad\x00name"):
            with self.assertRaises(TransportError) as ctx:
                self.local.mailbox(self.card(endpoint=endpoint))
            self.assertEqual(ctx.exception.code, MeshErrorCode.INVALID_CARD)
        with self.assertRaises(TransportError):
            self.local.mailbox(self.card(endpoint=str(self.inbox)))
        outside = self.root / "outside"
        outside.mkdir()
        (self.inbox / "link").symlink_to(outside)
        with self.assertRaises(TransportError):
            self.local.mailbox(self.card(endpoint="link"))
        self.assertFalse(self.local.probe(self.card(endpoint="../escape")))

    def test_register_rejects_foreign_directory_owner_and_http_origin(self) -> None:
        foreign = self.router.register(
            self.card(service_id="dir1", owner_gateway="gw-other")
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["error_code"], MeshErrorCode.INVALID_CARD.value)
        for endpoint in (
            "http://gw-remote.evil",
            "http://gw-remote:8080",
            "https://gw-remote",
        ):
            result = self.router.register(
                self.card(
                    service_id="http1",
                    transport="http",
                    endpoint=endpoint,
                    owner_gateway="gw-remote",
                )
            )
            self.assertFalse(result["ok"], endpoint)
            self.assertEqual(result["error_code"], MeshErrorCode.INVALID_CARD.value)
        good = self.router.register(
            self.card(
                service_id="http2",
                transport="http",
                endpoint="http://gw-remote/agent",
                owner_gateway="",
            )
        )
        self.assertTrue(good["ok"])
        self.assertEqual(good["card"]["owner_gateway"], "gw-remote")

    def test_absorbed_directory_card_cannot_spoof_local_owner(self) -> None:
        spoof = self.card(service_id="spoof", owner_gateway="gw-local")
        self.assertTrue(self.router.absorb(spoof))
        stored = self.registry.get("spoof", include_expired=True)
        assert stored is not None
        self.assertEqual(stored.owner_gateway, "remote")
        result = self.router.send(MeshMessage(sender="a", recipient="spoof"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], MeshErrorCode.INVALID_CARD.value)
        self.assertEqual(list(self.inbox.rglob("*.json")), [])

    def test_send_rejects_non_local_stored_directory_card(self) -> None:
        self.registry.register(
            self.card(service_id="ghost", endpoint="ghost", owner_gateway="gw-other")
        )
        result = self.router.send(MeshMessage(sender="a", recipient="ghost"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], MeshErrorCode.INVALID_CARD.value)
        self.assertEqual(list(self.inbox.rglob("*.json")), [])

    def test_tools_inbox_rejects_non_local_http_and_escape_cards(self) -> None:
        for card in (
            self.card(service_id="remote-dir", owner_gateway="gw-other"),
            self.card(
                service_id="remote-http",
                transport="http",
                endpoint="http://gw-remote",
                owner_gateway="gw-local",
            ),
            self.card(
                service_id="escape",
                endpoint="../escape",
                owner_gateway="gw-local",
            ),
        ):
            self.registry.register(card)
            result = mesh_tools.inbox(self.router, card.id)
            self.assertFalse(result["ok"], card.id)
            self.assertEqual(result["error_code"], MeshErrorCode.INVALID_CARD.value)

    def test_http_deliver_only_uses_configured_peer_origin_and_base(self) -> None:
        seen: list[tuple[str, str | None, str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    str(request.url),
                    request.url.host,
                    request.url.path,
                    request.headers.get("authorization"),
                )
            )
            return httpx.Response(200, json={"ok": True})

        peers = [
            Peer(name="gw-a", base_url="http://gw-a/base", token="tok-a"),
            Peer(name="gw-b", base_url="http://gw-b", token="tok-b"),
        ]
        transport = HTTPTransport(
            peers, client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        for endpoint, owner in (
            ("http://gw-a.evil/x", "gw-a"),
            ("http://gw-a:8080/x", "gw-a"),
            ("https://gw-a/x", "gw-a"),
            ("http://gw-b/x", "gw-a"),
        ):
            card = self.card(
                service_id="x",
                transport="http",
                endpoint=endpoint,
                owner_gateway=owner,
            )
            with self.assertRaises(TransportError) as ctx:
                transport.deliver(card, MeshMessage(sender="a", recipient="x"))
            self.assertEqual(ctx.exception.code, MeshErrorCode.PEER_UNREACHABLE)
        self.assertEqual(seen, [])
        ok_card = self.card(
            service_id="x",
            transport="http",
            endpoint="http://gw-a/ignored?x=1",
            owner_gateway="gw-a",
        )
        transport.deliver(ok_card, MeshMessage(sender="a", recipient="x"))
        self.assertEqual(seen[-1][0], "http://gw-a/base/mesh/send")
        self.assertEqual(seen[-1][3], "Bearer tok-a")

    def test_remote_directory_card_without_peer_is_rejected(self) -> None:
        remote_card = self.card(service_id="r1", owner_gateway="gw-missing")
        remote: Any = SimpleNamespace(
            peers=[self.peer],
            find=lambda service_id: (self.peer, remote_card),
            deliver=lambda card, message: None,
            list_peer=lambda peer: [],
        )
        router = Router(self.registry, self.local, remote=remote, gateway_id="gw-local")
        result = router.send(MeshMessage(sender="a", recipient="r1"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], MeshErrorCode.INVALID_CARD.value)


class RemoteSecurityTests(unittest.TestCase):
    def _client(
        self, token: str = "secret", local: bool = True, **kwargs: Any
    ) -> TestClient:
        async def ok(request: Request) -> JSONResponse:
            return JSONResponse({"ok": True})

        app = mesh_api.remote_token_middleware(
            Starlette(routes=[Route("/probe", ok, methods=["GET"])]),
            token,
            **kwargs,
        )
        if local:
            return TestClient(app, client=("127.0.0.1", 50000))
        return TestClient(app)

    def test_host_origin_and_loopback_rules(self) -> None:
        hosts = {"gw.example:9001"}
        origins = {"http://gw.example:9001"}
        local = self._client(local=True, allowed_hosts=hosts, allowed_origins=origins)
        self.assertEqual(
            local.get("/probe", headers={"Host": "gw.example:9001"}).status_code, 200
        )
        self.assertEqual(
            local.get("/probe", headers={"Host": "evil.example:9001"}).status_code, 421
        )
        self.assertEqual(
            local.get(
                "/probe",
                headers={"Host": "gw.example:9001", "Origin": "http://evil.example"},
            ).status_code,
            403,
        )
        remote = self._client(local=False, allowed_hosts=hosts, allowed_origins=origins)
        self.assertEqual(
            remote.get("/probe", headers={"Host": "gw.example:9001"}).status_code, 401
        )
        self.assertEqual(
            remote.get(
                "/probe",
                headers={
                    "Host": "gw.example:9001",
                    "Authorization": "Bearer secret",
                },
            ).status_code,
            200,
        )
        self.assertEqual(
            remote.get(
                "/probe",
                headers={
                    "Host": "gw.example:9001",
                    "Origin": "http://evil.example",
                    "Authorization": "Bearer secret",
                },
            ).status_code,
            403,
        )

    def test_derived_security_has_no_wildcards(self) -> None:
        hosts, origins = server_app._derive_remote_security(
            "http://gw.example:9001", "0.0.0.0", 9001
        )
        self.assertIn("gw.example:9001", hosts)
        self.assertIn("gw.example", hosts)
        self.assertIn("http://gw.example:9001", origins)
        self.assertIn("127.0.0.1:9001", hosts)
        self.assertNotIn("*", hosts)
        self.assertNotIn("*", origins)
        self.assertEqual(hosts, sorted(set(hosts)))
        bind_hosts, _ = server_app._derive_remote_security("", "192.168.1.5", 9100)
        self.assertIn("192.168.1.5:9100", bind_hosts)

    def test_remote_mcp_rejects_untrusted_host_and_origin(self) -> None:
        hosts = ["127.0.0.1:9001", "gw.example:9001"]
        origins = ["http://127.0.0.1:9001", "http://gw.example:9001"]
        asgi_app = edge_build_asgi(
            Starlette(),
            allow_remote=True,
            allowed_hosts=hosts,
            allowed_origins=origins,
        )
        app = mesh_api.remote_token_middleware(
            asgi_app, "", allowed_hosts=hosts, allowed_origins=origins
        )
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        accept = {"Accept": "application/json, text/event-stream"}
        with TestClient(
            app,
            base_url="http://gw.example:9001",
            client=("127.0.0.1", 50000),
        ) as client:
            ok = client.post(
                "/",
                json=body,
                headers={**accept, "Origin": "http://gw.example:9001"},
            )
            self.assertEqual(ok.status_code, 200)
            bad_origin = client.post(
                "/",
                json=body,
                headers={**accept, "Origin": "http://evil.example"},
            )
            self.assertEqual(bad_origin.status_code, 403)
            bad_host = client.post(
                "/",
                json=body,
                headers={**accept, "Host": "evil.example:9001"},
            )
            self.assertEqual(bad_host.status_code, 421)


class StoreConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cold_sync_failure_is_retryable_and_marks_only_after_success(self) -> None:
        def post(url: str, body: Any, call: int) -> mock.Mock:
            if call == 1:
                return mock.Mock(status_code=500, text="down")
            if call == 2:
                return mock.Mock(
                    status_code=200,
                    text="",
                    json=lambda: {"success": False},
                )
            return mock.Mock(status_code=200, text="", json=lambda: {"success": True})

        db = self.root / "cold_sync.sqlite"
        recorded: list[str] = []

        class FakeHTTP:
            calls = 0

            def post(
                self,
                url: str,
                json: dict[str, Any] | None = None,
                **kwargs: Any,
            ) -> mock.Mock:
                FakeHTTP.calls += 1
                return post(url, json, FakeHTTP.calls)

        with (
            mock.patch.object(sum_constants, "cold_sync_db", return_value=db),
            mock.patch.object(
                sum_constants, "gateway_home_dir", return_value=self.root
            ),
            mock.patch.object(summarize_storage, "_HTTP", FakeHTTP()),
            mock.patch.object(
                summarize_storage,
                "write_error_log",
                side_effect=lambda m, code="": recorded.append(code),
            ),
            mock.patch.object(memory_store, "get_nodes", return_value={}),
        ):
            self.assertFalse(summarize_storage.write_to_cold_layer("b", "a.md", "C"))
            self.assertFalse(summarize_storage.write_to_cold_layer("b", "a.md", "C"))
            self.assertFalse(summarize_storage._cold_already_synced("b", "a.md"))
            self.assertTrue(summarize_storage.write_to_cold_layer("b", "a.md", "C"))
            calls = FakeHTTP.calls
            self.assertTrue(summarize_storage.write_to_cold_layer("b", "a.md", "C"))
            self.assertEqual(FakeHTTP.calls, calls)
        self.assertTrue(db.is_file())
        self.assertGreaterEqual(recorded.count("COLD_SYNC"), 2)

    def test_all_groups_written_distinguishes_skips_and_failures(self) -> None:
        fn = summarize_main._all_groups_written
        self.assertTrue(
            fn(
                [],
                {
                    "groups_total": 2,
                    "ok": 0,
                    "dup_skip": 2,
                    "completed": 2,
                    "failed_groups": 0,
                },
            )
        )
        self.assertTrue(
            fn(
                [
                    {"written": True},
                    {"written": True},
                ],
                {
                    "groups_total": 2,
                    "ok": 1,
                    "dup_skip": 1,
                    "completed": 2,
                    "failed_groups": 0,
                },
            )
        )
        self.assertFalse(
            fn(
                [{"written": True}, {}],
                {
                    "groups_total": 2,
                    "ok": 2,
                    "dup_skip": 0,
                    "completed": 2,
                    "failed_groups": 0,
                },
            )
        )
        self.assertFalse(
            fn(
                [{"written": True}],
                {
                    "groups_total": 2,
                    "ok": 1,
                    "dup_skip": 0,
                    "completed": 1,
                    "failed_groups": 1,
                },
            )
        )
        self.assertFalse(fn([], {"groups_total": 0, "ok": 0, "dup_skip": 0}))

    def test_summarize_main_marks_processed_only_for_explicit_outcomes(self) -> None:
        tmp_extracts = self.root / "extracts"
        tmp_extracts.mkdir()

        def run_main(
            writes: list[dict[str, Any]],
            stats: dict[str, Any],
            write_result: Callable[..., dict[str, Any]],
        ) -> mock.Mock:
            with (
                mock.patch.object(sum_llm, "is_llm_configured", return_value=True),
                mock.patch.object(
                    summarize_main, "_acquire_single_instance", return_value=True
                ),
                mock.patch.object(
                    summarize_main, "_throttle_ai_run", return_value=True
                ),
                mock.patch.object(
                    sum_constants, "extracts_dir", return_value=tmp_extracts
                ),
                mock.patch.object(
                    sum_constants, "notes_dir_path", return_value=self.root / "notes"
                ),
                mock.patch.object(
                    summarize_main, "scan_notes_structure", return_value=""
                ),
                mock.patch.object(
                    summarize_main,
                    "fetch_memories",
                    return_value=[{"id": "m1", "content": "fact"}],
                ),
                mock.patch.object(
                    summarize_main, "_filter_processed", side_effect=lambda m: m
                ),
                mock.patch.object(
                    summarize_main, "_filter_by_tags", side_effect=lambda m: m
                ),
                mock.patch.object(
                    summarize_main, "_filter_memory_quality", side_effect=lambda m: m
                ),
                mock.patch.object(
                    summarize_main,
                    "_run_aggregate_v2",
                    return_value=([{"topic": "t"}], 1),
                ),
                mock.patch.object(
                    summarize_main, "_run_refine", return_value=(writes, stats)
                ),
                mock.patch.object(
                    summarize_main, "_write_articles_v2", side_effect=write_result
                ),
                mock.patch.object(summarize_main, "_mark_processed") as mark,
                mock.patch.object(
                    summarize_main, "_run_phase3", return_value={"updated": ""}
                ),
                mock.patch.object(summarize_main, "git_commit"),
                mock.patch.object(summarize_main, "_mark_run_success"),
                mock.patch.object(summarize_main, "_print_report_v2"),
                mock.patch.object(summarize_main, "_collect_tags", return_value=[]),
            ):
                summarize_main.main()
            return mark

        mark = run_main(
            [],
            {
                "groups_total": 1,
                "ok": 0,
                "dup_skip": 1,
                "completed": 1,
                "failed_groups": 0,
            },
            lambda *a, **k: {},
        )
        mark.assert_called_once_with(["m1"])
        write_items: list[dict[str, Any]] = [
            {"action": "new", "title": "T", "content": "body", "dir": "D"}
        ]

        def failed_write(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        mark = run_main(
            write_items,
            {
                "groups_total": 1,
                "ok": 1,
                "dup_skip": 0,
                "completed": 1,
                "failed_groups": 0,
            },
            failed_write,
        )
        mark.assert_not_called()


class ArchiveAndForgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._ctx_bind = bind_tenant_context(TenantContext.default_local())
        self._ctx_bind.__enter__()
        self.addCleanup(self._ctx_bind.__exit__, None, None, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _point(self, pid: str, payload: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(id=pid, payload=payload)

    async def test_forget_hot_uses_status_reconcile_and_reports_failure(self) -> None:
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_memory,
                "set_memory_status",
                return_value={"updated": 1, "failed": 0, "status": "deleted"},
            ) as status,
        ):
            out = await server_memory._handle_forget(
                {"layer": "hot", "memory_id": "m1"}
            )
        payload = json.loads(out[0].text)
        self.assertTrue(payload["success"])
        status.assert_called_once_with(["m1"], core_settings.STATUS_DELETED)
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_memory,
                "set_memory_status",
                side_effect=RuntimeError("graph broken"),
            ),
        ):
            out = await server_memory._handle_forget(
                {"layer": "hot", "memory_id": "m1"}
            )
        payload = json.loads(out[0].text)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["errors"])
        out = await server_memory._handle_forget({"layer": "hot"})
        self.assertFalse(json.loads(out[0].text)["success"])

    async def test_forget_cold_updates_point_and_graph_node(self) -> None:
        qdrant = mock.Mock()
        with (
            mock.patch.object(server_memory, "get_qdrant", return_value=qdrant),
            mock.patch.object(
                memory_store,
                "find_node_by_point_id",
                return_value={"node_id": "cold-node"},
            ),
            mock.patch.object(
                memory_store, "set_status", return_value=True
            ) as set_status,
        ):
            out = await server_memory._handle_forget(
                {"layer": "cold", "point_id": "p1"}
            )
        payload = json.loads(out[0].text)
        self.assertTrue(payload["success"])
        qdrant.set_payload.assert_called_once()
        kwargs = qdrant.set_payload.call_args.kwargs
        self.assertEqual(kwargs["points"], ["p1"])
        self.assertTrue(kwargs["payload"]["archived"])
        self.assertTrue(kwargs["payload"][core_settings.COLD_STALE_FIELD])
        set_status.assert_called_once_with("cold-node", core_settings.STATUS_ARCHIVED)
        with mock.patch.object(server_memory, "get_qdrant", return_value=qdrant):
            qdrant.set_payload.side_effect = RuntimeError("down")
            out = await server_memory._handle_forget(
                {"layer": "cold", "point_id": "p1"}
            )
        payload = json.loads(out[0].text)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["errors"])
        with mock.patch.object(server_memory, "get_qdrant", return_value=None):
            out = await server_memory._handle_forget(
                {"layer": "cold", "point_id": "p1"}
            )
        self.assertFalse(json.loads(out[0].text)["success"])

    async def test_archive_paginates_flat_metadata_and_triggers_reconcile(
        self,
    ) -> None:
        page1 = self._point("m1", {"status": "active"})
        page2 = self._point("m2", {"metadata": {"status": "active"}})
        calls: list[dict[str, Any]] = []
        scroll_pages: list[tuple[list[SimpleNamespace], str | None]] = [
            ([page1], "c1"),
            ([page2], None),
        ]

        def scroll(**kwargs: Any) -> tuple[list[SimpleNamespace], str | None]:
            calls.append(kwargs)
            return scroll_pages.pop(0)

        vector_store = mock.Mock()
        vector_store.collection_name = "mem0"
        vector_store._create_filter.return_value = None
        vector_store.client.scroll.side_effect = scroll
        hot = mock.Mock(vector_store=vector_store)
        meta: dict[str, Any] = {}
        with (
            mock.patch.object(retention, "is_expired", return_value=True),
            mock.patch.object(memory_link, "record_hot_status") as record,
            mock.patch.object(
                memory_entities, "reconcile_superseded_memories"
            ) as reconcile,
            mock.patch.object(memory_archive, "_mark_cold_stale_for") as stale,
            mock.patch.object(
                memory_archive,
                "relocate_archived_points",
                return_value={"relocated": 0, "failed": 0},
            ),
        ):
            archived, _, _ = memory_archive.run_archive_sync_impl(
                hot,
                None,
                datetime(2026, 12, 19),
                db_path=str(self.root / "g.sqlite"),
                meta=meta,
            )
        self.assertEqual(archived, 2)
        self.assertEqual([c.get("offset") for c in calls], [None, "c1"])
        self.assertEqual(meta["pages"], 2)
        self.assertEqual(meta["scanned"], 2)
        self.assertEqual(meta["archived"], 2)
        self.assertEqual(meta["remaining"], 0)
        record.assert_called_once_with(
            ["m1", "m2"],
            core_settings.STATUS_ARCHIVED,
            db_path=str(self.root / "g.sqlite"),
        )
        reconcile.assert_called_once()
        stale.assert_called_once_with(
            ["m1", "m2"],
            None,
            require_all_sources=True,
            db_path=str(self.root / "g.sqlite"),
            context=None,
        )
        patches = [
            c.kwargs["payload"] for c in vector_store.client.set_payload.call_args_list
        ]
        self.assertNotIn("metadata", patches[0])
        self.assertEqual(patches[0]["status"], core_settings.STATUS_ARCHIVED)
        self.assertTrue(patches[0]["archived"])
        self.assertIn("metadata", patches[1])
        self.assertEqual(
            patches[1]["metadata"][core_settings.STATUS_FIELD],
            core_settings.STATUS_ARCHIVED,
        )

    async def test_archive_failure_and_truncation_are_reported(self) -> None:
        point = self._point("m1", {"status": "active"})
        vector_store = mock.Mock()
        vector_store.collection_name = "mem0"
        vector_store._create_filter.return_value = None
        vector_store.client.scroll.return_value = ([point], None)
        vector_store.client.set_payload.side_effect = RuntimeError("write failed")
        hot = mock.Mock(vector_store=vector_store)
        meta: dict[str, Any] = {}
        with (
            mock.patch.object(retention, "is_expired", return_value=True),
            mock.patch.object(memory_link, "record_hot_status"),
            mock.patch.object(memory_entities, "reconcile_superseded_memories"),
            mock.patch.object(memory_archive, "_mark_cold_stale_for"),
        ):
            archived, _, _ = memory_archive.run_archive_sync_impl(
                hot, None, datetime(2026, 12, 19), meta=meta
            )
        self.assertEqual(archived, 0)
        self.assertEqual(meta["failed"], 1)
        calls = [0]

        def scroll_fail(**kwargs: Any) -> tuple[list[SimpleNamespace], str]:
            calls[0] += 1
            if calls[0] == 1:
                return ([point], "c1")
            raise RuntimeError("page failed")

        vector_store.client.scroll.side_effect = scroll_fail
        vector_store.client.set_payload.side_effect = None
        meta = {}
        with (
            mock.patch.object(retention, "is_expired", return_value=True),
            mock.patch.object(memory_link, "record_hot_status"),
            mock.patch.object(memory_entities, "reconcile_superseded_memories"),
            mock.patch.object(memory_archive, "_mark_cold_stale_for"),
        ):
            memory_archive.run_archive_sync_impl(
                hot, None, datetime(2026, 12, 19), meta=meta
            )
        self.assertTrue(meta["truncated"])
        self.assertEqual(meta["next_offset"], "c1")

    def test_mark_cold_stale_for_filters_source_ids(self) -> None:
        qdrant = mock.Mock()
        qdrant.scroll.return_value = ([SimpleNamespace(id="c1")], None)
        marked = memory_archive._mark_cold_stale_for(["m1"], qdrant)
        self.assertEqual(marked, 1)
        qdrant.set_payload.assert_called_once_with(
            collection_name=memory_archive._layout(None).cold_collection,
            payload={core_settings.COLD_STALE_FIELD: True},
            points=["c1"],
        )

    async def test_hot_status_reconcile_closes_only_deleted_evidence_facts(
        self,
    ) -> None:
        db = str(self.root / "hot_graph.sqlite")
        memory_store.upsert_node(
            "m_del", layer="hot", status="active", title="del", db_path=db
        )
        memory_store.upsert_node(
            "m_keep", layer="hot", status="active", title="keep", db_path=db
        )
        mixed = {"subject": "用户", "predicate": "喜欢", "object": "茶"}
        pure = {"subject": "用户", "predicate": "居住", "object": "上海"}
        with memory_store.connect(db) as conn:
            memory_entities.merge_fact(conn, mixed, "m_del", now="2026-01-01")
            memory_entities.merge_fact(conn, mixed, "m_keep", now="2026-01-02")
            memory_entities.merge_fact(conn, pure, "m_del", now="2026-01-03")
        fake_hot = mock.Mock()
        fake_hot.get.return_value = {"metadata": {"status": "active"}}
        with (
            mock.patch.object(memory_hot, "get_hot_memory", return_value=fake_hot),
            mock.patch.object(memory_hot, "_update_metadata", return_value=True),
            mock.patch.object(memory_hot, "_mark_cold_stale", return_value=0),
            mock.patch.object(memory_entities, "_refresh_changed_anchors") as refresh,
        ):
            result = memory_hot.set_memory_status(
                ["m_del"], core_settings.STATUS_DELETED, db_path=db
            )
        self.assertEqual(result["updated"], 1)
        refresh.assert_called_once()
        with memory_store.connect(db) as conn:
            rows = {
                row[0]: (row[1], row[2], json.loads(row[3]))
                for row in conn.execute(
                    "SELECT predicate, valid_to, supports, metadata "
                    "FROM memory_edges WHERE type='fact'"
                )
            }
            status = conn.execute(
                "SELECT status FROM memory_nodes WHERE node_id='m_del'"
            ).fetchone()[0]
        self.assertEqual(status, core_settings.STATUS_DELETED)
        self.assertIsNone(rows["喜欢"][0])
        self.assertEqual(rows["喜欢"][1], 1)
        self.assertEqual(rows["喜欢"][2]["evidence"], ["m_keep"])
        self.assertEqual(rows["喜欢"][2]["superseded_evidence"], ["m_del"])
        self.assertIsNotNone(rows["居住"][0])
        self.assertEqual(rows["居住"][2]["closed_reason"], core_settings.STATUS_DELETED)
        self.assertEqual(rows["居住"][2]["superseded_memory_ids"], ["m_del"])

    def test_entities_keep_full_evidence_and_reopen_without_reset(self) -> None:
        db = str(self.root / "entities.sqlite")
        fact = {"subject": "用户", "predicate": "喜欢", "object": "茶"}
        with memory_store.connect(db) as conn:
            for index in range(55):
                memory_entities.merge_fact(conn, fact, f"m{index}", now="2026-01-01")
        with memory_store.connect(db) as conn:
            row = conn.execute(
                "SELECT supports, metadata FROM memory_edges WHERE type='fact'"
            ).fetchone()
        self.assertEqual(row[0], 55)
        self.assertEqual(len(json.loads(row[1])["evidence"]), 55)
        with memory_store.connect(db) as conn:
            memory_entities.merge_fact(conn, fact, "keep1", now="2026-01-02")
            memory_entities.merge_fact(conn, fact, "keep2", now="2026-01-03")
        with mock.patch.object(memory_entities, "_refresh_changed_anchors") as refresh:
            result = memory_entities.reconcile_superseded_memories(
                ["keep1"], db_path=db, now="2026-01-04"
            )
        self.assertEqual(result["closed"], 0)
        self.assertEqual(result["updated_support"], 1)
        refresh.assert_called_once()
        with memory_store.connect(db) as conn:
            row = conn.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges WHERE type='fact'"
            ).fetchone()
            meta = json.loads(row[2])
            self.assertIsNone(row[0])
            self.assertEqual(row[1], len(meta["evidence"]))
            self.assertNotIn("keep1", meta["evidence"])
            self.assertIn("keep1", meta["superseded_evidence"])
            edge_id = conn.execute(
                "SELECT edge_id FROM memory_edges WHERE type='fact'"
            ).fetchone()[0]
            memory_entities._close_fact_edge(conn, edge_id, "2026-01-05", "test")
            conn.execute(
                "UPDATE memory_edges SET metadata=json_set(metadata, '$.custom', 'keep') "
                "WHERE edge_id=?",
                (edge_id,),
            )
        with memory_store.connect(db) as conn:
            action = memory_entities.merge_fact(conn, fact, "new1", now="2026-01-06")
        self.assertEqual(action, "inserted")
        with memory_store.connect(db) as conn:
            row = conn.execute(
                "SELECT valid_to, supports, metadata FROM memory_edges WHERE type='fact'"
            ).fetchone()
            meta = json.loads(row[2])
        self.assertIsNone(row[0])
        self.assertEqual(row[1], 57)
        self.assertEqual(meta["custom"], "keep")
        self.assertEqual(meta["reopen_count"], 1)
        self.assertEqual(meta["reopen_history"][0]["closed_reason"], "test")
        self.assertNotIn("closed_reason", meta)
        self.assertIn("new1", meta["evidence"])
        self.assertIn("keep2", meta["evidence"])
        self.assertNotIn("keep1", meta["evidence"])
        with memory_store.connect(db) as conn:
            row = conn.execute(
                "SELECT edge_id FROM memory_edges WHERE type='fact'"
            ).fetchone()
            memory_entities._close_fact_edge(conn, row[0], "2026-01-07", "again")
        with memory_store.connect(db) as conn:
            memory_entities.merge_fact(conn, fact, "keep2", now="2026-01-08")
        with memory_store.connect(db) as conn:
            supports = conn.execute(
                "SELECT supports FROM memory_edges WHERE type='fact'"
            ).fetchone()[0]
        self.assertEqual(supports, 57)


class EmbedderPrefixTests(unittest.TestCase):
    def test_all_embed_helpers_apply_doc_or_query_prefix(self) -> None:
        fake = mock.Mock()
        fake.encode_doc.side_effect = lambda text: f"doc:{text}"
        fake.encode_query.side_effect = lambda text: f"query:{text}"
        base = core_settings.StorageLayout.from_config(TenantContext.default_local())
        layout = core_settings.StorageLayout(
            qdrant_path=base.qdrant_path,
            mem0_qdrant_path=base.mem0_qdrant_path,
            model_tag=base.model_tag,
            cold_collection=base.cold_collection,
            embedder_model="test-model",
            embedder_spec=fake,
            embedder_dims=2,
            fastembed_cache_dir=base.fastembed_cache_dir,
        )
        _FakeEmbedding.batches = []
        with (
            mock.patch.object(
                core_settings.StorageLayout, "from_config", return_value=layout
            ),
            mock.patch.object(server_embed, "embedder_session", _session_factory()),
        ):
            self.assertIsNotNone(server_embed.embed_doc("alpha"))
            self.assertIsNotNone(server_embed.embed_query("beta"))
            server_embed.embed_texts(["gamma"])
            pooled = server_embed.PooledEmbedder(2, layout)
            list(pooled.embed(["delta"], action="add"))
            list(pooled.embed(["epsilon"], action="search"))
            list(pooled.embed(["zeta"], action="query"))
        self.assertEqual(
            _FakeEmbedding.batches,
            [
                ["doc:alpha"],
                ["query:beta"],
                ["doc:gamma"],
                ["doc:delta"],
                ["query:epsilon"],
                ["query:zeta"],
            ],
        )

    def test_fastembed_patch_passes_memory_action(self) -> None:
        memory_hot._patch_mem0_fastembed()
        from mem0.embeddings.fastembed import FastEmbedEmbedding

        seen: dict[str, Any] = {}

        class Dense:
            def embed(
                self, docs: Iterable[str], action: str | None = None
            ) -> list[np.ndarray]:
                seen["docs"] = list(docs)
                seen["action"] = action
                return [np.array([1.0, 2.0])]

        obj = SimpleNamespace(dense_model=Dense())
        with mock.patch.object(
            memory_hot, "embed_query", return_value=np.array([1.0, 2.0])
        ) as cached:
            vector = FastEmbedEmbedding.embed(obj, "a\nb", "search")
        cached.assert_called_once_with("a b")
        self.assertEqual(seen, {})
        self.assertEqual(vector, [1.0, 2.0])
        added = FastEmbedEmbedding.embed(obj, "c\nd", "add")
        self.assertEqual(seen, {"docs": ["c d"], "action": "add"})
        self.assertEqual(added, [1.0, 2.0])

    def test_bm25_encoder_uses_configured_cache_dir(self) -> None:
        memory_hot._patch_mem0_fastembed()
        from mem0.vector_stores.qdrant import Qdrant as Mem0Qdrant

        layout = SimpleNamespace(fastembed_cache_dir=f"{SLASH_TMP}/gateway-fastembed")
        fake_encoder = object()
        encoder_cls = mock.Mock(return_value=fake_encoder)
        store = object.__new__(Mem0Qdrant)
        store._bm25_encoder = None
        with (
            mock.patch.object(memory_hot, "_resolve_context", return_value=None),
            mock.patch.object(memory_hot, "_layout", return_value=layout),
            mock.patch("fastembed.SparseTextEmbedding", encoder_cls),
        ):
            self.assertIs(store._get_bm25_encoder(), fake_encoder)
        encoder_cls.assert_called_once_with(
            model_name="Qdrant/bm25", cache_dir=f"{SLASH_TMP}/gateway-fastembed"
        )

    def test_hot_autocalibrate_uses_query_prefix(self) -> None:
        vec = np.array([0.5, 0.5], dtype=np.float32)
        hits = [SimpleNamespace(id="p1", score=0.8)]
        store = mock.Mock()
        store.search.return_value = hits
        memory = SimpleNamespace(vector_store=store, embedding_model=mock.Mock())
        memory.embedding_model.embed.side_effect = AssertionError("raw embed")
        with (
            mock.patch.object(
                server_embed, "embed_query", return_value=vec
            ) as embed_query,
            mock.patch(
                "agent_gateway.core.runtime_state.get_hot_memory",
                return_value=memory,
            ),
        ):
            out = autocalibrate._hot_search("probe")
        embed_query.assert_called_once()
        self.assertEqual(embed_query.call_args.args[0], "probe")
        self.assertEqual(out, [("p1", 0.8)])
        self.assertEqual(store.search.call_args.kwargs["vectors"], vec.tolist())


class _FakeEmbedding:
    batches: list[list[str]] = []

    def __init__(self, **_kwargs: Any) -> None:
        pass

    def embed(self, documents: Iterable[str], **_kwargs: Any) -> Iterator[np.ndarray]:
        _FakeEmbedding.batches.append(list(documents))
        for _ in documents:
            yield np.zeros(2, dtype=np.float32)


def _session_factory() -> Callable[..., AbstractContextManager[_FakeEmbedding]]:
    from contextlib import contextmanager

    @contextmanager
    def _session(*_args: Any, **_kwargs: Any) -> Iterator[_FakeEmbedding]:
        yield _FakeEmbedding()

    return _session


class LockCleanupTests(unittest.TestCase):
    def test_stale_lock_is_archived_with_backup_and_live_lock_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / ".lock"
            lock.write_text("pid: 999", encoding="utf-8")
            cleaned = memory_runtime.cleanup_qdrant_locks([str(root)])
            self.assertEqual(len(cleaned), 1)
            self.assertEqual(cleaned[0]["previous"], "pid: 999")
            self.assertFalse(lock.exists())
            backup = Path(cleaned[0]["backup"])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_text(encoding="utf-8"), "pid: 999")
            lock.write_text("live", encoding="utf-8")
            from agent_gateway.core.platform import PlatformLockBusy

            with mock.patch.object(
                memory_runtime, "file_lock", side_effect=PlatformLockBusy("busy")
            ):
                with self.assertRaises(RuntimeError):
                    memory_runtime.cleanup_qdrant_locks([str(root)])
            self.assertEqual(lock.read_text(encoding="utf-8"), "live")


if __name__ == "__main__":
    unittest.main()
