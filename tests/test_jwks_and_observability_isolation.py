"""JWKS config, non-blocking refresh, metrics and trace isolation tests."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import jwt
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from agent_gateway.core import auth, config_loader
from agent_gateway.core.auth import AuthConfigError, load_auth_config
from agent_gateway.core.tenant import (
    MembershipResolver,
    TenantContext,
    bind_tenant_context,
)
from agent_gateway.services.proxy import token_proxy
from agent_gateway.services.retrieval import trace


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _keypair() -> tuple[RSAPrivateKey, dict[str, str]]:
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


class _SlowResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.content = json.dumps(payload).encode()
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        payload: dict[str, Any] = json.loads(self.content.decode())
        return payload


def _config(
    root: Path, *, jwks_url: str = "", jwks_file: str = "jwks.json", extra: str = ""
) -> None:
    lines = [
        "server:",
        "  auth:",
        "    mode: jwt",
        '    members: ["*"]',
        "    jwt:",
        "      issuer: https://issuer.test",
        "      audience: gateway",
    ]
    if jwks_url:
        lines.append(f"      jwksUrl: {jwks_url}")
    if jwks_file:
        lines.append(f"      jwksFile: {jwks_file}")
    if extra:
        lines.append(extra)
    (root / "agent-gateway.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    config_loader.reset_cache()


def _token(private: RSAPrivateKey, *, tenant: str, sub: str, scope: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": "https://issuer.test",
            "aud": "gateway",
            "sub": sub,
            "tenant_id": tenant,
            "scope_ids": [scope],
            "exp": now + 600,
        },
        private,
        algorithm="RS256",
        headers={"kid": "rs1"},
    )


class JwksAndObservabilityIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root_a = self.base / "a"
        self.root_b = self.base / "b"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.ctx_a = TenantContext("tenant-a", "user-a", str(self.root_a))
        self.ctx_b = TenantContext("tenant-b", "user-b", str(self.root_b))
        config_loader.reset_cache()
        auth.clear_jwks_caches()
        auth.reset_denied_counts()
        self.addCleanup(config_loader.reset_cache)
        self.addCleanup(auth.clear_jwks_caches)
        self.addCleanup(auth.reset_denied_counts)
        self.private, self.jwk = _keypair()
        for root in (self.root_a, self.root_b):
            (root / "jwks.json").write_text(
                json.dumps({"keys": [self.jwk]}), encoding="utf-8"
            )

    def test_jwks_ttl_config_injected_into_cache(self) -> None:
        _config(
            self.root_a,
            jwks_file="jwks.json",
            extra="      jwksTtlSeconds: 5\n      jwksMaxStaleSeconds: 20\n"
            "      jwksMinRefreshSeconds: 2\n      jwksFetchTimeoutSeconds: 1.5",
        )
        cfg = load_auth_config(self.ctx_a)
        self.assertEqual(cfg.jwks_ttl_seconds, 5)
        self.assertEqual(cfg.jwks_max_stale_seconds, 20)
        self.assertEqual(cfg.jwks_min_refresh_seconds, 2)
        self.assertEqual(cfg.jwks_fetch_timeout_seconds, 1.5)
        cache = auth.jwks_cache_for(cfg, self.ctx_a)
        self.assertEqual(cache.ttl_seconds, 5)
        self.assertEqual(cache.max_stale_seconds, 20)
        self.assertEqual(cache.min_refresh_interval, 2)
        self.assertEqual(cache.fetch_timeout, 1.5)

    def test_non_loopback_http_jwks_url_rejected(self) -> None:
        _config(self.root_a, jwks_url="http://issuer.example/jwks", jwks_file="")
        with self.assertRaises(AuthConfigError):
            load_auth_config(self.ctx_a)
        _config(self.root_a, jwks_url="http://127.0.0.1:8080/jwks", jwks_file="")
        self.assertEqual(
            load_auth_config(self.ctx_a).jwks_url, "http://127.0.0.1:8080/jwks"
        )

    def test_metrics_and_jwks_age_isolated_per_tenant(self) -> None:
        _config(self.root_a, jwks_file="jwks.json")
        _config(self.root_b, jwks_file="jwks.json")
        cfg_a = load_auth_config(self.ctx_a)
        cfg_b = load_auth_config(self.ctx_b)
        cache_a = auth.jwks_cache_for(cfg_a, self.ctx_a)
        cache_b = auth.jwks_cache_for(cfg_b, self.ctx_b)
        self.assertIsNot(cache_a, cache_b)
        cache_a._loaded_at = time.monotonic()
        cache_b._loaded_at = time.monotonic()
        auth._denied("missing_token", "tenant-a")
        auth._denied("invalid_token", "tenant-a")
        auth._denied("missing_token", "tenant-b")
        self.assertEqual(
            auth.auth_denied_counts("tenant-a"),
            {"missing_token": 1, "invalid_token": 1},
        )
        self.assertEqual(auth.auth_denied_counts("tenant-b"), {"missing_token": 1})
        self.assertEqual(set(auth.jwks_age_seconds("tenant-a")), {"file"})
        self.assertEqual(set(auth.jwks_age_seconds("tenant-b")), {"file"})

    def test_trace_ring_sharded_with_independent_capacity(self) -> None:
        with bind_tenant_context(self.ctx_a):
            for index in range(505):
                trace.record(
                    {"tool": "a", "status": "ok", "latency_ms": {"total": index}}
                )
        with bind_tenant_context(self.ctx_b):
            trace.record({"tool": "b", "status": "ok", "latency_ms": {"total": 1}})
        with bind_tenant_context(self.ctx_a):
            rows_a = trace.recent(1000)
            stats_a = trace.stats()
        with bind_tenant_context(self.ctx_b):
            rows_b = trace.recent(1000)
            stats_b = trace.stats()
        self.assertEqual(len(rows_a), 500)
        self.assertTrue(all(row["tool"] == "a" for row in rows_a))
        self.assertEqual(len(rows_b), 1)
        self.assertEqual(rows_b[0]["tool"], "b")
        self.assertEqual(stats_a["samples"], 500)
        self.assertEqual(stats_b["samples"], 1)

    def test_edge_jwks_refresh_runs_off_event_loop(self) -> None:
        from types import SimpleNamespace

        from agent_gateway.services.edge.app import build_asgi

        _config(self.root_a, jwks_url="https://issuer.test/jwks", jwks_file="")
        token = _token(
            self.private,
            tenant="tenant-a",
            sub="user-a",
            scope="personal:tenant-a:user-a",
        )
        app = build_asgi(
            memory_client=SimpleNamespace(),
            resolver=MembershipResolver([self.ctx_a]),
            port=9001,
        )

        def slow_get(*args: Any, **kwargs: Any) -> _SlowResponse:
            time.sleep(0.25)
            return _SlowResponse({"keys": [self.jwk]})

        async def run() -> None:
            ticks = 0
            done = False

            async def ticker() -> None:
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.02)

            task = asyncio.create_task(ticker())
            try:
                with mock.patch.object(httpx, "get", side_effect=slow_get):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://127.0.0.1:9001"
                    ) as client:
                        response = await client.get(
                            "/no-such-route",
                            headers={
                                "x-tenant-id": "tenant-a",
                                "authorization": f"Bearer {token}",
                            },
                        )
            finally:
                done = True
                await task
            self.assertNotEqual(response.status_code, 401)
            self.assertGreaterEqual(ticks, 4)

        asyncio.run(run())

    def test_proxy_jwks_refresh_runs_off_event_loop(self) -> None:
        _config(
            self.root_a,
            jwks_url="https://issuer.test/jwks",
            jwks_file="",
        )
        _config(
            self.root_a,
            jwks_url="https://issuer.test/jwks",
            jwks_file="",
            extra="",  # keep jwksUrl config
        )
        token = _token(
            self.private,
            tenant="tenant-a",
            sub="user-a",
            scope="personal:tenant-a:user-a",
        )

        def slow_get(*args: Any, **kwargs: Any) -> _SlowResponse:
            time.sleep(0.25)
            return _SlowResponse({"keys": [self.jwk]})

        async def run() -> None:
            app = token_proxy.create_app(self.ctx_a)

            async def probe(_request: Any) -> Any:
                from aiohttp import web

                return web.json_response({"ok": True})

            app.router.add_get("/probe", probe)
            ticks = 0
            done = False

            async def ticker() -> None:
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.02)

            task = asyncio.create_task(ticker())
            try:
                with mock.patch.object(httpx, "get", side_effect=slow_get):
                    client = TestClient(TestServer(app))
                    await client.start_server()
                    try:
                        resp = await client.get(
                            "/probe",
                            headers={
                                "Authorization": f"Bearer {token}",
                                "X-Tenant-Id": "tenant-a",
                            },
                        )
                    finally:
                        await client.close()
            finally:
                done = True
                await task
            self.assertEqual(resp.status, 200)
            self.assertGreaterEqual(ticks, 4)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
