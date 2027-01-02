"""gateway-edge tenant routing, health aggregation, progress and isolation."""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.types import TextContent
from starlette.testclient import TestClient

from agent_gateway.core import prompt_loader
from agent_gateway.core.tenant import (
    StaticTenantResolver,
    TenantContext,
    bind_tenant_context,
)
from agent_gateway.services.edge import routes as edge_routes
from agent_gateway.services.edge.app import build_asgi, build_mcp_server
from agent_gateway.services.edge.mesh_runtime import MeshRuntime
from agent_gateway.services.ipc.protocol import RpcProgress, RpcResponse
from agent_gateway.services.mesh import state as mesh_state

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


class _FakeMemoryClient:
    def __init__(self) -> None:
        self.tool_calls: list[tuple[str, str]] = []
        self.rest_calls: list[tuple[str, str]] = []
        self.health_fail = False
        self.closed = False

    async def tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
        *,
        on_progress: Any = None,
    ) -> dict[str, Any]:
        self.tool_calls.append((name, context.tenant_id))
        return {"tenant_id": context.tenant_id, "name": name, "arguments": arguments}

    async def rest(
        self,
        method: str,
        context: TenantContext,
        *,
        http_method: str = "POST",
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self.rest_calls.append((method, context.tenant_id))
        return {
            "status_code": 200,
            "body": {
                "tenant_id": context.tenant_id,
                "method": method,
                "method_http": http_method,
                "query": query or {},
                "body": body or {},
            },
            "headers": {"X-Trace-Id": f"trace-{context.tenant_id}"},
        }

    async def service_health(self, context: TenantContext) -> dict[str, Any]:
        if self.health_fail:
            raise RuntimeError("worker down")
        return {
            "status": "ok",
            "memory_network": {"tenant_id": context.tenant_id},
            "quality": {"tenant_id": context.tenant_id},
            "schedules": {},
        }

    async def call(
        self,
        method: str,
        params: dict[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return {"tenant_id": context.tenant_id, "method": method}

    async def close(self) -> None:
        self.closed = True


class _FakeSchedulerClient:
    def __init__(self) -> None:
        self.closed = False

    async def status(self, context: TenantContext) -> dict[str, Any]:
        return {"tenant_id": context.tenant_id}

    async def close(self) -> None:
        self.closed = True


class EdgeTenantRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ctx1 = TenantContext("t1", "u1", str(root / "a"))
        self.ctx2 = TenantContext("t2", "u2", str(root / "b"))
        Path(self.ctx1.root).mkdir()
        Path(self.ctx2.root).mkdir()
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = private.public_key().public_numbers()

        def b64(value: int) -> str:
            raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

        jwk = {
            "kty": "RSA",
            "kid": "rs1",
            "use": "sig",
            "alg": "RS256",
            "n": b64(numbers.n),
            "e": b64(numbers.e),
        }
        now = int(time.time())
        self.tokens: dict[str, str] = {}
        for ctx, token in ((self.ctx1, "token-t1"), (self.ctx2, "token-t2")):
            (Path(ctx.root) / "jwks.json").write_text(
                json.dumps({"keys": [jwk]}), encoding="utf-8"
            )
            (Path(ctx.root) / "agent-gateway.yaml").write_text(
                "server:\n"
                "  auth:\n"
                "    mode: jwt\n"
                '    members: ["*"]\n'
                "    jwt:\n"
                "      issuer: https://issuer.test\n"
                "      audience: gateway\n"
                "      jwksFile: jwks.json\n"
                f"  mesh:\n    token: {token}\n",
                encoding="utf-8",
            )
            self.tokens[ctx.tenant_id] = jwt.encode(
                {
                    "iss": "https://issuer.test",
                    "aud": "gateway",
                    "sub": ctx.user_id,
                    "tenant_id": ctx.tenant_id,
                    "scope_ids": [f"personal:{ctx.tenant_id}:{ctx.user_id}"],
                    "agent_id": "agent-1",
                    "exp": now + 300,
                    "iat": now,
                },
                private,
                algorithm="RS256",
                headers={"kid": "rs1"},
            )
        from agent_gateway.core import auth, config_loader

        config_loader.reset_cache()
        auth.clear_jwks_caches()
        self.resolver = StaticTenantResolver([self.ctx1, self.ctx2])
        self.client = _FakeMemoryClient()
        self.scheduler = _FakeSchedulerClient()
        self.app = build_asgi(
            memory_client=self.client,
            scheduler_client=self.scheduler,
            resolver=self.resolver,
            port=9001,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call_tool(self, client: TestClient, tenant: str, name: str) -> str:
        headers = {
            **ACCEPT,
            "X-Tenant-Id": tenant,
            "Authorization": f"Bearer {self.tokens[tenant]}",
        }
        client.post("/", json=INITIALIZE, headers=headers)
        response = client.post(
            "/",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name, "arguments": {"keywords": ["k"]}},
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_dual_tenant_tool_and_rest_routing(self) -> None:
        with TestClient(
            self.app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
        ) as client:
            first = self._call_tool(client, "t1", "recall")
            second = self._call_tool(client, "t2", "recall")
            self.assertIn('\\"tenant_id\\": \\"t1\\"', first)
            self.assertIn('\\"tenant_id\\": \\"t2\\"', second)
            rest = client.get(
                "/api/memories/recent?limit=5",
                headers={
                    "X-Tenant-Id": "t2",
                    "Authorization": f"Bearer {self.tokens['t2']}",
                },
            )
            self.assertEqual(rest.status_code, 200)
            self.assertEqual(rest.json()["tenant_id"], "t2")
            self.assertEqual(rest.json()["method"], "rest.memories.recent")
            self.assertEqual(rest.headers["X-Trace-Id"], "trace-t2")
        self.assertEqual(self.client.tool_calls, [("recall", "t1"), ("recall", "t2")])
        self.assertEqual(self.client.rest_calls, [("rest.memories.recent", "t2")])

    def test_missing_or_unknown_tenant_rejected(self) -> None:
        with TestClient(
            self.app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
        ) as client:
            public = client.get("/health")
            self.assertEqual(public.status_code, 200)
            self.assertNotIn("tenant_id", public.json())
            missing = client.get("/api/runtime/status")
            self.assertEqual(missing.status_code, 401)
            unknown = client.get("/api/runtime/status", headers={"X-Tenant-Id": "nope"})
            self.assertIn(unknown.status_code, (400, 401))

    def test_health_compatible_fields_and_components(self) -> None:
        headers = {
            "X-Tenant-Id": "t1",
            "Authorization": f"Bearer {self.tokens['t1']}",
        }
        with (
            TestClient(
                self.app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
            ) as client,
            mock.patch(
                "agent_gateway.services.rest.routes.HEALTH_READINESS_MIN_INTERVAL_S",
                0.0,
            ),
        ):
            response = client.get("/health", headers=headers)
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["status"], "degraded")
            self.assertEqual(payload["service"], "mino-brain")
            self.assertFalse(payload["ready"])
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                payload = client.get("/health", headers=headers).json()
                if payload["readiness"]["ready"]:
                    break
                time.sleep(0.01)
            self.assertEqual(payload["status"], "ok")
            self.assertTrue(payload["ready"])
            self.assertEqual(payload["memory_network"], {"tenant_id": "t1"})
            self.assertEqual(payload["components"]["memory_worker"]["status"], "ok")
            self.assertEqual(payload["components"]["gateway_edge"]["status"], "ok")
            self.assertEqual(payload["components"]["scheduler_worker"]["status"], "ok")
            self.client.health_fail = True
            degraded: dict[str, Any] = client.get("/health", headers=headers).json()
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                degraded = client.get("/health", headers=headers).json()
                if (
                    degraded["readiness"]["components"]
                    .get("memory_worker", {})
                    .get("status")
                    == "unavailable"
                ):
                    break
                time.sleep(0.01)
        self.assertEqual(degraded["status"], "degraded")
        self.assertFalse(degraded["ready"])
        self.assertFalse(degraded["readiness"]["ready"])
        self.assertEqual(
            degraded["components"]["memory_worker"]["status"], "unavailable"
        )

    def test_tools_list_matches_contract_surface(self) -> None:
        mcp = build_mcp_server(self.client)
        tools = asyncio.run(mcp.list_tools())
        names = {tool.name for tool in tools}
        for name in (
            "remember",
            "remember_batch",
            "recall",
            "catch_up",
            "forget",
            "set_memory_processed",
            "memory_get",
            "memory_graph",
            "memory_expand",
            "anchor_get",
            "anchor_list",
            "project_lookup",
            "project_impact",
            "tool_resource",
            "websearch_engine",
            "read_url",
            "service_list",
        ):
            self.assertIn(name, names)


class EdgeProgressBridgeTests(unittest.TestCase):
    def test_dispatcher_bridges_ipc_progress_to_mcp_context(self) -> None:
        seen: list[tuple[int, int, str]] = []

        class _Ctx:
            async def report_progress(
                self, value: int, total: int, message: str
            ) -> None:
                seen.append((value, total, message))

        class _StreamClient:
            async def stream(
                self, method: str, params: dict[str, Any], context: TenantContext
            ) -> Any:
                assert method == "tool.recall"
                yield RpcProgress("r1", 1, 2, "half")
                yield RpcProgress("r1", 2, 2, "done")
                yield RpcResponse("r1", {"results": []}, "rt")

        dispatcher = edge_routes.EdgeToolDispatcher(_StreamClient())
        with (
            bind_tenant_context(TenantContext.default_local()),
            mock.patch.object(
                edge_routes,
                "current_tenant_context",
                return_value=TenantContext.default_local(),
            ),
        ):
            result = asyncio.run(
                dispatcher.dispatch("recall", {"keywords": ["k"], "_ctx": _Ctx()})
            )
        self.assertEqual(seen, [(1, 2, "half"), (2, 2, "done")])
        self.assertIsInstance(result[0], TextContent)
        self.assertIn("results", result[0].text)


class EdgeIsolationTests(unittest.TestCase):
    def test_prompt_cache_is_scoped_per_tenant_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx1 = TenantContext("t1", "u1", str(root / "a"))
            ctx2 = TenantContext("t2", "u2", str(root / "b"))
            for ctx, marker in ((ctx1, "tenant-one"), (ctx2, "tenant-two")):
                prompts = Path(ctx.root) / "prompts"
                prompts.mkdir(parents=True)
                (prompts / "translate.md").write_text(
                    "---\n"
                    "name: translate\n"
                    "group: translation\n"
                    "placeholders: [source, target]\n"
                    "json_keys: []\n"
                    "---\n"
                    f"{marker} {{source}} -> {{target}}\n",
                    encoding="utf-8",
                )
            prompt_loader.clear_cache()
            with bind_tenant_context(ctx1):
                first = prompt_loader.prompt("translate", source="en", target="zh")
            with bind_tenant_context(ctx2):
                second = prompt_loader.prompt("translate", source="en", target="zh")
            self.assertEqual(first, "tenant-one en -> zh\n")
            self.assertEqual(second, "tenant-two en -> zh\n")
            cleared = prompt_loader.clear_cache(context=ctx1)
            self.assertEqual(cleared, 1)
            with bind_tenant_context(ctx2):
                self.assertEqual(
                    prompt_loader.prompt("translate", source="en", target="zh"),
                    "tenant-two en -> zh\n",
                )
            prompt_loader.clear_cache()

    def test_mesh_runtime_isolates_tenant_routers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx1 = TenantContext("t1", "u1", str(root / "a"))
            ctx2 = TenantContext("t2", "u2", str(root / "b"))
            for ctx in (ctx1, ctx2):
                Path(ctx.root).mkdir(parents=True)
                (Path(ctx.root) / "agent-gateway.yaml").write_text(
                    "server:\n  mesh:\n    enabled: true\n    gatewayId: gw-"
                    + ctx.tenant_id
                    + "\n",
                    encoding="utf-8",
                )
            runtime = MeshRuntime()
            entry1 = runtime.entry(ctx1)
            entry2 = runtime.entry(ctx2)
            assert entry1 is not None and entry2 is not None
            self.assertIsNot(entry1.router, entry2.router)
            self.assertTrue(str(entry1.settings.data_dir).startswith(ctx1.root))
            self.assertTrue(str(entry2.settings.data_dir).startswith(ctx2.root))
            with bind_tenant_context(ctx1), runtime.bind(ctx1):
                self.assertIs(mesh_state.get_router(), entry1.router)
                with bind_tenant_context(ctx2), runtime.bind(ctx2):
                    self.assertIs(mesh_state.get_router(), entry2.router)
                self.assertIs(mesh_state.get_router(), entry1.router)
            self.assertNotEqual(entry1.settings.gateway_id, entry2.settings.gateway_id)

    def test_edge_has_no_domain_storage_imports(self) -> None:
        src = Path(__file__).resolve().parents[1] / "src" / "agent_gateway"
        forbidden = (
            "agent_gateway.services.memory.store",
            "agent_gateway.services.memory.hot",
            "agent_gateway.services.memory.runtime",
            "agent_gateway.services.memory.service",
            "agent_gateway.services.memory.sync_store",
            "agent_gateway.services.memory.projection",
            "agent_gateway.services.scheduler",
            "agent_gateway.services.proxy",
            "qdrant_client",
        )
        for folder in (src / "services" / "edge", src / "services" / "rest"):
            for path in folder.glob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    names: list[str] = []
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        names = [node.module]
                    for name in names:
                        for blocked in forbidden:
                            self.assertFalse(
                                name == blocked or name.startswith(blocked + "."),
                                f"{path.name} imports {name}",
                            )
        self.assertFalse((src / "services" / "mcp" / "server.py").exists())
        self.assertFalse((src / "services" / "mcp" / "server_app.py").exists())
        self.assertFalse((src / "services" / "mcp" / "server_rest_api.py").exists())

    def test_edge_import_has_no_disk_side_effects(self) -> None:
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cache = Path(tmp) / "cache"
            env = {
                **os.environ,
                "GATEWAY_HOME": str(home),
                "GATEWAY_CACHE": str(cache),
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import agent_gateway.services.edge.server as s; print(callable(s.main))",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("True", proc.stdout)
            self.assertFalse(home.exists())
            self.assertFalse(cache.exists())


if __name__ == "__main__":
    unittest.main()
