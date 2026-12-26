"""Bounded LRU IPC client pool, idle reclamation and concurrency tests."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any, cast

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.edge.worker_client import MemoryWorkerClient
from agent_gateway.services.ipc.client import IpcClient, ProgressCallback


class FakeClient:
    def __init__(self, label: str) -> None:
        self.label = label
        self.closed = False
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.started: asyncio.Event | None = None

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> Any:
        self.calls += 1
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        return {"client": self.label, "user": context.user_id}

    async def stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        if False:
            yield None

    async def close(self) -> None:
        self.closed = True


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class IpcPoolBoundsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = str(Path(self._tmp.name))
        self.clients: list[FakeClient] = []

    def _ctx(self, user: str) -> TenantContext:
        return TenantContext("tenant-a", user, self.root)

    def _client(self, **kwargs: Any) -> MemoryWorkerClient:
        def factory(context: TenantContext) -> IpcClient:
            client = FakeClient(context.user_id)
            self.clients.append(client)
            return cast(IpcClient, client)

        return MemoryWorkerClient(client_factory=factory, **kwargs)

    def test_100_users_bounded_to_64_with_lru_eviction(self) -> None:
        async def run() -> None:
            client = self._client(max_clients=64, idle_ttl_s=300.0)
            for index in range(100):
                await client.call("health", {}, self._ctx(f"user-{index}"))
            stats = client.pool_stats()
            self.assertEqual(stats["size"], 64)
            self.assertEqual(stats["evictions"], 36)
            self.assertFalse(client._pool.peek(("tenant-a", self.root, "user-0")))
            self.assertTrue(client._pool.peek(("tenant-a", self.root, "user-99")))
            self.assertEqual(sum(1 for c in self.clients if c.closed), 36)
            await client.close()
            self.assertTrue(all(c.closed for c in self.clients))

        asyncio.run(run())

    def test_idle_ttl_closes_connections(self) -> None:
        async def run() -> None:
            clock = FakeClock()
            client = self._client(max_clients=64, idle_ttl_s=10.0, clock=clock)
            ctx = self._ctx("user-a")
            await client.call("health", {}, ctx)
            self.assertEqual(client.pool_stats()["size"], 1)
            clock.now += 5
            self.assertEqual(await client.sweep_idle(), 0)
            clock.now += 6
            self.assertEqual(await client.sweep_idle(), 1)
            self.assertEqual(client.pool_stats()["size"], 0)
            self.assertTrue(self.clients[0].closed)
            await client.close()

        asyncio.run(run())

    def test_ttl_reaper_closes_idle_in_background(self) -> None:
        async def run() -> None:
            clock = FakeClock()
            client = self._client(max_clients=64, idle_ttl_s=0.1, clock=clock)
            await client.call("health", {}, self._ctx("user-a"))
            clock.now += 1.0
            await asyncio.sleep(0.2)
            self.assertEqual(client.pool_stats()["size"], 0)
            self.assertTrue(self.clients[0].closed)
            await client.close()

        asyncio.run(run())

    def test_concurrent_same_user_reuses_single_connection(self) -> None:
        async def run() -> None:
            client = self._client(max_clients=64, idle_ttl_s=300.0)
            ctx = self._ctx("user-a")
            await asyncio.gather(*[client.call("health", {}, ctx) for _ in range(5)])
            self.assertEqual(len(self.clients), 1)
            self.assertEqual(self.clients[0].calls, 5)
            await client.close()

        asyncio.run(run())

    def test_active_request_not_evicted_or_closed(self) -> None:
        async def run() -> None:
            client = self._client(max_clients=1, idle_ttl_s=300.0)
            first_started = asyncio.Event()
            first_gate = asyncio.Event()
            second_started = asyncio.Event()
            second_gate = asyncio.Event()

            async def first() -> None:
                # Arrange gates per user once factory-created clients exist.
                await client.call("health", {}, self._ctx("user-a"))

            original_call = FakeClient.call

            async def gated_call(
                self_: FakeClient,
                method: str,
                params: Mapping[str, Any],
                context: TenantContext,
                timeout_s: float | None = None,
                on_progress: ProgressCallback | None = None,
            ) -> Any:
                if context.user_id == "user-a":
                    first_started.set()
                    await first_gate.wait()
                elif context.user_id == "user-b":
                    second_started.set()
                    await second_gate.wait()
                return await original_call(
                    self_, method, params, context, timeout_s, on_progress
                )

            setattr(FakeClient, "call", gated_call)
            try:
                task_a = asyncio.create_task(first())
                await first_started.wait()
                task_b = asyncio.create_task(
                    client.call("health", {}, self._ctx("user-b"))
                )
                await second_started.wait()
                self.assertEqual(client.pool_stats()["active"], 2)
                first_gate.set()
                await task_a
                self.assertFalse(self.clients[1].closed)
                self.assertEqual(client.pool_stats()["active"], 1)
                second_gate.set()
                await task_b
                self.assertEqual(client.pool_stats()["size"], 1)
                await client.close()
            finally:
                setattr(FakeClient, "call", original_call)

        asyncio.run(run())

    def test_evict_member_closes_only_that_key(self) -> None:
        async def run() -> None:
            client = self._client(max_clients=64, idle_ttl_s=300.0)
            ctx_a = self._ctx("user-a")
            ctx_b = self._ctx("user-b")
            await client.call("health", {}, ctx_a)
            await client.call("health", {}, ctx_b)
            self.assertEqual(await client.evict(context=ctx_a), 1)
            self.assertFalse(client._pool.peek(("tenant-a", self.root, "user-a")))
            self.assertTrue(client._pool.peek(("tenant-a", self.root, "user-b")))
            await client.close()

        asyncio.run(run())


class IpcPoolRaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = str(Path(self._tmp.name))
        self.clients: list[FakeClient] = []
        self.ctx = TenantContext("tenant-a", "user-a", self.root)

    def _client(self, **kwargs: Any) -> MemoryWorkerClient:
        def factory(context: TenantContext) -> IpcClient:
            client = FakeClient(context.user_id)
            self.clients.append(client)
            return cast(IpcClient, client)

        return MemoryWorkerClient(client_factory=factory, **kwargs)

    async def test_release_old_entry_after_evict_keeps_new_entry(self) -> None:
        client = self._client(max_clients=64, idle_ttl_s=300.0)
        first_started = asyncio.Event()
        first_gate = asyncio.Event()
        second_started = asyncio.Event()
        second_gate = asyncio.Event()
        assert client._factory is not None
        original_factory: Callable[[TenantContext], Any] = client._factory

        def gated_factory(context: TenantContext) -> Any:
            fake: Any = original_factory(context)
            if len(self.clients) == 1:
                fake.started = first_started
                fake.gate = first_gate
            else:
                fake.started = second_started
                fake.gate = second_gate
            return fake

        setattr(client, "_factory", gated_factory)
        first = asyncio.create_task(client.call("health", {}, self.ctx))
        await first_started.wait()
        self.assertEqual(await client.evict(context=self.ctx), 0)
        second = asyncio.create_task(client.call("health", {}, self.ctx))
        await second_started.wait()
        self.assertEqual(len(self.clients), 2)
        first_gate.set()
        await first
        self.assertTrue(self.clients[0].closed)
        self.assertFalse(self.clients[1].closed)
        key = ("tenant-a", self.root, "user-a")
        self.assertIs(client._pool.peek(key), self.clients[1])
        self.assertEqual(client.pool_stats()["size"], 1)
        second_gate.set()
        await second
        self.assertEqual(client._pool._locks, {})
        await client.close()

    async def test_locks_are_released_and_acquire_after_close_fails(self) -> None:
        client = self._client(max_clients=2, idle_ttl_s=300.0)
        for index in range(5):
            await client.call(
                "health", {}, TenantContext("tenant-a", f"u-{index}", self.root)
            )
        self.assertEqual(client._pool._locks, {})
        await client.close()
        with self.assertRaises(RuntimeError):
            await client.call("health", {}, self.ctx)
        self.assertEqual(client._pool._locks, {})

    async def test_stale_release_does_not_remove_replacement_entry(self) -> None:
        client = self._client(max_clients=64, idle_ttl_s=300.0)
        key = ("tenant-a", self.root, "user-a")
        stale = await client._pool.acquire(key, self.ctx, client._make_client)
        self.assertEqual(await client.evict(context=self.ctx), 0)
        fresh = await client._pool.acquire(key, self.ctx, client._make_client)
        self.assertIsNot(stale, fresh)
        await client._pool.release(key, stale)
        self.assertTrue(stale.client is None)
        self.assertIs(client._pool.peek(key), fresh.client)
        self.assertEqual(client._pool.stats()["active"], 1)
        await client._pool.release(key, fresh)
        await client.close()


if __name__ == "__main__":
    unittest.main()
