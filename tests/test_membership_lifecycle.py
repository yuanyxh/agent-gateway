"""Tenant membership fail-closed checks and member CLI lifecycle."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, cast
from unittest import mock

from agent_gateway.cli import minod
from agent_gateway.core import config_loader
from agent_gateway.core.principal import Principal
from agent_gateway.core.tenant import (
    MembershipResolver,
    TenantContext,
    TenantError,
)


def _auth_config(path: Path) -> dict[str, Any]:
    document = config_loader.load_document(path)
    assert isinstance(document, dict)
    server = document["server"]
    assert isinstance(server, dict)
    auth = server["auth"]
    assert isinstance(auth, dict)
    return cast(dict[str, Any], auth)


def _principal(user: str) -> Principal:
    scope = f"personal:tenant-a:{user}"
    return Principal(
        tenant_id="tenant-a",
        user_id=user,
        readable_scope_ids=(scope,),
        writable_scope_ids=(scope,),
        active_scope_id=scope,
        mode="jwt",
    )


class MembershipLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root_a = Path(self._tmp.name) / "tenant-a"
        self.root_a.mkdir()
        self.ctx = TenantContext("tenant-a", "user-a", str(self.root_a))
        self.config = self.root_a / "agent-gateway.yaml"
        self.env = {
            "GATEWAY_TENANTS": json.dumps(
                [
                    {
                        "tenant_id": "tenant-a",
                        "user_id": "user-a",
                        "root": str(self.root_a),
                    }
                ]
            ),
            "GATEWAY_TENANT_ID": "",
        }
        config_loader.reset_cache()
        self._patch = mock.patch.dict(os.environ, self.env, clear=False)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(config_loader.reset_cache)

    def _write(self, text: str) -> None:
        self.config.write_text(text, encoding="utf-8")
        config_loader.reset_cache()

    def test_jwt_requires_members_and_honors_updates(self) -> None:
        resolver = MembershipResolver([self.ctx])
        self._write("server:\n  auth:\n    mode: jwt\n")
        with self.assertRaises(TenantError):
            resolver.validate_principal(self.ctx, _principal("user-a"))
        self._write("server:\n  auth:\n    mode: jwt\n    members: [user-a]\n")
        resolver.validate_principal(self.ctx, _principal("user-a"))
        self._write("server:\n  auth:\n    mode: jwt\n    members: [user-b]\n")
        with self.assertRaises(TenantError):
            resolver.validate_principal(self.ctx, _principal("user-a"))
        self._write('server:\n  auth:\n    mode: jwt\n    members: ["*"]\n')
        resolver.validate_principal(self.ctx, _principal("any-user"))

    def test_malformed_members_rejected(self) -> None:
        self._write("server:\n  auth:\n    mode: jwt\n    members: 42\n")
        resolver = MembershipResolver([self.ctx])
        with self.assertRaises(TenantError):
            resolver.validate_principal(self.ctx, _principal("user-a"))

    def test_cli_add_list_remove_with_backup_and_audit(self) -> None:
        self._write("server:\n  auth:\n    mode: jwt\n    jwt:\n      issuer: x\n")
        out = io.StringIO()
        with redirect_stdout(out):
            code = minod.main(
                ["members", "add", "--tenant", "tenant-a", "--user", "user-a"]
            )
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["event"], "members_updated")
        self.assertEqual(payload["count"], 1)
        auth = _auth_config(self.config)
        self.assertEqual(auth["members"], ["user-a"])
        self.assertIn("issuer", auth["jwt"])
        self.assertTrue((self.root_a / "agent-gateway.yaml.bak").is_file())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                minod.main(
                    ["members", "add", "--tenant", "tenant-a", "--user", "user-b"]
                ),
                0,
            )
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(minod.main(["members", "list", "--tenant", "tenant-a"]), 0)
        listed = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(listed["members"], ["user-a", "user-b"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                minod.main(
                    ["members", "remove", "--tenant", "tenant-a", "--user", "user-a"]
                ),
                0,
            )
        members = _auth_config(self.config)["members"]
        self.assertEqual(members, ["user-b"])
        self.assertEqual(
            minod.main(["members", "add", "--tenant", "missing", "--user", "x"]), 2
        )

    def test_cli_failure_rolls_back_config(self) -> None:
        self._write("server:\n  auth:\n    mode: jwt\n    members: 42\n")
        original = self.config.read_text(encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                minod.main(["members", "add", "--tenant", "tenant-a", "--user", "u"]),
                2,
            )
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)

    def test_tenants_validate(self) -> None:
        self._write(
            "server:\n  auth:\n    mode: jwt\n    members: [user-a]\n"
            "    jwt:\n      issuer: https://issuer.test\n"
            "      audience: gateway\n      jwksFile: jwks.json\n"
        )
        (self.root_a / "jwks.json").write_text('{"keys": []}', encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(minod.main(["tenants", "validate"]), 0)
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["tenants"][0]["tenant_id"], "tenant-a")
        with mock.patch.dict(
            os.environ,
            {
                "GATEWAY_TENANTS": json.dumps(
                    [
                        {"tenant_id": "a", "root": str(self.root_a)},
                        {"tenant_id": "b", "root": str(self.root_a / "sub")},
                    ]
                )
            },
            clear=False,
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(minod.main(["tenants", "validate"]), 2)


if __name__ == "__main__":
    unittest.main()
