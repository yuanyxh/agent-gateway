"""Members CLI preserves container mapping and tenants validate requires members."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

from agent_gateway.cli import minod
from agent_gateway.core import config_loader


class MembersCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root_a = base / "a"
        self.root_b = base / "b"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.table = [
            {"tenant_id": "tenant-a", "user_id": "user-a", "root": str(self.root_a)},
            {"tenant_id": "tenant-b", "user_id": "user-b", "root": str(self.root_b)},
        ]
        patcher = mock.patch.dict(
            os.environ,
            {"GATEWAY_TENANTS": json.dumps(self.table)},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def _write(self, root: Path, members: object) -> None:
        document = {
            "server": {
                "auth": {
                    "mode": "jwt",
                    "members": members,
                    "jwt": {
                        "issuer": "https://issuer.test",
                        "audience": "gateway",
                        "jwksFile": "jwks.json",
                    },
                }
            }
        }
        (root / "agent-gateway.yaml").write_text(
            yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
        )
        config_loader.reset_cache()

    def _config(self, root: Path) -> dict[str, Any]:
        document: dict[str, Any] = yaml.safe_load(
            (root / "agent-gateway.yaml").read_text(encoding="utf-8")
        )
        return document

    def _run(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = minod.members_command(argv)
        return code, out.getvalue()

    def test_mapping_add_remove_and_list_preserve_other_tenants(self) -> None:
        self._write(
            self.root_a,
            {"tenant-a": ["user-a"], "tenant-b": ["user-b"], "other": ["keep"]},
        )
        code, _ = self._run(["add", "--tenant", "tenant-a", "--user", "user-c"])
        self.assertEqual(code, 0)
        document = self._config(self.root_a)
        self.assertEqual(
            document["server"]["auth"]["members"],
            {
                "tenant-a": ["user-a", "user-c"],
                "tenant-b": ["user-b"],
                "other": ["keep"],
            },
        )
        code, output = self._run(["list", "--tenant", "tenant-a"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["members"], ["user-a", "user-c"])
        code, _ = self._run(["remove", "--tenant", "tenant-a", "--user", "user-a"])
        self.assertEqual(code, 0)
        document = self._config(self.root_a)
        self.assertEqual(
            document["server"]["auth"]["members"],
            {
                "tenant-a": ["user-c"],
                "tenant-b": ["user-b"],
                "other": ["keep"],
            },
        )
        backup = self.root_a / "agent-gateway.yaml.bak"
        self.assertTrue(backup.is_file())

    def test_list_and_string_containers_keep_type(self) -> None:
        self._write(self.root_a, ["user-a"])
        code, _ = self._run(["add", "--tenant", "tenant-a", "--user", "user-b"])
        self.assertEqual(code, 0)
        self.assertEqual(
            self._config(self.root_a)["server"]["auth"]["members"],
            ["user-a", "user-b"],
        )
        self._write(self.root_b, "user-b")
        code, _ = self._run(["add", "--tenant", "tenant-b", "--user", "user-c"])
        self.assertEqual(code, 0)
        self.assertEqual(
            self._config(self.root_b)["server"]["auth"]["members"],
            "user-b, user-c",
        )
        code, output = self._run(["list", "--tenant", "tenant-b"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["members"], ["user-b", "user-c"])

    def test_mapping_with_wildcard_adds_explicit_tenant_key(self) -> None:
        self._write(self.root_a, {"*": ["user-a"], "tenant-b": ["user-b"]})
        code, _ = self._run(["add", "--tenant", "tenant-a", "--user", "user-c"])
        self.assertEqual(code, 0)
        members = self._config(self.root_a)["server"]["auth"]["members"]
        self.assertEqual(members["*"], ["user-a"])
        self.assertEqual(members["tenant-b"], ["user-b"])
        self.assertEqual(members["tenant-a"], ["user-a", "user-c"])

    def test_tenants_validate_rejects_jwt_without_members(self) -> None:
        self._write(self.root_a, [])
        self._write(self.root_b, ["user-b"])
        out = io.StringIO()
        with redirect_stdout(out):
            code = minod.tenants_command(["validate"])
        self.assertEqual(code, 2)
        self.assertIn("members", out.getvalue())


if __name__ == "__main__":
    unittest.main()
