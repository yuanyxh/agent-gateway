"""Multi-user tenant resolution, JWT principal claims and request context tests."""

from __future__ import annotations

import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from agent_gateway.core import auth
from agent_gateway.core.principal import Principal, ScopeRef
from agent_gateway.core.tenant import (
    MembershipResolver,
    RequestContext,
    TenantContext,
    TenantError,
)
from agent_gateway.services.edge.app import build_asgi


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rsa() -> tuple[Any, dict[str, Any]]:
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


class MembershipResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.beta_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.beta_tmp.cleanup)
        self.acme = TenantContext("acme", "alice", self.tmp.name)
        self.beta = TenantContext("beta", "bob", self.beta_tmp.name)
        self.resolver = MembershipResolver([self.acme, self.beta])

    def test_two_users_in_same_tenant_are_accepted(self) -> None:
        alice = self.resolver.resolve(
            RequestContext(tenant_id="acme", user_id="alice", root=self.acme.root)
        )
        bob = self.resolver.resolve(
            RequestContext(tenant_id="acme", user_id="bob", root=self.acme.root)
        )
        self.assertEqual(alice.user_id, "alice")
        self.assertEqual(bob.user_id, "bob")
        self.assertEqual(bob.tenant_id, "acme")

    def test_empty_user_cross_tenant_and_root_are_rejected(self) -> None:
        for request in (
            RequestContext(tenant_id="acme", user_id="", root=self.acme.root),
            RequestContext(tenant_id="acme", user_id=None, root=self.acme.root),
            RequestContext(tenant_id="acme", user_id="bob", root=self.beta.root),
            RequestContext(tenant_id="unknown", user_id="bob", root=self.acme.root),
        ):
            with self.assertRaises(TenantError):
                self.resolver.resolve(request)

    def test_principal_and_scope_must_match_tenant_and_user(self) -> None:
        principal = Principal.local("acme", "alice")
        scope = ScopeRef("acme", principal.active_scope_id, "alice")
        context = self.resolver.resolve(
            RequestContext(
                tenant_id="acme",
                user_id="alice",
                root=self.acme.root,
                principal=principal,
                scope=scope,
            )
        )
        self.assertEqual(context.user_id, "alice")
        with self.assertRaises(TenantError):
            self.resolver.resolve(
                RequestContext(
                    tenant_id="acme",
                    user_id="bob",
                    root=self.acme.root,
                    principal=principal,
                    scope=scope,
                )
            )


class RequestContextAndJwtTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        private, jwk = _rsa()
        self.private = private
        (self.root / "jwks.json").write_text(
            json.dumps({"keys": [jwk]}), encoding="utf-8"
        )
        (self.root / "agent-gateway.yaml").write_text(
            "server:\n"
            "  auth:\n"
            "    mode: jwt\n"
            '    members: ["*"]\n'
            "    jwt:\n"
            "      issuer: https://issuer.test\n"
            "      audience: gateway\n"
            "      jwksFile: jwks.json\n",
            encoding="utf-8",
        )
        from agent_gateway.core import config_loader

        cache = getattr(config_loader, "_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        auth.clear_jwks_caches()
        self.addCleanup(auth.clear_jwks_caches)
        self.context = TenantContext("acme", "alice", str(self.root))
        self.resolver = MembershipResolver([self.context])

    def _token(self, sub: str, agent_id: str, scopes: list[str]) -> str:
        now = int(time.time())
        payload = {
            "iss": "https://issuer.test",
            "aud": "gateway",
            "sub": sub,
            "tenant_id": "acme",
            "scope_ids": scopes,
            "agent_id": agent_id,
            "exp": now + 300,
            "iat": now,
        }
        return jwt.encode(
            payload, self.private, algorithm="RS256", headers={"kid": "rs1"}
        )

    def _scope(self, token: str, agent: str = "") -> dict[str, Any]:
        headers = [(b"authorization", f"Bearer {token}".encode())]
        if agent:
            headers.append((b"x-agent-id", agent.encode()))
        return {
            "type": "http",
            "headers": headers,
            "client": ("127.0.0.1", 5000),
            "path": "/health",
            "method": "GET",
        }

    def test_two_subjects_enter_their_own_contexts(self) -> None:
        app = build_asgi(memory_client=None, resolver=self.resolver)
        token_a = self._token(
            "alice", "agent-a", ["personal:acme:alice", "tenant_public:acme"]
        )
        token_b = self._token(
            "bob", "agent-b", ["personal:acme:bob", "tenant_public:acme"]
        )
        from starlette.testclient import TestClient

        with TestClient(app, base_url="http://127.0.0.1:9001") as http:
            for token in (token_a, token_b):
                response = http.get(
                    "/health", headers={"Authorization": f"Bearer {token}"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["status"], "degraded")
                self.assertFalse(body["ready"])
                self.assertEqual(body["status"], body["readiness"]["status"])
                self.assertEqual(body["ready"], body["readiness"]["ready"])

    def test_agent_id_comes_from_claims_not_argument(self) -> None:
        token = self._token(
            "alice", "agent-claim", ["personal:acme:alice", "tenant_public:acme"]
        )
        principal = auth.authenticate_request(
            self._scope(token, agent="agent-forged"),
            lambda hint: self.resolver.base_context(hint, None),
        )
        self.assertEqual(principal.user_id, "alice")
        self.assertEqual(principal.agent_id, "agent-claim")
        self.assertEqual(principal.mode, "jwt")

    def test_jwt_gateway_missing_token_without_tenant_header_is_unauthorized(
        self,
    ) -> None:
        from starlette.testclient import TestClient

        app = build_asgi(memory_client=None, resolver=self.resolver)
        with TestClient(app, base_url="http://127.0.0.1:9001") as http:
            response = http.get("/api/runtime/status")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error_code"], "unauthorized")

    def test_mesh_path_does_not_require_user_id(self) -> None:
        from starlette.testclient import TestClient

        app = build_asgi(memory_client=None, resolver=self.resolver)
        with TestClient(app, base_url="http://127.0.0.1:9001") as http:
            response = http.get("/mesh/services", headers={"X-Tenant-Id": "acme"})
        self.assertNotEqual(response.status_code, 400)
        self.assertNotEqual(response.json().get("error_code"), "tenant_invalid")

    def test_local_identity_keeps_label_but_marks_unverified(self) -> None:
        (self.root / "agent-gateway.yaml").write_text(
            "server:\n  auth:\n    mode: local\n", encoding="utf-8"
        )
        from agent_gateway.core import config_loader

        cache = getattr(config_loader, "_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        scope = self._scope("", agent="label-only")
        scope["headers"] = [(b"x-agent-id", b"label-only")]
        from agent_gateway.core.tenant import LocalTenantResolver

        local = TenantContext("local", "alice", str(self.root))
        with self.assertLogs("server", level="INFO") as logs:
            principal = auth.authenticate_request(
                scope,
                lambda hint: LocalTenantResolver(local).base_context(hint, None),
            )
        self.assertEqual(principal.agent_id, "label-only")
        self.assertEqual(principal.mode, "local")
        self.assertTrue(any("agent_id_unverified" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
