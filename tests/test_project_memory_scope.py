"""Project memory.scope resolution and recall/remember wiring tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import config as gateway_config, project_config
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    tenant_scope_id,
)
from agent_gateway.core.project_registry import register_project
from agent_gateway.core.scope import (
    bind_identity,
    current_scope_filter,
    request_scope_id,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import service as memory_service


def _config_text(tenant: str, scope: str, mode: str = "authorized") -> str:
    return json.dumps(
        {
            "version": 2,
            "ownership": {"tenant": tenant},
            "memory": {"scope": scope, "retrievalMode": mode},
        }
    )


class ProjectMemoryScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "tenant-root"
        self.root.mkdir()
        self.project = self.base / "project"
        (self.project / "src").mkdir(parents=True)
        self.ctx = TenantContext("tenant-a", "user-a", str(self.root))
        self.shared = tenant_scope_id("tenant-a")
        self.entry = register_project(self.ctx, "proj-1", str(self.project))
        self._bind = bind_tenant_context(self.ctx)
        self._bind.__enter__()
        self.addCleanup(self._bind.__exit__, None, None, None)

    def _write_config(self, scope: str, mode: str = "authorized") -> None:
        path = Path(project_config.project_config_path(str(self.project)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_config_text("tenant-a", scope, mode), encoding="utf-8")

    def _principal(self, writable: bool) -> Principal:
        return Principal(
            tenant_id="tenant-a",
            user_id="user-a",
            readable_scope_ids=(self.shared, "personal:tenant-a:user-a"),
            writable_scope_ids=(
                (self.shared, "personal:tenant-a:user-a")
                if writable
                else ("personal:tenant-a:user-a",)
            ),
            active_scope_id="personal:tenant-a:user-a",
            mode="jwt",
        )

    def test_resolver_defaults_to_personal_and_validates_scope(self) -> None:
        default = project_config.ProjectConfig()
        self.assertEqual(
            project_config.resolve_project_memory_scope(
                self.ctx, self._principal(True), default, self.entry
            ),
            "personal:tenant-a:user-a",
        )
        cfg = project_config.ProjectConfig(memory_scope=self.shared)
        self.assertEqual(
            project_config.resolve_project_memory_scope(
                self.ctx, self._principal(False), cfg, self.entry
            ),
            self.shared,
        )
        with self.assertRaises(ScopeError) as denied:
            project_config.resolve_project_memory_scope(
                self.ctx,
                self._principal(False),
                cfg,
                self.entry,
                require_write=True,
            )
        self.assertEqual(denied.exception.code, "scope_forbidden")
        foreign = project_config.ProjectConfig(memory_scope=tenant_scope_id("tenant-b"))
        with self.assertRaises(ScopeError) as invalid:
            project_config.resolve_project_memory_scope(
                self.ctx, self._principal(True), foreign, self.entry
            )
        self.assertEqual(invalid.exception.code, "scope_invalid")

    def test_remember_uses_project_scope_and_denies_read_only(self) -> None:
        self._write_config(self.shared)
        svc = memory_service.MemoryService(self.ctx, cast(Any, SimpleNamespace()))
        seen: list[str] = []

        def fake_write(
            arguments: dict[str, Any], now_iso: str, context: Any = None
        ) -> dict[str, Any]:
            seen.append(request_scope_id(context))
            return {"success": True, "memory_id": "m1"}

        async def hot(*args: Any, **kwargs: Any) -> bool:
            return True

        for writable, expect_ok in ((False, False), (True, True)):
            principal = self._principal(writable)
            filt = ScopeFilter(
                "tenant-a",
                principal.readable_scope_ids,
                "personal:tenant-a:user-a",
                mode="authorized",
                writable_scope_ids=principal.writable_scope_ids,
            )
            ref = ScopeRef("tenant-a", "personal:tenant-a:user-a", "user-a")
            with (
                mock.patch.object(memory_service, "_write_memory", fake_write),
                mock.patch.object(memory_service, "ensure_hot_memory", hot),
                mock.patch.object(memory_service, "spawn_contradiction_check"),
                bind_identity(principal, ref, filt),
            ):
                result = asyncio.run(
                    svc.tool_remember({"content": "x", "project_id": "proj-1"})
                )
            if expect_ok:
                self.assertTrue(result["success"], result)
            else:
                self.assertFalse(result["success"])
                self.assertEqual(result["error_code"], "scope_forbidden")
        self.assertEqual(seen, [self.shared])

    def test_recall_applies_project_scope_as_active_scope(self) -> None:
        self._write_config(self.shared)
        svc = memory_service.MemoryService(self.ctx, cast(Any, SimpleNamespace()))
        captured: list[str] = []

        class FakePipeline:
            def run_query(
                self, request: Any, limit: int, meta: Any, kind: str
            ) -> dict[str, Any]:
                filt = current_scope_filter()
                captured.append(filt.active_scope_id if filt else "")
                return {"results": [], "related": [], "status": "ok"}

        async def hot(*args: Any, **kwargs: Any) -> bool:
            return True

        principal = self._principal(False)
        filt = ScopeFilter(
            "tenant-a",
            principal.readable_scope_ids,
            "personal:tenant-a:user-a",
            mode="authorized",
            writable_scope_ids=principal.writable_scope_ids,
        )
        ref = ScopeRef("tenant-a", "personal:tenant-a:user-a", "user-a")
        with (
            mock.patch.object(memory_service, "ensure_hot_memory", hot),
            mock.patch.object(
                gateway_config, "memory_anchors_enabled", return_value=False
            ),
            mock.patch.object(
                gateway_config, "memory_neuron_eval_freeze", return_value=True
            ),
            mock.patch.object(
                svc, "_build_recall_pipeline", return_value=FakePipeline()
            ),
            bind_identity(principal, ref, filt),
        ):
            result = asyncio.run(
                svc.tool_recall({"keywords": ["x"], "project_id": "proj-1"})
            )
        self.assertNotIn("error", result, result)
        self.assertEqual(captured, [self.shared])


if __name__ == "__main__":
    unittest.main()
