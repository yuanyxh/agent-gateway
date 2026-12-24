"""IPC concurrency, heavy-per-tenant and queue budget tests."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.client import IpcClient
from agent_gateway.services.ipc.errors import IpcError
from agent_gateway.services.ipc.server import IpcDispatcher, IpcServer


class IpcBackpressureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.context = TenantContext("t1", "u1", self._tmp.name)
        self.socket_path = os.path.join(self._tmp.name, "run", "budget.sock")
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.dispatcher = IpcDispatcher()
        self.dispatcher.register("tool.recall", self._blocking, heavy=True)
        self.dispatcher.register("plain", self._blocking, heavy=False)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def _blocking(
        self, _context: TenantContext, _params: dict[str, Any], _progress: Any
    ) -> dict[str, Any]:
        self.started.set()
        await self.release.wait()
        return {"ok": True}

    async def test_queue_and_heavy_limits_return_overloaded(self) -> None:
        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
            max_concurrency=4,
            heavy_per_tenant=1,
            queue_limit=8,
        )
        await server.start()
        client = IpcClient(socket_path=self.socket_path)
        try:
            first = asyncio.create_task(
                client.call("tool.recall", {}, self.context, timeout_s=2)
            )
            await self.started.wait()
            with self.assertRaises(IpcError) as heavy:
                await client.call("tool.recall", {}, self.context, timeout_s=2)
            self.assertEqual(heavy.exception.code, "overloaded")
            assert heavy.exception.retry_after_ms is not None
            self.assertGreater(heavy.exception.retry_after_ms, 0)
            self.release.set()
            self.assertEqual((await first)["ok"], True)
        finally:
            await client.close()
            await server.stop()

    async def test_queue_limit_rejects_waiting_request(self) -> None:
        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
            max_concurrency=1,
            heavy_per_tenant=1,
            queue_limit=1,
        )
        await server.start()
        client = IpcClient(socket_path=self.socket_path)
        try:
            first = asyncio.create_task(
                client.call("plain", {}, self.context, timeout_s=2)
            )
            await self.started.wait()
            second = asyncio.create_task(
                client.call("plain", {}, self.context, timeout_s=2)
            )
            await asyncio.sleep(0.05)
            with self.assertRaises(IpcError) as overloaded:
                await asyncio.wait_for(
                    client.call("plain", {}, self.context, timeout_s=2), timeout=1
                )
            self.assertEqual(overloaded.exception.code, "overloaded")
            self.release.set()
            results = await asyncio.gather(first, second)
            self.assertTrue(all(item["ok"] for item in results))
        finally:
            await client.close()
            await server.stop()


if __name__ == "__main__":
    unittest.main()
