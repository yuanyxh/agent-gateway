"""IPC identity envelope and worker context binding tests."""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Mapping
from typing import Any

from agent_gateway.core.principal import Principal, ScopeRef
from agent_gateway.core.scope import (
    current_principal,
    current_scope_filter,
    current_scope_ref,
)
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.ipc.errors import IpcError
from agent_gateway.services.ipc.protocol import (
    RpcRequest,
    parse_request,
)
from agent_gateway.services.ipc.server import IpcDispatcher, IpcServer


class IpcScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = TenantContext("acme", "alice", self.tmp.name)
        self.principal = Principal(
            tenant_id="acme",
            user_id="alice",
            agent_id="agent-a",
            roles=("member",),
            readable_scope_ids=("personal:acme:alice", "tenant_public:acme"),
            active_scope_id="personal:acme:alice",
            mode="jwt",
        )
        self.scope = ScopeRef("acme", "personal:acme:alice", "alice")

    def _frame(self, **overrides: Any) -> dict[str, Any]:
        request = RpcRequest(
            request_id="r1",
            trace_id="rt",
            tenant=self.context,
            method="capture",
            params={},
            principal=self.principal,
            scope=self.scope,
        )
        frame = request.to_frame()
        frame.update(overrides)
        return frame

    async def test_dispatch_binds_request_identity(self) -> None:
        dispatcher = IpcDispatcher()
        seen: dict[str, Any] = {}

        async def capture(context: Any, params: Any, progress: Any) -> Any:
            principal = current_principal()
            scope = current_scope_ref()
            bound = current_tenant_context()
            filt = current_scope_filter()
            seen.update(
                {
                    "context": bound,
                    "principal": principal,
                    "scope": scope,
                    "filter": filt,
                }
            )
            return {"ok": True}

        dispatcher.register("capture", capture)
        server = IpcServer(
            dispatcher,
            socket_path=str(self.tmp.name) + "/ipc.sock",
            contexts=[self.context],
        )
        request = parse_request(self._frame())
        sent: list[dict[str, Any]] = []

        async def send(frame: Mapping[str, Any]) -> None:
            sent.append(dict(frame))

        await server.dispatch_http_request(request, send)
        self.assertEqual(seen["context"], self.context)
        self.assertEqual(seen["principal"], self.principal)
        self.assertEqual(seen["scope"], self.scope)
        self.assertEqual(seen["filter"].active_scope_id, "personal:acme:alice")
        self.assertEqual(sent[-1]["type"], "response")

    async def test_missing_or_invalid_identity_is_rejected(self) -> None:
        dispatcher = IpcDispatcher()
        server = IpcServer(
            dispatcher,
            socket_path=str(self.tmp.name) + "/ipc.sock",
            contexts=[self.context],
        )
        other_scope = ScopeRef("acme", "tenant_public:acme", "bob")
        cases = [
            (self.context, self.principal, None),
            (self.context, None, self.scope),
            (TenantContext("acme", "", self.tmp.name), self.principal, self.scope),
            (self.context, self.principal, other_scope),
            (
                self.context,
                Principal(
                    tenant_id="beta",
                    user_id="alice",
                    readable_scope_ids=("tenant:beta", "tenant_public:beta"),
                    writable_scope_ids=(),
                    mode="jwt",
                ),
                ScopeRef("beta", "tenant:beta", "alice"),
            ),
        ]
        for context, principal, scope in cases:
            with self.assertRaises(IpcError) as exc:
                server._validate_tenant(context, principal, scope)
            self.assertEqual(exc.exception.code, "tenant_invalid")

    def test_envelope_requires_principal_and_scope(self) -> None:
        frame = self._frame()
        tenant = dict(frame["tenant"])
        tenant.pop("principal")
        frame["tenant"] = tenant
        with self.assertRaises(IpcError) as exc:
            parse_request(frame)
        self.assertEqual(exc.exception.code, "tenant_invalid")
        frame = self._frame()
        tenant = dict(frame["tenant"])
        tenant["user_id"] = ""
        tenant["principal"] = {**tenant["principal"], "user_id": ""}
        frame["tenant"] = tenant
        with self.assertRaises(IpcError):
            parse_request(frame)

    def test_two_users_same_tenant_are_valid(self) -> None:
        bob = Principal(
            tenant_id="acme",
            user_id="bob",
            readable_scope_ids=("personal:acme:bob", "tenant_public:acme"),
            active_scope_id="personal:acme:bob",
            mode="jwt",
        )
        context = TenantContext("acme", "bob", self.tmp.name)
        scope = ScopeRef("acme", "personal:acme:bob", "bob")
        server = IpcServer(
            IpcDispatcher(),
            socket_path=str(self.tmp.name) + "/ipc.sock",
            contexts=[self.context],
        )
        server._validate_tenant(context, bob, scope)


if __name__ == "__main__":
    unittest.main()
