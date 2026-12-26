"""Tests for JWT/JWKS authentication, local mode and default edge security."""

from __future__ import annotations

import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from starlette.testclient import TestClient

from agent_gateway.core import auth
from agent_gateway.core.auth import (
    AuthConfigError,
    AuthError,
    JwksCache,
    authenticate_request,
    load_auth_config,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.edge.app import build_asgi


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


def _ec_key() -> tuple[Any, dict[str, Any]]:
    private = ec.generate_private_key(ec.SECP256R1())
    numbers = private.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "kid": "ec1",
        "use": "sig",
        "alg": "ES256",
        "crv": "P-256",
        "x": _b64(numbers.x),
        "y": _b64(numbers.y),
    }
    return private, jwk


class AuthFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.rsa_private, self.rsa_jwk = _rsa_key()
        self.ec_private, self.ec_jwk = _ec_key()
        (self.root / "jwks.json").write_text(
            json.dumps({"keys": [self.rsa_jwk, self.ec_jwk]}), encoding="utf-8"
        )
        self.context = TenantContext("acme", "alice", str(self.root))
        self._write_config(
            """
server:
  auth:
    mode: jwt
    jwt:
      issuer: https://issuer.test
      audience: gateway
      jwksFile: jwks.json
      clockSkewSeconds: 30
"""
        )
        auth.clear_jwks_caches()
        auth.reset_denied_counts()
        self.addCleanup(auth.clear_jwks_caches)
        self.addCleanup(auth.reset_denied_counts)
        self.addCleanup(self.tmp.cleanup)

    def _write_config(self, text: str) -> None:
        (self.root / "agent-gateway.yaml").write_text(text, encoding="utf-8")
        from agent_gateway.core import config_loader

        cache = getattr(config_loader, "_cache", None)
        if isinstance(cache, dict):
            cache.clear()

    def _scope(
        self,
        *,
        token: str = "",
        client: tuple[str, int] = ("127.0.0.1", 5000),
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        raw: list[tuple[bytes, bytes]] = []
        if token:
            raw.append((b"authorization", f"Bearer {token}".encode()))
        for key, value in (headers or {}).items():
            raw.append((key.lower().encode(), value.encode()))
        return {
            "type": "http",
            "headers": raw,
            "client": client,
            "path": "/health",
            "method": "GET",
        }

    def _token(
        self,
        *,
        private: Any | None = None,
        algorithm: str = "RS256",
        kid: str = "rs1",
        claims: dict[str, Any] | None = None,
        exp_delta: int = 300,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": "https://issuer.test",
            "aud": "gateway",
            "sub": "alice",
            "tenant_id": "acme",
            "scope_ids": ["personal:acme:alice", "tenant_public:acme"],
            "agent_id": "agent-1",
            "exp": now + exp_delta,
            "iat": now,
        }
        payload.update(claims or {})
        for key in [key for key, value in payload.items() if value is None]:
            payload.pop(key)
        return jwt.encode(
            payload,
            private or self.rsa_private,
            algorithm=algorithm,
            headers={"kid": kid},
        )

    def _authenticate(self, scope: dict[str, Any]) -> Any:
        return authenticate_request(scope, lambda hint: self.context)


class JwtAuthenticationTests(AuthFixture):
    def test_valid_rs256_and_es256(self) -> None:
        principal = self._authenticate(self._scope(token=self._token()))
        self.assertEqual(principal.tenant_id, "acme")
        self.assertEqual(principal.user_id, "alice")
        self.assertEqual(principal.agent_id, "agent-1")
        self.assertEqual(principal.mode, "jwt")
        self.assertEqual(
            principal.readable_scope_ids,
            ("personal:acme:alice", "tenant_public:acme"),
        )
        es_token = self._token(private=self.ec_private, algorithm="ES256", kid="ec1")
        es_principal = self._authenticate(self._scope(token=es_token))
        self.assertEqual(es_principal.user_id, "alice")

    def test_forged_identity_headers_do_not_change_principal(self) -> None:
        scope = self._scope(
            token=self._token(),
            headers={
                "x-user-id": "mallory",
                "x-agent-id": "evil",
                "x-tenant-id": "acme",
            },
        )
        principal = self._authenticate(scope)
        self.assertEqual(principal.user_id, "alice")
        self.assertEqual(principal.agent_id, "agent-1")

    def test_invalid_tokens_raise_invalid_token(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = [
            ("expired", {"token": self._token(exp_delta=-60)}),
            (
                "not_before",
                {"token": self._token(claims={"nbf": int(time.time()) + 600})},
            ),
            ("wrong_issuer", {"token": self._token(claims={"iss": "https://evil"})}),
            ("wrong_audience", {"token": self._token(claims={"aud": "other"})}),
            (
                "wrong_key",
                {"token": self._token(private=self.ec_private, algorithm="ES256")},
            ),
            ("bad_signature", {"token": self._token()[:-4] + "AAAA"}),
            ("unknown_kid", {"token": self._token(kid="missing")}),
            ("missing_user", {"token": self._token(claims={"sub": None})}),
            ("missing_tenant", {"token": self._token(claims={"tenant_id": None})}),
            ("missing_scope", {"token": self._token(claims={"scope_ids": None})}),
            ("bad_scope", {"token": self._token(claims={"scope_ids": ["../escape"]})}),
            ("tenant_mismatch", {"token": self._token(claims={"tenant_id": "other"})}),
            ("hs256", {"token": self._token(claims={})}),
            ("malformed", {"token": "not.a.jwt"}),
        ]
        for name, kwargs in cases:
            with self.subTest(name=name):
                token = kwargs["token"]
                if name == "hs256":
                    token = jwt.encode(
                        {
                            "iss": "https://issuer.test",
                            "aud": "gateway",
                            "sub": "alice",
                            "tenant_id": "acme",
                            "scope_ids": ["personal:alice"],
                            "exp": int(time.time()) + 60,
                        },
                        "secret",
                        algorithm="HS256",
                        headers={"kid": "rs1"},
                    )
                with self.assertRaises(AuthError) as caught:
                    self._authenticate(self._scope(token=token))
                self.assertEqual(caught.exception.code, "invalid_token", name)
                self.assertNotIn(token, str(caught.exception))

    def test_missing_token_is_unauthorized(self) -> None:
        with self.assertRaises(AuthError) as caught:
            self._authenticate(self._scope())
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_jwt_config_requires_core_fields(self) -> None:
        self._write_config(
            """
server:
  auth:
    mode: jwt
    jwt:
      issuer: https://issuer.test
"""
        )
        with self.assertRaises(AuthError) as caught:
            load_auth_config(self.context)
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_named_tenant_missing_auth_mode_fails_closed(self) -> None:
        self._write_config("server:\n  mcp:\n    port: 9001\n")
        with self.assertRaises(AuthError) as caught:
            load_auth_config(self.context)
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_custom_tenant_claim_is_used_for_resolution(self) -> None:
        self._write_config(
            """
server:
  auth:
    mode: jwt
    jwt:
      issuer: https://issuer.test
      audience: gateway
      jwksFile: jwks.json
      tenantClaim: org
"""
        )
        token = self._token(claims={"org": "acme", "tenant_id": None})
        principal = self._authenticate(self._scope(token=token))
        self.assertEqual(principal.tenant_id, "acme")

    def test_custom_tenant_claim_name_resolves_without_fixed_keys(self) -> None:
        self._write_config(
            """
server:
  auth:
    mode: jwt
    jwt:
      issuer: https://issuer.test
      audience: gateway
      jwksFile: jwks.json
      tenantClaim: workspace
"""
        )
        token = self._token(claims={"workspace": "acme"})
        principal = self._authenticate(self._scope(token=token))
        self.assertEqual(principal.tenant_id, "acme")


class LocalAuthenticationTests(AuthFixture):
    def test_local_loopback_and_non_loopback(self) -> None:
        self._write_config("server:\n  auth:\n    mode: local\n")
        self.context = TenantContext("local", "alice", str(self.root))
        scope = self._scope(client=("127.0.0.1", 5000), headers={"x-agent-id": "cli"})
        principal = self._authenticate(scope)
        self.assertEqual(principal.mode, "local")
        self.assertEqual(principal.agent_id, "cli")
        self.assertEqual(principal.user_id, "alice")
        forged = self._scope(
            client=("127.0.0.1", 5000), headers={"x-user-id": "mallory"}
        )
        self.assertEqual(self._authenticate(forged).user_id, "alice")
        remote = self._scope(client=("10.0.0.8", 5000))
        with self.assertRaises(AuthError) as caught:
            self._authenticate(remote)
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_named_tenant_local_mode_rejected(self) -> None:
        self._write_config("server:\n  auth:\n    mode: local\n")
        with self.assertRaises(AuthConfigError):
            self._authenticate(self._scope())


class JwksCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.private, self.jwk = _rsa_key()
        self.now = 1000.0
        self.calls = 0

    def _fetcher(self, url: str) -> dict[str, Any]:
        self.calls += 1
        return {"keys": [self.jwk]}

    def _cache(self, **kwargs: Any) -> JwksCache:
        return JwksCache(
            jwks_url="https://issuer.test/jwks",
            fetcher=kwargs.pop("fetcher", self._fetcher),
            clock=lambda: self.now,
            **kwargs,
        )

    def test_ttl_and_rate_limited_unknown_kid(self) -> None:
        cache = self._cache(ttl_seconds=300, min_refresh_interval=60)
        self.assertEqual(cache.get_key("rs1").key_id, "rs1")
        self.assertEqual(self.calls, 1)
        with self.assertRaises(AuthError):
            cache.get_key("missing")
        self.assertEqual(self.calls, 1)
        self.now += 61
        with self.assertRaises(AuthError):
            cache.get_key("missing")
        self.assertEqual(self.calls, 2)

    def test_stale_fallback_and_expired_failure(self) -> None:
        def failing(_url: str) -> dict[str, Any]:
            raise RuntimeError("down")

        cache = self._cache(ttl_seconds=10, max_stale_seconds=30, fetcher=failing)
        cache._keys = cache._parse({"keys": [self.jwk]})
        cache._loaded_at = self.now
        cache._last_attempt = self.now - 100
        self.now += 20
        self.assertIsNotNone(cache.get_key("rs1"))
        self.now += 100
        with self.assertRaises(AuthError):
            cache.get_key("rs1")

    def test_fetch_failure_without_cache_raises(self) -> None:
        def failing(_url: str) -> dict[str, Any]:
            raise RuntimeError("down")

        cache = self._cache(fetcher=failing)
        with self.assertRaises(AuthError):
            cache.get_key("rs1")


class _FakeMemoryClient:
    async def call(
        self,
        method: str,
        params: dict[str, Any],
        context: TenantContext,
        timeout_s: float = 2.0,
    ) -> dict[str, Any]:
        return {"status": "ok"}

    async def status(self, context: TenantContext) -> dict[str, Any]:
        return {"status": "ok", "queue": {}, "components": {}}

    async def close(self) -> None:
        return None


class EdgeAuthIntegrationTests(AuthFixture):
    def _client(self, app: Any, host: str = "127.0.0.1") -> TestClient:
        return TestClient(
            app,
            base_url="http://127.0.0.1:9001",
            client=(host, 50000),
        )

    def test_edge_requires_jwt_and_accepts_valid_token(self) -> None:
        from agent_gateway.core.tenant import StaticTenantResolver

        app = build_asgi(
            memory_client=_FakeMemoryClient(),
            resolver=StaticTenantResolver([self.context]),
            port=9001,
        )
        self.assertTrue(app.enforce_security)
        with self._client(app) as client:
            missing = client.get("/api/runtime/status", headers={"x-tenant-id": "acme"})
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(missing.json()["error_code"], "unauthorized")
            forged = client.get(
                "/api/runtime/status",
                headers={
                    "x-tenant-id": "acme",
                    "x-user-id": "alice",
                    "authorization": "Bearer forged",
                },
            )
            self.assertEqual(forged.status_code, 401)
            self.assertEqual(forged.json()["error_code"], "invalid_token")
            ok = client.get(
                "/api/runtime/status",
                headers={
                    "x-tenant-id": "acme",
                    "authorization": f"Bearer {self._token()}",
                },
            )
            self.assertEqual(ok.status_code, 200)

    def test_jwt_edge_health_is_public_without_tenant_context(self) -> None:
        from agent_gateway.core.tenant import StaticTenantResolver

        app = build_asgi(
            memory_client=_FakeMemoryClient(),
            resolver=StaticTenantResolver([self.context]),
            port=9001,
        )
        with self._client(app) as client:
            health = client.get("/health")
            self.assertEqual(health.status_code, 200)
            payload = health.json()
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["components"]["gateway_edge"]["status"], "ok")
            self.assertNotIn("tenant_id", payload)
            self.assertNotIn("memory_network", payload)
            bad = client.get(
                "/health",
                headers={
                    "x-tenant-id": "acme",
                    "authorization": "Bearer forged",
                },
            )
            self.assertEqual(bad.status_code, 401)

    def test_local_edge_rejects_non_loopback_client(self) -> None:
        self._write_config("server:\n  auth:\n    mode: local\n")
        self.context = TenantContext("local", "alice", str(self.root))
        from agent_gateway.core.tenant import StaticTenantResolver

        def make_app() -> Any:
            return build_asgi(
                memory_client=_FakeMemoryClient(),
                resolver=StaticTenantResolver([self.context]),
                port=9001,
            )

        with self._client(make_app(), host="10.0.0.8") as client:
            response = client.get(
                "/api/runtime/status", headers={"x-tenant-id": "local"}
            )
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error_code"], "unauthorized")
        with self._client(make_app()) as client:
            response = client.get(
                "/api/runtime/status", headers={"x-tenant-id": "local"}
            )
            self.assertEqual(response.status_code, 200)

    def test_bad_tenant_fails_closed_other_tenant_still_works(self) -> None:
        from agent_gateway.core.tenant import StaticTenantResolver

        bad_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(bad_tmp.cleanup)
        bad_root = Path(bad_tmp.name)
        (bad_root / "agent-gateway.yaml").write_text(
            "server:\n  auth:\n    mode: local\n", encoding="utf-8"
        )
        bad = TenantContext("bad", "user-bad", str(bad_root))
        app = build_asgi(
            memory_client=_FakeMemoryClient(),
            resolver=StaticTenantResolver([bad, self.context]),
            port=9001,
        )
        with self._client(app) as client:
            denied = client.get("/api/runtime/status", headers={"x-tenant-id": "bad"})
            self.assertEqual(denied.status_code, 401)
            allowed = client.get(
                "/api/runtime/status",
                headers={
                    "x-tenant-id": "acme",
                    "authorization": f"Bearer {self._token()}",
                },
            )
            self.assertEqual(allowed.status_code, 200)

    def test_local_edge_default_app_allows_loopback(self) -> None:
        app = build_asgi(memory_client=_FakeMemoryClient())
        with self._client(app) as client:
            response = client.get("/api/runtime/status")
            self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
