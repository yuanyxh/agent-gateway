"""Write/lifecycle operations reject read-only shared scopes without side effects."""

from __future__ import annotations

import asyncio
import tempfile
from contextlib import AbstractContextManager
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_scope_id,
)
from agent_gateway.core.scope import bind_identity, request_scope_id
from agent_gateway.core.settings import STATUS_DELETED
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import hot, service as memory_service
from agent_gateway.services.memory import store as memory_store_mod
from agent_gateway.services.memory import write_sync as write_sync_mod


class WriteScopeEnforcementTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ctx = TenantContext("tenant-a", "user-a", self._tmp.name)
        self.shared = tenant_scope_id("tenant-a")
        self.personal = "personal:tenant-a:user-a"
        self._tenant = bind_tenant_context(self.ctx)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)

    def _identity(
        self, writable: bool
    ) -> AbstractContextManager[
        tuple[Principal | None, ScopeRef | None, ScopeFilter | None]
    ]:
        principal = Principal(
            tenant_id="tenant-a",
            user_id="user-a",
            readable_scope_ids=(self.shared, self.personal),
            writable_scope_ids=(
                (self.shared, self.personal) if writable else (self.personal,)
            ),
            active_scope_id=self.shared,
            mode="jwt",
        )
        filt = ScopeFilter(
            "tenant-a",
            (self.shared, self.personal),
            self.shared,
            mode="authorized",
            writable_scope_ids=principal.writable_scope_ids,
        )
        ref = ScopeRef("tenant-a", self.shared, "user-a")
        return bind_identity(principal, ref, filt)

    def test_write_memory_rejects_unwritable_active_scope(self) -> None:
        with self._identity(False):
            result = hot._write_memory({"content": "x"}, "2026-01-01T00:00:00")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "scope_forbidden")

    def test_remember_batch_and_add_knowledge_reject_read_only_shared(self) -> None:
        svc = memory_service.MemoryService(self.ctx, cast(Any, SimpleNamespace()))
        with self._identity(False):
            single = asyncio.run(
                svc.tool_remember({"content": "x", "project_id": None})
            )
            batch = asyncio.run(
                svc.tool_remember_batch(
                    {"memories": [{"content": "a"}, {"content": "b"}]}
                )
            )
            cold = asyncio.run(svc.memory_add_knowledge({"content": "x"}))
        self.assertEqual(single["error_code"], "scope_forbidden")
        self.assertFalse(single["success"])
        self.assertEqual(batch["error_code"], "scope_forbidden")
        self.assertEqual(batch["failed"], 2)
        self.assertTrue(all(not row["success"] for row in batch["results"]))
        self.assertEqual(cold.status_code, 403)
        self.assertEqual(cold.body["error_code"], "scope_forbidden")

    def test_writable_shared_scope_allows_remember(self) -> None:
        svc = memory_service.MemoryService(self.ctx, cast(Any, SimpleNamespace()))
        seen: list[str] = []

        def fake_write(
            arguments: dict[str, Any], now_iso: str, context: Any = None
        ) -> dict[str, Any]:
            seen.append(request_scope_id(context))
            return {"success": True, "memory_id": "m1"}

        async def ready(*args: Any, **kwargs: Any) -> bool:
            return True

        with (
            self._identity(True),
            mock.patch.object(memory_service, "_write_memory", fake_write),
            mock.patch.object(memory_service, "ensure_hot_memory", ready),
            mock.patch.object(
                memory_service, "spawn_contradiction_check", lambda coro: coro.close()
            ),
        ):
            result = asyncio.run(svc.tool_remember({"content": "x"}))
        self.assertTrue(result["success"])
        self.assertEqual(seen, [self.shared])

    def test_cold_forget_read_only_returns_forbidden_without_delete(self) -> None:
        point = SimpleNamespace(
            payload={
                "owner_scope_id": self.shared,
                "visibility_scope_id": self.shared,
                "scope_id": self.shared,
                "fact": "shared",
            }
        )
        qdrant = mock.Mock()
        qdrant.retrieve.return_value = [point]
        runtime = mock.Mock()
        runtime.get_qdrant.return_value = qdrant
        svc = memory_service.MemoryService(self.ctx, cast(Any, runtime))
        svc.runtime = runtime
        with (
            self._identity(False),
            mock.patch.object(
                type(svc), "layout", new=SimpleNamespace(cold_collection="cold")
            ),
        ):
            result = asyncio.run(svc._forget_cold("p1"))
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "scope_forbidden")
        qdrant.retrieve.assert_called_once()
        qdrant.set_payload.assert_not_called()

    def test_cold_forget_empty_points_still_checks_node_owner(self) -> None:
        qdrant = mock.Mock()
        qdrant.retrieve.return_value = []
        runtime = mock.Mock()
        runtime.get_qdrant.return_value = qdrant
        svc = memory_service.MemoryService(self.ctx, cast(Any, runtime))
        node = {
            "node_id": "n1",
            "owner_scope_id": self.shared,
            "visibility_scope_id": self.shared,
            "metadata": "{}",
        }
        with (
            self._identity(False),
            mock.patch.object(
                type(svc), "layout", new=SimpleNamespace(cold_collection="cold")
            ),
            mock.patch.object(
                memory_store_mod,
                "find_node_by_point_id",
                return_value=node,
            ),
            mock.patch.object(write_sync_mod, "begin") as begin,
            mock.patch.object(memory_store_mod, "set_status") as set_status,
        ):
            result = asyncio.run(svc._forget_cold("p-missing"))
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "scope_forbidden")
        qdrant.set_payload.assert_not_called()
        begin.assert_not_called()
        set_status.assert_not_called()

    def test_cold_forget_missing_point_and_node_returns_not_found(self) -> None:
        qdrant = mock.Mock()
        qdrant.retrieve.return_value = []
        runtime = mock.Mock()
        runtime.get_qdrant.return_value = qdrant
        svc = memory_service.MemoryService(self.ctx, cast(Any, runtime))
        with (
            self._identity(False),
            mock.patch.object(
                type(svc), "layout", new=SimpleNamespace(cold_collection="cold")
            ),
            mock.patch.object(
                memory_store_mod,
                "find_node_by_point_id",
                return_value=None,
            ),
            mock.patch.object(write_sync_mod, "begin") as begin,
            mock.patch.object(memory_store_mod, "set_status") as set_status,
        ):
            result = asyncio.run(svc._forget_cold("ghost"))
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "not_found")
        qdrant.set_payload.assert_not_called()
        begin.assert_not_called()
        set_status.assert_not_called()

    def test_lifecycle_and_processed_skip_unwritable_rows(self) -> None:
        hot_mock = mock.Mock()
        hot_mock.get.return_value = {
            "metadata": {
                "owner_scope_id": self.shared,
                "visibility_scope_id": self.shared,
                "scope_id": self.shared,
                "processed": 0,
            }
        }
        hot_mock.vector_store.client.set_payload = mock.Mock()
        with (
            self._identity(False),
            mock.patch.object(hot, "get_hot_memory", return_value=hot_mock),
            mock.patch.object(hot, "_update_metadata") as update,
        ):
            status = hot.set_memory_status(
                ["m1"], STATUS_DELETED, scope_filter=bind_identity_filter()
            )
            bit = hot.set_processed_bit("m1", 0, 1, scope_filter=bind_identity_filter())
        self.assertEqual(status.get("updated"), 0)
        self.assertEqual(status.get("updated"), 0)
        self.assertEqual(status.get("failed_ids"), ["m1"])
        self.assertFalse(bit)
        update.assert_not_called()
        hot_mock.vector_store.client.set_payload.assert_not_called()


def bind_identity_filter() -> ScopeFilter:
    return ScopeFilter(
        "tenant-a",
        ("tenant:tenant-a", "personal:tenant-a:user-a"),
        "tenant:tenant-a",
        mode="authorized",
        writable_scope_ids=("personal:tenant-a:user-a",),
    )


if __name__ == "__main__":
    unittest.main()
