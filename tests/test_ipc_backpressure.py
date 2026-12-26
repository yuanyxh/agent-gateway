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

    async def test_disconnect_cancels_inflight_and_releases_budget(self) -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def blocking(_context: Any, _params: Any, _progress: Any) -> Any:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        dispatcher = IpcDispatcher()
        dispatcher.register("plain", blocking, heavy=True)
        server = IpcServer(
            dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
            max_concurrency=1,
            heavy_per_tenant=1,
            queue_limit=4,
        )
        await server.start()
        client = IpcClient(socket_path=self.socket_path)
        try:
            pending = asyncio.create_task(
                client.call("plain", {}, self.context, timeout_s=5)
            )
            await started.wait()
            writer = client._writer
            assert writer is not None
            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0.15)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(server._budget.snapshot(), {"active": 0, "waiting": 0})
            self.assertEqual(server._tasks, {})
            self.assertEqual(server._connections, set())
            fresh = IpcClient(socket_path=self.socket_path)
            try:
                dispatcher.register("fast", self._fast, heavy=False)
                result = await fresh.call("fast", {}, self.context, timeout_s=2)
                self.assertEqual(result["ok"], True)
            finally:
                await fresh.close()
            with self.assertRaises(IpcError):
                await pending
        finally:
            await client.close()
            await server.stop()

    async def test_disconnect_cancels_queued_budget_waiter(self) -> None:
        first_started = asyncio.Event()
        first_release = asyncio.Event()
        heavy_started = asyncio.Event()

        async def plain(_context: Any, _params: Any, _progress: Any) -> Any:
            first_started.set()
            await first_release.wait()
            return {"ok": True}

        async def heavy(_context: Any, _params: Any, _progress: Any) -> Any:
            heavy_started.set()
            await asyncio.Event().wait()
            return {"ok": True}

        dispatcher = IpcDispatcher()
        dispatcher.register("plain", plain, heavy=False)
        dispatcher.register("heavy", heavy, heavy=True)
        server = IpcServer(
            dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
            max_concurrency=1,
            heavy_per_tenant=1,
            queue_limit=4,
        )
        await server.start()
        client = IpcClient(socket_path=self.socket_path)
        heavy_client = IpcClient(socket_path=self.socket_path)
        try:
            first = asyncio.create_task(
                client.call("plain", {}, self.context, timeout_s=5)
            )
            await first_started.wait()
            queued = asyncio.create_task(
                heavy_client.call("heavy", {}, self.context, timeout_s=5)
            )
            for _ in range(50):
                if server._budget.snapshot()["waiting"] == 1:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(server._budget.snapshot(), {"active": 1, "waiting": 1})
            self.assertFalse(heavy_started.is_set())
            writer = heavy_client._writer
            assert writer is not None
            writer.close()
            await writer.wait_closed()
            for _ in range(50):
                if server._budget.snapshot()["waiting"] == 0:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(server._budget.snapshot(), {"active": 1, "waiting": 0})
            self.assertFalse(server._budget._heavy_sem("t1").locked())
            self.assertFalse(heavy_started.is_set())
            with self.assertRaises(IpcError):
                await asyncio.wait_for(queued, timeout=1)
            first_release.set()
            self.assertEqual((await first)["ok"], True)
            fresh = IpcClient(socket_path=self.socket_path)
            try:
                heavy_release = asyncio.Event()

                async def fast_heavy(
                    _context: Any, _params: Any, _progress: Any
                ) -> Any:
                    heavy_release.set()
                    return {"ok": True}

                dispatcher.register("fast_heavy", fast_heavy, heavy=True)
                result = await fresh.call("fast_heavy", {}, self.context, timeout_s=2)
                self.assertTrue(result["ok"])
            finally:
                await fresh.close()
            with self.assertRaises(Exception):
                await queued
        finally:
            await heavy_client.close()
            await client.close()
            await server.stop()

    async def _fast(self, _context: Any, _params: Any, _progress: Any) -> Any:
        return {"ok": True}


if __name__ == "__main__":
    unittest.main()
