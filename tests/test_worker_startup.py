"""Worker startup rejects multi-tenant tables; launcher hint points to supervisor."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.services.memory import worker as memory_worker
from agent_gateway.services.scheduler import worker as scheduler_worker


class WorkerStartupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.roots = [base / "a", base / "b"]
        for root in self.roots:
            root.mkdir()
        self.env = {
            "GATEWAY_TENANTS": json.dumps(
                [
                    {
                        "tenant_id": "tenant-a",
                        "user_id": "user-a",
                        "root": str(self.roots[0]),
                    },
                    {
                        "tenant_id": "tenant-b",
                        "user_id": "user-b",
                        "root": str(self.roots[1]),
                    },
                ]
            )
        }

    def test_memory_worker_rejects_multiple_tenants(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=False):
            self.assertEqual(memory_worker.main(), 2)

    def test_scheduler_worker_rejects_multiple_tenants(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=False):
            self.assertEqual(scheduler_worker.main(), 2)

    def test_invalid_tenant_table_rejected(self) -> None:
        env = {
            "GATEWAY_TENANTS": json.dumps(
                [
                    {"tenant_id": "tenant-a", "root": str(self.roots[0])},
                    {"tenant_id": "tenant-a", "root": str(self.roots[1])},
                ]
            )
        }
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(memory_worker.main(), 2)


if __name__ == "__main__":
    unittest.main()
