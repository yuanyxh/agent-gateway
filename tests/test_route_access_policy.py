"""Admin-only management endpoints and per-principal rate limits."""

from __future__ import annotations


import asyncio
import tempfile
import unittest
from collections.abc import Callable, Coroutine
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import prompt_loader, rate_limit
from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
from agent_gateway.core.scope import bind_identity, bind_principal
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import service as memory_service
from agent_gateway.services.rest import routes

SLASH_TMP = "/" + "tmp"


def _principal(
    tenant: str = "tenant-a", user: str = "user-a", *, admin: bool = False
) -> Principal:
    shared = f"tenant:{tenant}"
    personal = f"personal:{tenant}:{user}"
    return Principal(
        tenant_id=tenant,
        user_id=user,
        roles=("admin",) if admin else (),
        readable_scope_ids=(shared, personal),
        writable_scope_ids=(personal,),
        active_scope_id=personal,
        mode="jwt",
    )


class RouteAccessPolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ctx = TenantContext("tenant-a", "user-a", self._tmp.name)
        self._tenant = bind_tenant_context(self.ctx)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        rate_limit.reset()
        self.addCleanup(rate_limit.reset)

    def _service(
        self, principal: Principal
    ) -> tuple[
        memory_service.MemoryService,
        AbstractContextManager[
            tuple[Principal | None, ScopeRef | None, ScopeFilter | None]
        ],
    ]:
        filt = ScopeFilter(
            principal.tenant_id,
            principal.readable_scope_ids,
            principal.active_scope_id,
            mode="authorized",
            writable_scope_ids=principal.writable_scope_ids,
        )
        ref = ScopeRef(
            principal.tenant_id, principal.active_scope_id, principal.user_id
        )
        svc = memory_service.MemoryService(self.ctx, cast(Any, SimpleNamespace()))
        return svc, bind_identity(principal, ref, filt)

    def _calls(
        self,
    ) -> list[
        tuple[str, Callable[[memory_service.MemoryService], Coroutine[Any, Any, Any]]]
    ]:
        return [
            ("archive", lambda s: s.memories_archive("POST", {"action": "run"})),
            ("consolidation", lambda s: s.consolidation_run({})),
            ("rebuild", lambda s: s.retrieval_rebuild({})),
            ("calibrate", lambda s: s.retrieval_calibrate({})),
            (
                "restore",
                lambda s: s.memory_snapshot_restore({"source_dir": f"{SLASH_TMP}/x"}),
            ),
            (
                "export_full",
                lambda s: s.memory_snapshot_export(
                    {"target_dir": f"{SLASH_TMP}/x", "full_tenant": True}
                ),
            ),
            (
                "export_all",
                lambda s: s.memory_snapshot_export(
                    {"target_dir": f"{SLASH_TMP}/x", "scope_ids": "all"}
                ),
            ),
        ]

    def test_non_admin_denied_on_all_management_entries(self) -> None:
        for name, call in self._calls():
            svc, identity = self._service(_principal())
            with identity:
                result = asyncio.run(call(svc))
            self.assertEqual(result.status_code, 403, name)
            self.assertEqual(result.body["error_code"], "unauthorized", name)

    def test_admin_and_local_pass_management_gate(self) -> None:
        for principal in (
            _principal(admin=True),
            Principal.local("tenant-a", "user-a"),
        ):
            svc, identity = self._service(principal)
            with identity:
                archive = asyncio.run(svc.memories_archive("POST", {"action": "bad"}))
                restore = asyncio.run(svc.memory_snapshot_restore({}))
                export = asyncio.run(svc.memory_snapshot_export({}))
            self.assertEqual(archive.status_code, 400)
            self.assertEqual(restore.status_code, 400)
            self.assertEqual(export.status_code, 400)

    def test_prompts_reload_requires_admin(self) -> None:
        endpoint = next(
            route.endpoint
            for route in routes.REST_ROUTES
            if route.path == "/api/prompts/reload"
        )
        with bind_principal(_principal()):
            denied = asyncio.run(endpoint(None))
        self.assertEqual(denied.status_code, 403)
        with (
            bind_principal(_principal(admin=True)),
            mock.patch.object(prompt_loader, "clear_cache", return_value=1),
        ):
            ok = asyncio.run(endpoint(None))
        self.assertEqual(ok.status_code, 200)

    def test_token_bucket_per_user_and_tenant_and_metrics(self) -> None:
        now = [1000.0]
        rate_limit.configure(limit=2, window_seconds=60.0, clock=lambda: now[0])
        alice = _principal("tenant-a", "user-a")
        bob = _principal("tenant-a", "user-b")
        carol = _principal("tenant-b", "user-c")
        allowed = [rate_limit.allow("summarize", alice) for _ in range(3)]
        self.assertEqual([ok for ok, _ in allowed], [True, True, False])
        self.assertGreaterEqual(allowed[2][1], 1)
        self.assertTrue(rate_limit.allow("summarize", bob)[0])
        self.assertTrue(rate_limit.allow("summarize", carol)[0])
        self.assertEqual(rate_limit.rejected_total("tenant-a"), 1)
        self.assertEqual(rate_limit.rejected_total("tenant-b"), 0)

        # Endpoint returns 429 + Retry-After and metrics exposes the counter.
        rate_limit.reset()
        rate_limit.configure(limit=1, window_seconds=60.0, clock=lambda: now[0])
        with bind_principal(alice):
            first = routes._rate_limited("read")
            second = routes._rate_limited("read")
        self.assertIsNone(first)
        assert second is not None
        self.assertEqual(second.status_code, 429)
        self.assertIn("Retry-After", second.headers)

        class FakeMemoryClient:
            async def status(self, context: Any) -> dict[str, Any]:
                return {"queue": {"remaining": 0}}

        endpoint = routes.runtime_metrics_route(FakeMemoryClient()).endpoint
        with bind_tenant_context(self.ctx):
            response = asyncio.run(endpoint(SimpleNamespace()))
        text = response.body.decode()
        self.assertIn("agent_gateway_rate_limited_total 1", text)


if __name__ == "__main__":
    unittest.main()
