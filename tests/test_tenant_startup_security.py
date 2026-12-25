"""Tests for tenant startup security, mesh tenant headers and gatewayId."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from starlette.applications import Starlette
from starlette.testclient import TestClient

from agent_gateway.core import config_loader
from agent_gateway.core.auth import AuthConfigError
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.edge.server import validate_tenant_security
from agent_gateway.services.mesh import settings as mesh_settings
from agent_gateway.services.mesh.api import build_mesh_routes
from agent_gateway.services.mesh.models import MeshMessage
from agent_gateway.services.mesh.registry import FileRegistry
from agent_gateway.services.mesh.router import Router
from agent_gateway.services.mesh.transport import (
    DirectoryTransport,
    HTTPTransport,
    Peer,
)


class _DummyCard:
    owner_gateway = "peer"
    endpoint = "http://127.0.0.1:9002"
    transport = "http"


class StartupSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _context(self, tenant: str, yaml: str) -> TenantContext:
        root = self.root / tenant
        root.mkdir(parents=True, exist_ok=True)
        (root / "agent-gateway.yaml").write_text(yaml, encoding="utf-8")
        config_loader._cache.clear()
        return TenantContext(tenant, "u-" + tenant, str(root))

    def test_named_tenant_requires_explicit_auth_mode(self) -> None:
        ctx = self._context("acme", "server:\n  mesh:\n    token: t\n")
        with self.assertRaises(AuthConfigError) as caught:
            validate_tenant_security([ctx], bind_host="127.0.0.1")
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_named_tenant_jwt_requires_issuer_audience_jwks(self) -> None:
        ctx = self._context(
            "acme",
            "server:\n  auth:\n    mode: jwt\n    jwt:\n      issuer: https://i\n",
        )
        with self.assertRaises(AuthConfigError):
            validate_tenant_security([ctx], bind_host="127.0.0.1")

    def test_explicit_local_requires_loopback_bind(self) -> None:
        ctx = self._context("acme", "server:\n  auth:\n    mode: local\n")
        validate_tenant_security([ctx], bind_host="127.0.0.1")
        with self.assertRaises(AuthConfigError) as caught:
            validate_tenant_security([ctx], bind_host="0.0.0.0")
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_local_tenant_default_passes_loopback_only(self) -> None:
        local = TenantContext("local", "alice", str(self.root))
        validate_tenant_security([local], bind_host="127.0.0.1")
        with self.assertRaises(AuthConfigError):
            validate_tenant_security([local], bind_host="0.0.0.0")

    def test_jwt_tenant_with_valid_config_passes(self) -> None:
        jwks = self.root / "jwks.json"
        jwks.write_text(json.dumps({"keys": []}), encoding="utf-8")
        ctx = self._context(
            "acme",
            f"""
server:
  auth:
    mode: jwt
    jwt:
      issuer: https://issuer.test
      audience: gateway
      jwksFile: {jwks}
""",
        )
        validate_tenant_security([ctx], bind_host="0.0.0.0")

    def test_duplicate_gateway_id_fails(self) -> None:
        first = self._context(
            "acme",
            "server:\n  auth:\n    mode: local\n  mesh:\n    gatewayId: same\n",
        )
        second = self._context(
            "beta",
            "server:\n  auth:\n    mode: local\n  mesh:\n    gatewayId: same\n",
        )
        with self.assertRaises(AuthConfigError) as caught:
            validate_tenant_security([first, second], bind_host="127.0.0.1")
        self.assertEqual(caught.exception.code, "invalid_request")

    def test_conflicting_ports_fail(self) -> None:
        first = self._context(
            "acme",
            "server:\n  auth:\n    mode: local\n  mcp:\n    port: 9001\n",
        )
        second = self._context(
            "beta",
            "server:\n  auth:\n    mode: local\n  mcp:\n    port: 9002\n",
        )
        with mock.patch.dict(os.environ, {"MCP_PORT": ""}):
            with self.assertRaises(AuthConfigError) as caught:
                validate_tenant_security([first, second], bind_host="127.0.0.1")
        self.assertEqual(caught.exception.code, "invalid_request")

    def test_default_gateway_id_is_tenant_scoped(self) -> None:
        first = self._context("acme", "server:\n  auth:\n    mode: local\n")
        second = self._context("beta", "server:\n  auth:\n    mode: local\n")
        local = TenantContext("local", "u", str(self.root))
        ids: set[str] = set()
        for context in (first, second, local):
            settings = mesh_settings.load(True, context)
            self.assertIsNotNone(settings)
            assert settings is not None
            ids.add(settings.gateway_id)
        self.assertEqual(len(ids), 3)
        local_settings = mesh_settings.load(True, local)
        self.assertIsNotNone(local_settings)
        assert local_settings is not None
        self.assertTrue(local_settings.gateway_id.startswith("gw-"))

    def test_conflicting_bind_hosts_fail(self) -> None:
        first = self._context(
            "acme",
            "server:\n  auth:\n    mode: local\n  mcp:\n    bind: 127.0.0.1\n",
        )
        second = self._context(
            "beta",
            "server:\n  auth:\n    mode: local\n  mcp:\n    bind: localhost\n",
        )
        with self.assertRaises(AuthConfigError) as caught:
            validate_tenant_security([first, second])
        self.assertEqual(caught.exception.code, "invalid_request")


class MeshTenantHeaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.captured: list[httpx.Request] = []

    def _client(self) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            self.captured.append(request)
            return httpx.Response(200, json={"ok": True})

        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_outbound_carries_tenant_headers(self) -> None:
        transport = HTTPTransport(
            [Peer(name="peer", base_url="http://127.0.0.1:9002", token="peer-token")],
            client=self._client(),
            tenant_id="acme",
            issuer="https://issuer.acme",
        )
        message = MeshMessage(
            id="m1", kind="notify", sender="a", recipient="b", payload={"text": "hi"}
        )
        transport.deliver(_DummyCard(), message)  # type: ignore[arg-type]
        headers = self.captured[-1].headers
        self.assertEqual(headers["x-tenant-id"], "acme")
        self.assertEqual(headers["x-issuer"], "https://issuer.acme")
        self.assertEqual(headers["authorization"], "Bearer peer-token")

    def test_outbound_falls_back_to_bound_context(self) -> None:
        tenant_root = self.root / "t"
        tenant_root.mkdir()
        (tenant_root / "agent-gateway.yaml").write_text(
            "server:\n  auth:\n    mode: jwt\n    jwt:\n      issuer: https://ctx.issuer\n",
            encoding="utf-8",
        )
        config_loader._cache.clear()
        context = TenantContext("tenant-a", "u", str(tenant_root))
        transport = HTTPTransport(
            [Peer(name="peer", base_url="http://127.0.0.1:9002", token="t")],
            client=self._client(),
        )
        message = MeshMessage(
            id="m1", kind="notify", sender="a", recipient="b", payload={"text": "hi"}
        )
        with bind_tenant_context(context):
            transport.deliver(_DummyCard(), message)  # type: ignore[arg-type]
        headers = self.captured[-1].headers
        self.assertEqual(headers["x-tenant-id"], "tenant-a")
        self.assertEqual(headers["x-issuer"], "https://ctx.issuer")

    def test_peer_tokens_are_tenant_scoped(self) -> None:
        first_root = self.root / "one"
        second_root = self.root / "two"
        for root, token in ((first_root, "token-one"), (second_root, "token-two")):
            root.mkdir()
            (root / "agent-gateway.yaml").write_text(
                "server:\n"
                "  mesh:\n"
                "    peers:\n"
                "      - name: peer\n"
                "        baseUrl: http://127.0.0.1:9002\n"
                f"        token: {token}\n",
                encoding="utf-8",
            )
        config_loader._cache.clear()
        one = mesh_settings.load(True, TenantContext("one", "u", str(first_root)))
        two = mesh_settings.load(True, TenantContext("two", "u", str(second_root)))
        self.assertIsNotNone(one)
        self.assertIsNotNone(two)
        assert one is not None and two is not None
        self.assertEqual(one.peers[0].token, "token-one")
        self.assertEqual(two.peers[0].token, "token-two")

    def test_cross_tenant_peer_token_rejected(self) -> None:
        registry = FileRegistry(self.root / "mesh", "gw-1")
        router = Router(
            registry,
            DirectoryTransport(self.root / "mesh" / "inbox"),
            gateway_id="gw-1",
        )
        app = Starlette(
            routes=build_mesh_routes(router, "token-t1", "gw-1", "http://x")
        )
        client = TestClient(
            app, base_url="http://127.0.0.1:9001", client=("10.0.0.5", 5000)
        )
        with client:
            wrong = client.get(
                "/mesh/health", headers={"Authorization": "Bearer token-t2"}
            )
            self.assertEqual(wrong.status_code, 401)
            self.assertEqual(wrong.json()["error_code"], "unauthorized")
            right = client.get(
                "/mesh/health", headers={"Authorization": "Bearer token-t1"}
            )
            self.assertEqual(right.status_code, 200)


if __name__ == "__main__":
    unittest.main()
