"""Token-proxy multi-tenant auth matrix, startup validation and isolation."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import jwt
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import rsa

from agent_gateway.core import auth, config_loader
from agent_gateway.core.tenant import (
    TenantContext,
    TenantError,
    current_tenant_context,
)
from agent_gateway.services.proxy import (
    proxy_config,
    proxy_models,
    proxy_state,
    token_proxy,
    usage_constants,
    usage_db,
)
from agent_gateway.services.proxy.proxy_config import ProxyConfig


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rsa_key() -> tuple[Any, dict[str, Any]]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.public_key().public_numbers()
    return private, {
        "kty": "RSA",
        "kid": "rs1",
        "use": "sig",
        "alg": "RS256",
        "n": _b64(numbers.n),
        "e": _b64(numbers.e),
    }


class _Upstream:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.server: Any = None

    async def handle(self, request: web.Request) -> web.Response:
        raw = await request.read()
        self.requests.append({"path": request.path, "body": json.loads(raw or b"{}")})
        return web.json_response(
            {
                "id": "resp",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
            }
        )


class ProxyMultitenantAuthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_a = self.base / "tenant-a"
        self.root_b = self.base / "tenant-b"
        self.root_local = self.base / "local"
        for root in (self.root_a, self.root_b, self.root_local):
            root.mkdir()
        self.private, jwk = _rsa_key()
        for root in (self.root_a, self.root_b):
            (root / "jwks.json").write_text(
                json.dumps({"keys": [jwk]}), encoding="utf-8"
            )
            (root / "agent-gateway.yaml").write_text(
                """
server:
  auth:
    mode: jwt
    members: ["*"]
    jwt:
      issuer: https://issuer.test
      audience: gateway
      jwksFile: jwks.json
""",
                encoding="utf-8",
            )
        config_loader.reset_cache()
        auth.clear_jwks_caches()
        auth.reset_denied_counts()
        self.addCleanup(config_loader.reset_cache)
        self.addCleanup(auth.clear_jwks_caches)
        self.addCleanup(auth.reset_denied_counts)
        self.addCleanup(self._tmp.cleanup)
        self.ctx_a = TenantContext("tenant-a", "user-a", str(self.root_a))
        self.ctx_b = TenantContext("tenant-b", "user-b", str(self.root_b))
        self.ctx_local = TenantContext.default_local()

    def _token(
        self,
        tenant: str,
        user: str,
        *,
        scopes: list[str] | None = None,
        writable: list[str] | None = None,
        agent: str = "agent-1",
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": "https://issuer.test",
            "aud": "gateway",
            "sub": user,
            "tenant_id": tenant,
            "scope_ids": scopes or [f"personal:{tenant}:{user}"],
            "agent_id": agent,
            "exp": now + 300,
            "iat": now,
        }
        if writable is not None:
            payload["writable_scope_ids"] = writable
        return jwt.encode(
            payload, self.private, algorithm="RS256", headers={"kid": "rs1"}
        )

    def _start_env(self, entries: list[dict[str, str]]) -> None:
        patcher = mock.patch.dict(
            os.environ,
            {"GATEWAY_TENANTS": json.dumps(entries)},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_local_base_with_named_table_enforces_jwt(self) -> None:
        self._start_env(
            [{"tenant_id": "tenant-a", "user_id": "user-a", "root": str(self.root_a)}]
        )
        proxy = TestClient(TestServer(token_proxy.create_app(self.ctx_local)))
        await proxy.start_server()
        try:
            no_header = await proxy.get("/usage/summary")
            self.assertEqual(no_header.status, 401)
            for bad_auth in ("garbage", "Bearer forged", "Bearer "):
                bogus = await proxy.get(
                    "/usage/summary", headers={"Authorization": bad_auth}
                )
                self.assertEqual(bogus.status, 401, bad_auth)
                bogus_open = await proxy.post(
                    "/open/v1/chat/completions",
                    json={"model": "m", "messages": []},
                    headers={"Authorization": bad_auth},
                )
                self.assertEqual(bogus_open.status, 401, bad_auth)
            no_token = await proxy.get(
                "/usage/summary", headers={"x-tenant-id": "tenant-a"}
            )
            self.assertEqual(no_token.status, 401)
            valid = await proxy.get(
                "/usage/summary",
                headers={
                    "Authorization": f"Bearer {self._token('tenant-a', 'user-a')}"
                },
            )
            self.assertEqual(valid.status, 200)
            other = await proxy.get(
                "/usage/summary",
                headers={
                    "x-tenant-id": "tenant-b",
                    "Authorization": f"Bearer {self._token('tenant-b', 'user-b')}",
                },
            )
            self.assertIn(other.status, (400, 401))
            unknown = await proxy.get(
                "/usage/summary",
                headers={
                    "x-tenant-id": "missing-tenant",
                    "Authorization": f"Bearer {self._token('tenant-a', 'user-a')}",
                },
            )
            self.assertEqual(unknown.status, 401)
            mismatch = await proxy.get(
                "/usage/summary",
                headers={
                    "x-tenant-id": "missing-tenant",
                    "Authorization": f"Bearer {self._token('tenant-a', 'user-a')}",
                },
            )
            self.assertEqual(mismatch.status, 401)
        finally:
            await proxy.close()

    def test_named_base_missing_auth_mode_exits_2(self) -> None:
        (self.root_a / "agent-gateway.yaml").write_text(
            "server:\n  auth:\n    members: [user-a]\n", encoding="utf-8"
        )
        config_loader.reset_cache()
        with mock.patch.dict(
            os.environ,
            {
                "GATEWAY_TENANTS": json.dumps(
                    [
                        {
                            "tenant_id": "tenant-a",
                            "user_id": "user-a",
                            "root": str(self.root_a),
                        }
                    ]
                )
            },
            clear=False,
        ):
            with self.assertRaises(SystemExit) as caught:
                token_proxy.main()
        self.assertEqual(caught.exception.code, 2)

    def test_named_base_local_mode_exits_2(self) -> None:
        (self.root_a / "agent-gateway.yaml").write_text(
            "server:\n  auth:\n    mode: local\n    members: [user-a]\n",
            encoding="utf-8",
        )
        config_loader.reset_cache()
        with mock.patch.dict(
            os.environ,
            {
                "GATEWAY_TENANTS": json.dumps(
                    [
                        {
                            "tenant_id": "tenant-a",
                            "user_id": "user-a",
                            "root": str(self.root_a),
                        }
                    ]
                )
            },
            clear=False,
        ):
            with self.assertRaises(SystemExit) as caught:
                token_proxy.main()
        self.assertEqual(caught.exception.code, 2)

    def test_invalid_tenant_table_not_swallowed(self) -> None:
        with mock.patch.dict(
            os.environ, {"GATEWAY_TENANTS": json.dumps("bad")}, clear=False
        ):
            with self.assertRaises((TenantError, ValueError)):
                token_proxy._proxy_contexts(None, None)
            with self.assertRaises((TenantError, ValueError)):
                token_proxy.create_app(None)

    async def test_internal_token_authenticates_named_tenant_loopback(self) -> None:
        for ctx in (self.ctx_a, self.ctx_b):
            usage_db.init_db(ctx)
            usage_db.init_tool_output_db(ctx)
        proxy = TestClient(
            TestServer(
                token_proxy.create_app(self.ctx_a, contexts=[self.ctx_a, self.ctx_b])
            )
        )
        await proxy.start_server()
        try:
            no_env = await proxy.get(
                "/usage/summary",
                headers={
                    "X-Gateway-Internal-Token": "secret",
                    "x-tenant-id": "tenant-a",
                },
            )
            self.assertEqual(no_env.status, 401)
            with mock.patch.dict(
                os.environ, {"GATEWAY_INTERNAL_TOKEN": "secret"}, clear=False
            ):
                ok = await proxy.get(
                    "/usage/summary",
                    headers={
                        "X-Gateway-Internal-Token": "secret",
                        "x-tenant-id": "tenant-a",
                    },
                )
                self.assertEqual(ok.status, 200)
                wrong = await proxy.get(
                    "/usage/summary",
                    headers={
                        "X-Gateway-Internal-Token": "wrong",
                        "x-tenant-id": "tenant-a",
                    },
                )
                self.assertEqual(wrong.status, 401)
                missing_tenant = await proxy.get(
                    "/usage/summary",
                    headers={"X-Gateway-Internal-Token": "secret"},
                )
                self.assertEqual(missing_tenant.status, 401)
        finally:
            await proxy.close()

    async def test_concurrent_tenant_requests_isolate_usage(self) -> None:
        upstream_a, upstream_b = _Upstream(), _Upstream()
        for upstream in (upstream_a, upstream_b):
            app = web.Application()
            app.router.add_route("*", "/{path:.*}", upstream.handle)
            server = TestServer(app)
            await server.start_server()
            upstream.server = server
            self.addAsyncCleanup(server.close)
        for ctx in (self.ctx_a, self.ctx_b):
            usage_db.init_db(ctx)
            usage_db.init_tool_output_db(ctx)

        def config_for(*args: Any, **kwargs: Any) -> ProxyConfig:
            bound = current_tenant_context() or self.ctx_a
            upstream = upstream_b if bound.tenant_id == "tenant-b" else upstream_a
            providers = [
                {
                    "name": f"{bound.tenant_id}-provider",
                    "url": f"http://127.0.0.1:{upstream.server.port}",
                    "api_format": "openai",
                    "api_key": "",
                    "models": ["test-model"],
                }
            ]
            return replace(
                ProxyConfig.from_config(bound),
                providers_json=json.dumps(providers),
                providers=tuple(providers),
                tool_output_dedup_enabled=False,
                response_note_enabled=False,
            )

        patches = []
        for module in (proxy_config, proxy_state, proxy_models, token_proxy):
            patcher = mock.patch.object(
                module, "get_proxy_config", side_effect=config_for
            )
            patcher.start()
            patches.append(patcher)

        def _stop_patches() -> None:
            for patcher in reversed(patches):
                patcher.stop()

        self.addCleanup(_stop_patches)
        setattr(proxy_state, "_logged_first_body", True)
        proxy = TestClient(
            TestServer(
                token_proxy.create_app(self.ctx_a, contexts=[self.ctx_a, self.ctx_b])
            )
        )
        await proxy.start_server()
        try:
            tokens = {
                "a": self._token(
                    "tenant-a", "user-a", scopes=["personal:tenant-a:user-a"]
                ),
                "b": self._token(
                    "tenant-b", "user-b", scopes=["personal:tenant-b:user-b"]
                ),
            }
            body = {
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
            }
            responses = await asyncio.gather(
                *[
                    proxy.post(
                        "/v1/chat/completions",
                        headers={"Authorization": f"Bearer {tokens[key]}"},
                        json=body,
                    )
                    for key in ("a", "b", "a", "b")
                ]
            )
            self.assertEqual([r.status for r in responses], [200, 200, 200, 200])
            self.assertEqual(len(upstream_a.requests), 2)
            self.assertEqual(len(upstream_b.requests), 2)
            rows_a = self._usage_rows(self.ctx_a)
            rows_b = self._usage_rows(self.ctx_b)
            self.assertEqual(len(rows_a), 2)
            self.assertEqual(len(rows_b), 2)
            self.assertTrue(all(row[0] == "tenant-a" for row in rows_a))
            self.assertTrue(all(row[0] == "tenant-b" for row in rows_b))
            self.assertTrue(all(row[1] == "user-a" for row in rows_a))
            self.assertTrue(all(row[1] == "user-b" for row in rows_b))
        finally:
            await proxy.close()

    @staticmethod
    def _usage_rows(ctx: TenantContext) -> list[tuple[Any, ...]]:
        with sqlite3.connect(usage_constants.db_path(ctx)) as conn:
            return conn.execute(
                "SELECT tenant_id, user_id, scope_id, agent_id FROM api_usage"
            ).fetchall()


if __name__ == "__main__":
    unittest.main()
