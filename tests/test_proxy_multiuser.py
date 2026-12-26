"""Stage 2 token-proxy multi-user and multi-tenant tests."""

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

from agent_gateway.cli import env_builder
from agent_gateway.core import auth, config_loader
from agent_gateway.core.tenant import (
    TenantContext,
    TenantError,
    current_tenant_context,
    tenant_from_env,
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
    jwk = {
        "kty": "RSA",
        "kid": "rs1",
        "use": "sig",
        "alg": "RS256",
        "n": _b64(numbers.n),
        "e": _b64(numbers.e),
    }
    return private, jwk


class _FakeUpstream:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._responses: list[dict[str, Any]] = []
        self.server: Any = None

    def enqueue_usage(self, prompt_tokens: int, completion_tokens: int = 1) -> None:
        self._responses.append(
            {
                "id": f"resp-{len(self._responses) + 1}",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
        )

    async def handle(self, request: web.Request) -> web.Response:
        raw = await request.read()
        self.requests.append(
            {
                "path": request.path,
                "headers": dict(request.headers),
                "body": json.loads(raw) if raw else None,
            }
        )
        if not self._responses:
            return web.Response(status=500, text="no queued response")
        return web.json_response(self._responses.pop(0))


class ProxyMultiuserTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_a = self.base / "acme"
        self.root_b = self.base / "globex"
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
        self.ctx_a = TenantContext("acme", "alice", str(self.root_a))
        self.ctx_b = TenantContext("globex", "carol", str(self.root_b))
        self.ctx_local = TenantContext("local", "local-user", str(self.root_local))
        self._env = mock.patch.dict(
            os.environ,
            {
                "GATEWAY_TENANTS": json.dumps(
                    [
                        {
                            "tenant_id": "acme",
                            "user_id": "alice",
                            "root": str(self.root_a),
                        },
                        {
                            "tenant_id": "globex",
                            "user_id": "carol",
                            "root": str(self.root_b),
                        },
                    ]
                )
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(config_loader.reset_cache)
        self.addCleanup(auth.clear_jwks_caches)
        self.addCleanup(self._tmp.cleanup)

        self.upstream_a = _FakeUpstream()
        self.upstream_b = _FakeUpstream()
        self.upstream_local = _FakeUpstream()
        for upstream in (self.upstream_a, self.upstream_b, self.upstream_local):
            await self._start_upstream(upstream)
        for ctx in (self.ctx_a, self.ctx_b, self.ctx_local):
            usage_db.init_db(ctx)
            usage_db.init_tool_output_db(ctx)

        def config_for(*args: Any, **kwargs: Any) -> ProxyConfig:
            bound = current_tenant_context() or self.ctx_a
            if bound.tenant_id == "globex":
                port = self._port(self.upstream_b)
            elif bound.tenant_id == "local":
                port = self._port(self.upstream_local)
            else:
                port = self._port(self.upstream_a)
            providers = [
                {
                    "name": f"{bound.tenant_id}-provider",
                    "url": f"http://127.0.0.1:{port}",
                    "apiFormat": "openai",
                    "apiKey": "",
                    "models": ["test-model"],
                }
            ]
            return replace(
                ProxyConfig.from_config(bound),
                upstream_url="",
                providers_json=json.dumps(providers),
                providers=tuple(providers),
                tool_output_dedup_enabled=False,
                response_note_enabled=False,
            )

        self._patches = []
        for module in (proxy_config, proxy_state, proxy_models, token_proxy):
            patcher = mock.patch.object(
                module, "get_proxy_config", side_effect=config_for
            )
            patcher.start()
            self._patches.append(patcher)
        setattr(proxy_state, "_logged_first_body", True)
        self.proxy = TestClient(TestServer(token_proxy.create_app(self.ctx_a)))
        await self.proxy.start_server()

    async def asyncTearDown(self) -> None:
        await self.proxy.close()
        for upstream in (self.upstream_a, self.upstream_b, self.upstream_local):
            handle = getattr(upstream, "server", None)
            if handle is not None:
                await handle.close()
        for patcher in reversed(self._patches):
            patcher.stop()

    async def _start_upstream(self, upstream: _FakeUpstream) -> None:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", upstream.handle)
        server = TestServer(app)
        await server.start_server()
        upstream.server = server

    @staticmethod
    def _port(upstream: _FakeUpstream) -> int:
        return int(upstream.server.port)

    def _token(self, tenant: str, user: str, scopes: list[str], agent: str) -> str:
        now = int(time.time())
        payload = {
            "iss": "https://issuer.test",
            "aud": "gateway",
            "sub": user,
            "tenant_id": tenant,
            "scope_ids": scopes,
            "agent_id": agent,
            "exp": now + 300,
            "iat": now,
        }
        return jwt.encode(
            payload, self.private, algorithm="RS256", headers={"kid": "rs1"}
        )

    @staticmethod
    def _rows(ctx: TenantContext) -> list[tuple[Any, ...]]:
        with sqlite3.connect(usage_constants.db_path(ctx)) as conn:
            return conn.execute(
                "SELECT tenant_id, user_id, scope_id, agent_id, input_tokens "
                "FROM api_usage ORDER BY user_id"
            ).fetchall()

    async def _wait_rows(self, ctx: TenantContext, expected: int) -> list[Any]:
        deadline = asyncio.get_running_loop().time() + 3.0
        rows: list[Any] = []
        while asyncio.get_running_loop().time() < deadline:
            rows = self._rows(ctx)
            if len(rows) >= expected:
                return rows
            await asyncio.sleep(0.05)
        return rows

    async def _post_chat(
        self, token: str | None, headers: dict[str, str] | None = None
    ) -> Any:
        merged = dict(headers or {})
        if token:
            merged["Authorization"] = f"Bearer {token}"
        return await self.proxy.post(
            "/v1/chat/completions",
            headers=merged,
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )

    async def test_users_and_tenants_are_isolated_end_to_end(self) -> None:
        alice = self._token(
            "acme", "alice", ["personal:acme:alice", "tenant_public:acme"], "agent-a"
        )
        bob = self._token(
            "acme", "bob", ["personal:acme:bob", "tenant_public:acme"], "agent-b"
        )
        carol = self._token("globex", "carol", ["personal:globex:carol"], "agent-c")
        self.upstream_a.enqueue_usage(3)
        self.upstream_b.enqueue_usage(5)
        self.upstream_a.enqueue_usage(7)
        resp_alice = await self._post_chat(alice)
        resp_bob = await self._post_chat(bob)
        resp_carol = await self._post_chat(carol)
        self.assertEqual(
            (resp_alice.status, resp_bob.status, resp_carol.status),
            (200, 200, 200),
        )
        self.assertEqual(len(self.upstream_a.requests), 2)
        self.assertEqual(len(self.upstream_b.requests), 1)
        self.assertEqual(len(self.upstream_local.requests), 0)
        acme_rows = await self._wait_rows(self.ctx_a, 2)
        globex_rows = await self._wait_rows(self.ctx_b, 1)
        self.assertEqual(
            acme_rows,
            [
                ("acme", "alice", "personal:acme:alice", "agent-a", 3),
                ("acme", "bob", "personal:acme:bob", "agent-b", 7),
            ],
        )
        self.assertEqual(
            globex_rows,
            [("globex", "carol", "personal:globex:carol", "agent-c", 5)],
        )

        summary_alice = await self.proxy.get(
            "/usage/summary", headers={"Authorization": f"Bearer {alice}"}
        )
        summary_bob = await self.proxy.get(
            "/usage/summary", headers={"Authorization": f"Bearer {bob}"}
        )
        summary_carol = await self.proxy.get(
            "/usage/summary", headers={"Authorization": f"Bearer {carol}"}
        )
        self.assertEqual((await summary_alice.json())["input_tokens"], 3)
        self.assertEqual((await summary_bob.json())["input_tokens"], 7)
        self.assertEqual((await summary_carol.json())["input_tokens"], 5)

        layers_alice = await self.proxy.get(
            "/usage/layers?level=all",
            headers={"Authorization": f"Bearer {alice}"},
        )
        layers_carol = await self.proxy.get(
            "/usage/layers?level=all",
            headers={"Authorization": f"Bearer {carol}"},
        )
        alice_rows = await layers_alice.json()
        carol_rows = await layers_carol.json()
        self.assertEqual([row["input_tokens"] for row in alice_rows], [3])
        self.assertEqual([row["input_tokens"] for row in carol_rows], [5])

    async def test_jwt_requires_token_and_rejects_cross_tenant(self) -> None:
        self.assertEqual((await self._post_chat(None)).status, 401)
        health = await self.proxy.get("/health")
        self.assertEqual(health.status, 200)
        self.assertEqual((await health.json())["status"], "ok")
        unauth_usage = await self.proxy.get("/usage/summary")
        self.assertEqual(unauth_usage.status, 401)
        acme_token = self._token("acme", "alice", ["personal:acme:alice"], "agent-a")
        crossed = await self._post_chat(
            acme_token, headers={"x-tenant-id": "globex", "x-user-id": "carol"}
        )
        self.assertEqual(crossed.status, 401)
        self.assertEqual((await self._post_chat("not.a.jwt")).status, 401)
        self.assertEqual(self._rows(self.ctx_a), [])
        self.assertEqual(self._rows(self.ctx_b), [])

    async def test_local_mode_proxy_regression(self) -> None:
        with mock.patch.dict(os.environ, {"GATEWAY_TENANTS": ""}, clear=False):
            client = TestClient(TestServer(token_proxy.create_app(self.ctx_local)))
            await client.start_server()
        try:
            self.upstream_local.enqueue_usage(2)
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "test-model",
                    "messages": [{"role": "user", "content": "local"}],
                },
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual(len(self.upstream_local.requests), 1)
            rows = await self._wait_rows(self.ctx_local, 1)
            self.assertEqual(rows[0][:4], ("local", "local-user", "", ""))
        finally:
            await client.close()

    def test_named_tenant_requires_user_in_env_builder(self) -> None:
        missing = TenantContext("acme", "", str(self.root_a))
        with self.assertRaises(TenantError):
            env_builder.proxy_environment(8613, missing)
        with self.assertRaises(TenantError):
            env_builder.mcp_environment(9001, missing)
        with self.assertRaises(TenantError):
            env_builder.worker_environment(missing)
        env = env_builder.proxy_environment(8613, self.ctx_a)
        self.assertEqual(env["GATEWAY_USER_ID"], "alice")
        self.assertEqual(env["GATEWAY_TENANT_ID"], "acme")
        with mock.patch.dict(
            os.environ,
            {
                "GATEWAY_TENANT_ID": "acme",
                "GATEWAY_TENANT_ROOT": str(self.root_a),
                "GATEWAY_USER_ID": "",
            },
            clear=False,
        ):
            with self.assertRaises(TenantError):
                tenant_from_env()


if __name__ == "__main__":
    unittest.main()
