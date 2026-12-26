"""Cross-scope promotion authorization and REST/service entry tests."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import AbstractContextManager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    tenant_scope_id,
)
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import promotion, service as memory_service, store


def _principal(user: str, *, admin: bool = False, writable: bool = True) -> Principal:
    tenant = tenant_scope_id("tenant-a")
    shared = tenant
    personal = f"personal:tenant-a:{user}"
    return Principal(
        tenant_id="tenant-a",
        user_id=user,
        roles=("admin",) if admin else (),
        readable_scope_ids=(shared, personal),
        writable_scope_ids=(shared, personal) if writable else (personal,),
        active_scope_id=personal,
        mode="jwt",
    )


def _node(node_id: str, scope_id: str) -> None:
    store.upsert_node(
        node_id,
        layer="hot",
        status="active",
        content_hash_value=node_id,
        title=node_id,
        metadata={"data": f"content {node_id}"},
        owner_scope_id=scope_id,
        visibility_scope_id=scope_id,
    )


class PromotionApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("tenant-a", "user-a", str(self.root))
        self.shared = tenant_scope_id("tenant-a")
        self.personal = "personal:tenant-a:user-a"
        self._bind = bind_tenant_context(self.ctx)
        self._bind.__enter__()
        self.addCleanup(self._bind.__exit__, None, None, None)
        _node("m1", self.personal)

    def _service(
        self, principal: Principal
    ) -> tuple[
        memory_service.MemoryService,
        AbstractContextManager[
            tuple[Principal | None, ScopeRef | None, ScopeFilter | None]
        ],
    ]:
        filt = ScopeFilter(
            "tenant-a",
            principal.readable_scope_ids,
            self.personal,
            mode="global",
            writable_scope_ids=principal.writable_scope_ids,
        )
        ref = ScopeRef("tenant-a", principal.active_scope_id, principal.user_id)
        return memory_service.MemoryService(
            self.ctx, cast(Any, SimpleNamespace())
        ), bind_identity(principal, ref, filt)

    def test_local_admin_promotion_writes_audit_and_edge(self) -> None:
        local = Principal.local("tenant-a", "user-a")
        result = promotion.promote_memories(
            self.personal, self.shared, ["m1"], local, reason="share"
        )
        self.assertEqual(result.count, 1)
        self.assertEqual(result.source_scope_id, self.personal)
        self.assertEqual(result.target_scope_id, self.shared)
        with store.connect() as connection:
            audit = connection.execute(
                "SELECT source_scope_id, target_scope_id, source_node_id, "
                "actor_user_id, reason FROM promotion_audit"
            ).fetchall()
            edge = connection.execute(
                "SELECT from_id, to_id, type, predicate, cross_scope "
                "FROM memory_edges WHERE type='derived_from'"
            ).fetchone()
        self.assertEqual(
            audit,
            [(self.personal, self.shared, "m1", "user-a", "share")],
        )
        self.assertEqual(edge[2:], ("derived_from", "promotion", 1))

    def test_permission_matrix_denied_without_side_effects(self) -> None:
        reader = _principal("user-b", writable=False)
        cases = [
            (self.personal, self.shared, reader),  # shared target needs admin
            (
                self.personal,
                self.shared,
                _principal("user-b", admin=True, writable=False),
            ),
        ]
        for source, target, actor in cases:
            with self.assertRaises(ScopeError) as caught:
                promotion.promote_memories(source, target, ["m1"], actor)
            self.assertEqual(caught.exception.code, "promotion_denied")
        admin = _principal("user-a", admin=True)
        with self.assertRaises(ScopeError) as same:
            promotion.promote_memories(self.personal, self.personal, ["m1"], admin)
        self.assertEqual(same.exception.code, "scope_invalid")
        other_tenant = ScopeRef("tenant-b", tenant_scope_id("tenant-b"), "user-b")
        with self.assertRaises(ScopeError) as cross:
            promotion.promote_memories(self.personal, other_tenant, ["m1"], admin)
        self.assertEqual(cross.exception.code, "scope_invalid")
        with store.connect() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM promotion_audit").fetchone()[
                    0
                ],
                0,
            )

    def test_admin_non_owner_personal_target_denied(self) -> None:
        admin = _principal("user-b", admin=True)
        with self.assertRaises(ScopeError) as caught:
            promotion.promote_memories(
                self.shared, "personal:tenant-a:user-a", ["m1"], admin
            )
        self.assertEqual(caught.exception.code, "promotion_denied")

    def test_service_admin_gate_and_success(self) -> None:
        svc, identity = self._service(_principal("user-a", admin=False))
        with identity:
            denied = _run(
                svc.memories_promote(
                    {
                        "source_scope_id": self.personal,
                        "target_scope_id": self.shared,
                        "memory_ids": ["m1"],
                        "reason": "x",
                    }
                )
            )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.body["error_code"], "unauthorized")
        svc, identity = self._service(_principal("user-a", admin=True))
        with identity:
            ok = _run(
                svc.memories_promote(
                    {
                        "source_scope_id": self.personal,
                        "target_scope_id": self.shared,
                        "memory_ids": ["m1"],
                        "reason": "share",
                    }
                )
            )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.body["count"], 1)

    def test_cli_promote_matches_core(self) -> None:
        from agent_gateway.cli import minod

        env = {
            "GATEWAY_TENANTS": "",
            "GATEWAY_TENANT_ID": "tenant-a",
            "GATEWAY_TENANT_ROOT": str(self.root),
            "GATEWAY_USER_ID": "user-a",
        }
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(out):
                code = minod.main(
                    [
                        "memories",
                        "promote",
                        "--source-scope",
                        self.personal,
                        "--target-scope",
                        self.shared,
                        "--memory-id",
                        "m1",
                        "--reason",
                        "cli",
                    ]
                )
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["sources"], ["m1"])
        self.assertEqual(payload["source_scope_id"], self.personal)


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()
