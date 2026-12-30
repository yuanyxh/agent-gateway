"""IPC endpoint derivation and long-path fallback."""

from __future__ import annotations


import os
import tempfile
import unittest
from unittest import mock

from agent_gateway.core import platform as plat
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.transport import socket_path

SLASH_TMP = "/" + "tmp"


LONG_ROOT = f"{SLASH_TMP}/" + "longseg/" * 15 + "end"
LONG_DIGEST = "61155e8336c4"


class SocketPathTest(unittest.TestCase):
    def test_short_root_uses_tenant_run_dir(self) -> None:
        with mock.patch.object(plat, "WINDOWS", False):
            with tempfile.TemporaryDirectory() as root:
                context = TenantContext("local", "u1", root)
                self.assertEqual(
                    socket_path(context, "memory-worker"),
                    os.path.join(root, "run", "memory-worker.sock"),
                )

    def test_long_root_falls_back_to_temp_digest_path(self) -> None:
        with mock.patch.object(plat, "WINDOWS", False):
            context = TenantContext("local", "u1", LONG_ROOT)
            path = socket_path(context, "memory-worker")
            self.assertEqual(
                path,
                os.path.join(
                    plat.temp_dir(),
                    f"agent-gateway-{plat.user_id()}",
                    f"memory-worker-{LONG_DIGEST}.sock",
                ),
            )
            self.assertLessEqual(len(path.encode("utf-8")), 100)

    def test_windows_uses_tcp_endpoint(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            context = TenantContext("local", "u1", LONG_ROOT)
            self.assertEqual(
                socket_path(context, "memory-worker"),
                "tcp:local:memory-worker",
            )

    def test_long_root_depends_on_role_and_tenant(self) -> None:
        with mock.patch.object(plat, "WINDOWS", False):
            local = TenantContext("local", "u1", LONG_ROOT)
            other = TenantContext("acme", "u1", LONG_ROOT)
            self.assertNotEqual(
                socket_path(local, "memory-worker"),
                socket_path(local, "scheduler-worker"),
            )
            self.assertNotEqual(
                socket_path(local, "memory-worker"),
                socket_path(other, "memory-worker"),
            )


if __name__ == "__main__":
    unittest.main()
