"""Strict tenant id validation, tenant table loading and role startup failures."""

from __future__ import annotations


import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeRef,
    validate_tenant_id,
)
from agent_gateway.core.tenant import (
    TenantContext,
    TenantError,
    load_tenant_contexts_strict,
)

SLASH_TMP = "/" + "tmp"


class TenantValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._log_role = os.environ.pop("GATEWAY_LOG_ROLE", None)
        self.addCleanup(self._restore_log_role)

    def _restore_log_role(self) -> None:
        if self._log_role is None:
            os.environ.pop("GATEWAY_LOG_ROLE", None)
        else:
            os.environ["GATEWAY_LOG_ROLE"] = self._log_role

    def test_invalid_tenant_ids_rejected_everywhere(self) -> None:
        bad = ["", "bad id", "bad:id", "-bad", "a" * 65, "../escape"]
        for value in bad:
            with self.assertRaises((ScopeError, TenantError)):
                validate_tenant_id(value)
            with self.assertRaises((ScopeError, TenantError)):
                TenantContext(value, "user-a", f"{SLASH_TMP}/root")
            with self.assertRaises((ScopeError, TenantError)):
                Principal(
                    tenant_id=value,
                    user_id="user-a",
                    readable_scope_ids=("personal:local:user-a",),
                    mode="jwt",
                )
        for scope in ("bad scope", "a" * 193, "bad:scope/escape"):
            with self.assertRaises(ScopeError):
                ScopeRef("tenant-a", scope)

    def test_strict_table_rejects_duplicates_nested_and_symlink_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_a = base / "a"
            root_b = base / "b"
            root_a.mkdir()
            root_b.mkdir()
            nested = root_a / "nested"
            nested.mkdir()
            symlink = base / "alias"
            symlink.symlink_to(root_a, target_is_directory=True)

            def load(entries: list[dict[str, Any]]) -> None:
                with mock.patch.dict(
                    os.environ,
                    {"GATEWAY_TENANTS": json.dumps(entries)},
                    clear=False,
                ):
                    load_tenant_contexts_strict()

            with self.assertRaises(TenantError):
                load(
                    [
                        {"tenant_id": "tenant-a", "root": str(root_a)},
                        {"tenant_id": "tenant-a", "root": str(root_b)},
                    ]
                )
            with self.assertRaises(TenantError):
                load(
                    [
                        {"tenant_id": "tenant-a", "root": str(root_a)},
                        {"tenant_id": "tenant-b", "root": str(root_b)},
                        {"tenant_id": "tenant-c", "root": str(nested)},
                    ]
                )
            with self.assertRaises(TenantError):
                load(
                    [
                        {"tenant_id": "tenant-a", "root": str(root_a)},
                        {"tenant_id": "tenant-b", "root": str(symlink)},
                    ]
                )
            load(
                [
                    {"tenant_id": "tenant-a", "root": str(root_a)},
                    {"tenant_id": "tenant-b", "root": str(root_b)},
                ]
            )
            with mock.patch.dict(
                os.environ,
                {"GATEWAY_TENANTS": json.dumps("not-a-list")},
                clear=False,
            ):
                with self.assertRaises((TenantError, ValueError)):
                    load_tenant_contexts_strict()

    def test_all_roles_reject_invalid_table_with_exit_code_2(self) -> None:
        from agent_gateway.services.edge import server as edge_server
        from agent_gateway.services.memory import worker as memory_worker
        from agent_gateway.services.proxy import token_proxy
        from agent_gateway.services.scheduler import worker as scheduler_worker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "GATEWAY_TENANTS": json.dumps(
                    [
                        {"tenant_id": "tenant-a", "root": str(root)},
                        {"tenant_id": "tenant-b", "root": str(root)},
                    ]
                )
            }
            with mock.patch.dict(os.environ, env, clear=False):
                for name, main, role in (
                    ("memory-worker", memory_worker.main, "memory-worker"),
                    ("scheduler-worker", scheduler_worker.main, "scheduler-worker"),
                    ("gateway-edge", edge_server.main, "gateway-edge"),
                ):
                    os.environ.pop("GATEWAY_LOG_ROLE", None)
                    self.assertEqual(main(), 2, name)
                    self.assertEqual(os.environ.get("GATEWAY_LOG_ROLE"), role, name)
                os.environ.pop("GATEWAY_LOG_ROLE", None)
                with self.assertRaises(SystemExit) as caught:
                    token_proxy.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(os.environ.get("GATEWAY_LOG_ROLE"), "token-proxy")


if __name__ == "__main__":
    unittest.main()
