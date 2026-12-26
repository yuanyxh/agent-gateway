"""Mesh peer token rotation and edge security cache invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_gateway.core import config_loader
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.edge.app import EdgeApplication
from agent_gateway.services.edge.mesh_runtime import MeshRuntime


async def _noop_app(scope: Any, receive: Any, send: Any) -> None:
    return None


class MeshTokenReloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("tenant-a", "user-a", str(self.root))
        self.config = self.root / "agent-gateway.yaml"
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def _write(self, token: str, peer_token: str, mesh_token: str = "m1") -> None:
        self.config.write_text(
            json.dumps(
                {
                    "server": {
                        "mesh": {
                            "enabled": True,
                            "gatewayId": "gw-a",
                            "token": mesh_token,
                            "peers": [
                                {
                                    "name": "peer-b",
                                    "baseUrl": "https://peer-b.test",
                                    "token": peer_token,
                                }
                            ],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        config_loader.reset_cache()

    def test_peer_token_rotation_rebuilds_transport(self) -> None:
        self._write("m1", "peer-token-1")
        runtime = MeshRuntime()
        self.addCleanup(runtime.close)
        first = runtime.entry(self.ctx)
        assert first is not None
        first_remote = first.remote
        self.assertEqual(first_remote.peers[0].token, "peer-token-1")
        self._write("m1", "peer-token-2")
        second = runtime.entry(self.ctx)
        assert second is not None
        self.assertIsNot(second.remote, first_remote)
        self.assertEqual(second.remote.peers[0].token, "peer-token-2")
        self.assertTrue(first_remote._client.is_closed)

    def test_edge_security_cache_invalidates_on_config_change(self) -> None:
        self._write("m1", "peer-token-1", mesh_token="mesh-old")
        app = EdgeApplication(_noop_app, enforce_security=False)
        first = app.security_for(self.ctx)
        self.assertEqual(first["token"], "mesh-old")
        self._write("m1", "peer-token-1", mesh_token="mesh-new")
        second = app.security_for(self.ctx)
        self.assertEqual(second["token"], "mesh-new")
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(
            second["fingerprint"], app.security_for(self.ctx)["fingerprint"]
        )


if __name__ == "__main__":
    unittest.main()
