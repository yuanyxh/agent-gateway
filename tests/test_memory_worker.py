"""memory-worker lifecycle, IPC health, tenant isolation and lock conflict."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from agent_gateway.core import daemon
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.client import IpcClient
from agent_gateway.services.ipc.transport import socket_path
from agent_gateway.services.memory.worker import (
    MemoryWorker,
    WorkerLockError,
    serve,
)


class MemoryWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tenant-a"
        self.root.mkdir()
        self.context = TenantContext("t1", "u1", str(self.root))

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_start_health_state_stop_cleanup(self) -> None:
        worker = MemoryWorker([self.context])
        await worker.start()
        try:
            health = worker.health(self.context)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["service"], "memory-worker")
            self.assertTrue(health["ready"])
            self.assertIn("memory-worker", health["components"])
            state = daemon.read_state_for("memory-worker", self.context)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual(state["tenant_id"], "t1")
            self.assertTrue(state["ready"])
            self.assertTrue(Path(str(state["socket"])).exists())
            client = IpcClient(socket_path=socket_path(self.context, "memory-worker"))
            try:
                payload = await client.call("health", {}, self.context, timeout_s=2)
                self.assertEqual(payload["service"], "memory-worker")
                service_health = await client.call(
                    "service.health", {}, self.context, timeout_s=2
                )
                self.assertEqual(service_health["status"], "ok")
                self.assertIn("memory_network", service_health)
            finally:
                await client.close()
        finally:
            await worker.stop()
        self.assertFalse(
            daemon.read_state_for("memory-worker", self.context) is not None
        )
        self.assertFalse(Path(socket_path(self.context, "memory-worker")).exists())
        lock = self.root / "run" / "memory-worker.lock"
        self.assertFalse(lock.exists())

    async def test_maintenance_patch_payload_method_is_registered(self) -> None:
        worker = MemoryWorker([self.context])
        await worker.start()
        client = IpcClient(socket_path=socket_path(self.context, "memory-worker"))
        try:
            result = await client.call(
                "maintenance.patch_memory_payload",
                {"items": []},
                self.context,
                timeout_s=5,
            )
            self.assertIn("error", result)
            self.assertEqual(result["updated"], 0)
        finally:
            await client.close()
            await worker.stop()

    async def test_second_worker_same_tenant_rejected_other_tenant_allowed(
        self,
    ) -> None:
        other_root = Path(self._tmp.name) / "tenant-b"
        other_root.mkdir()
        other = TenantContext("t2", "u2", str(other_root))
        first = MemoryWorker([self.context])
        second = MemoryWorker([self.context])
        third = MemoryWorker([other])
        await first.start()
        try:
            with self.assertRaises(WorkerLockError) as locked:
                await second.start()
            self.assertEqual(locked.exception.code, "storage_locked")
            await third.start()
            try:
                self.assertTrue(third.health(other)["ready"])
                self.assertNotEqual(
                    socket_path(self.context, "memory-worker"),
                    socket_path(other, "memory-worker"),
                )
            finally:
                await third.stop()
        finally:
            await first.stop()

    async def test_serve_ready_and_stop_events(self) -> None:
        ready = asyncio.Event()
        stop = asyncio.Event()

        async def run() -> int:
            return await serve(self.context, stop_event=stop, ready_event=ready)

        task = asyncio.create_task(run())
        await asyncio.wait_for(ready.wait(), timeout=5)
        self.assertTrue(
            daemon.read_state_for("memory-worker", self.context) is not None
        )
        stop.set()
        self.assertEqual(await asyncio.wait_for(task, timeout=5), 0)
        self.assertFalse(Path(socket_path(self.context, "memory-worker")).exists())

    def test_state_json_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TenantContext("t9", "u9", tmp)
            daemon.write_state_for("memory-worker", ctx, socket="/x.sock", ready=True)
            path = Path(tmp) / "runtime" / "memory-worker.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["service"], "memory-worker")
            self.assertEqual(payload["socket"], "/x.sock")
            self.assertTrue(payload["ready"])
            self.assertNotIn("port", payload)
            self.assertTrue(os.path.isfile(path))


if __name__ == "__main__":
    unittest.main()
