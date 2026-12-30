"""Tenant-scoped clients for memory-worker and scheduler-worker IPC."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.client import IpcClient
from agent_gateway.services.ipc.protocol import (
    DEFAULT_TIMEOUT_S,
    HEALTH_TIMEOUT_S,
    LONG_TIMEOUT_S,
    RpcProgress,
    RpcResponse,
    is_long_method,
)
from agent_gateway.services.ipc.transport import (
    ROLE_MEMORY_WORKER,
    ROLE_SCHEDULER_WORKER,
    socket_path,
)

logger = setup_logging("server")

ProgressCallback = Callable[[int, int, str], Awaitable[None] | None]
DEFAULT_POOL_MAX_CLIENTS = 64
DEFAULT_POOL_IDLE_TTL_S = 300.0


@dataclass
class _PoolEntry:
    client: Any
    last_used: float
    active: int = 0
    retired: bool = False


@dataclass
class _KeyLock:
    lock: asyncio.Lock
    refs: int = 0


class _ClientPool:
    """Bounded LRU pool of IPC clients with idle reclamation."""

    def __init__(
        self,
        *,
        max_clients: int = DEFAULT_POOL_MAX_CLIENTS,
        idle_ttl_s: float = DEFAULT_POOL_IDLE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_clients = max(1, int(max_clients))
        self.idle_ttl_s = float(idle_ttl_s)
        self._clock = clock
        self._entries: OrderedDict[tuple[str, str, str], _PoolEntry] = OrderedDict()
        self._locks: dict[tuple[str, str, str], _KeyLock] = {}
        self._reaper: asyncio.Task[Any] | None = None
        self._closed = False
        self.evictions = 0
        self.closed_count = 0

    def _ensure_reaper(self) -> None:
        if self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._reaper is not None and not self._reaper.done():
            return
        interval = (
            max(0.05, min(self.idle_ttl_s / 2, 30.0)) if self.idle_ttl_s > 0 else 30.0
        )
        self._reaper = loop.create_task(self._reap_loop(interval))

    async def _reap_loop(self, interval: float) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(interval)
                await self.sweep_idle()
        except asyncio.CancelledError:
            return

    @asynccontextmanager
    async def _key_lock(self, key: tuple[str, str, str]) -> AsyncIterator[None]:
        state = self._locks.get(key)
        if state is None:
            state = _KeyLock(asyncio.Lock())
            self._locks[key] = state
        state.refs += 1
        try:
            async with state.lock:
                yield
        finally:
            state.refs -= 1
            if state.refs <= 0 and self._locks.get(key) is state:
                self._locks.pop(key, None)

    async def _close_entry(self, entry: _PoolEntry) -> None:
        if entry.retired and entry.active == 0 and entry.client is None:
            return
        entry.retired = True
        client = entry.client
        entry.client = None
        if client is not None:
            try:
                result = client.close()
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - closing must not raise
                pass
            self.closed_count += 1

    async def acquire(
        self,
        key: tuple[str, str, str],
        context: TenantContext,
        factory: Callable[[TenantContext], Any],
    ) -> _PoolEntry:
        if self._closed:
            raise RuntimeError("client pool is closed")
        self._ensure_reaper()
        async with self._key_lock(key):
            if self._closed:
                raise RuntimeError("client pool is closed")
            entry = self._entries.get(key)
            if entry is not None and entry.retired:
                self._entries.pop(key, None)
                entry = None
            if entry is None:
                entry = _PoolEntry(client=factory(context), last_used=self._clock())
                self._entries[key] = entry
            entry.last_used = self._clock()
            entry.active += 1
            self._entries.move_to_end(key)
        await self._evict_overflow()
        return entry

    async def release(self, key: tuple[str, str, str], entry: _PoolEntry) -> None:
        if key not in self._locks and self._entries.get(key) is None:
            entry.active = max(0, entry.active - 1)
        else:
            async with self._key_lock(key):
                entry.active = max(0, entry.active - 1)
                entry.last_used = self._clock()
                if (
                    entry.retired
                    and entry.active == 0
                    and self._entries.get(key) is entry
                ):
                    self._entries.pop(key, None)
        if entry.retired and entry.active == 0:
            await self._close_entry(entry)
        else:
            await self._evict_overflow()

    async def _evict_overflow(self) -> None:
        while len(self._entries) > self.max_clients:
            victim_key: tuple[str, str, str] | None = None
            for key, candidate in self._entries.items():
                if candidate.active == 0 and not candidate.retired:
                    victim_key = key
                    break
            if victim_key is None:
                break
            victim: _PoolEntry | None = None
            async with self._key_lock(victim_key):
                current = self._entries.get(victim_key)
                if current is not None and current.active == 0 and not current.retired:
                    self._entries.pop(victim_key, None)
                    victim = current
                    self.evictions += 1
            if victim is None:
                # The candidate became active between scan and lock; try again.
                if all(
                    item.active > 0 or item.retired for item in self._entries.values()
                ):
                    break
                continue
            await self._close_entry(victim)

    async def sweep_idle(self) -> int:
        if self.idle_ttl_s <= 0:
            return 0
        now = self._clock()
        candidates = [
            key
            for key, entry in list(self._entries.items())
            if entry.active == 0
            and not entry.retired
            and now - entry.last_used > self.idle_ttl_s
        ]
        victims: list[_PoolEntry] = []
        for key in candidates:
            async with self._key_lock(key):
                entry = self._entries.get(key)
                if (
                    entry is not None
                    and entry.active == 0
                    and not entry.retired
                    and self._clock() - entry.last_used > self.idle_ttl_s
                ):
                    self._entries.pop(key, None)
                    victims.append(entry)
                    self.evictions += 1
        for victim in victims:
            await self._close_entry(victim)
        return len(victims)

    async def evict(
        self,
        *,
        key: tuple[str, str, str] | None = None,
        tenant_id: str = "",
    ) -> int:
        targets = [
            existing_key
            for existing_key, entry in list(self._entries.items())
            if (key is None or existing_key == key)
            and (not tenant_id or existing_key[0] == tenant_id)
            and not entry.retired
        ]
        closed = 0
        for existing_key in targets:
            victim: _PoolEntry | None = None
            async with self._key_lock(existing_key):
                entry = self._entries.get(existing_key)
                if entry is None:
                    continue
                entry.retired = True
                if entry.active == 0:
                    self._entries.pop(existing_key, None)
                    victim = entry
            if victim is not None:
                await self._close_entry(victim)
                closed += 1
        return closed

    def peek(self, key: tuple[str, str, str]) -> Any | None:
        entry = self._entries.get(key)
        if entry is None or entry.retired:
            return None
        return entry.client

    def stats(self) -> dict[str, int]:
        return {
            "size": len(self._entries),
            "active": sum(entry.active for entry in self._entries.values()),
            "evictions": self.evictions,
            "closed": self.closed_count,
            "max_clients": self.max_clients,
        }

    async def close(self) -> None:
        self._closed = True
        reaper = self._reaper
        self._reaper = None
        if reaper is not None:
            reaper.cancel()
            await asyncio.gather(reaper, return_exceptions=True)
        entries = list(self._entries.values())
        self._entries.clear()
        for entry in entries:
            entry.active = 0
            await self._close_entry(entry)
        self._locks.clear()


class MemoryWorkerClient:
    """Forward memory/retrieval/graph/anchor/snapshot/schedule calls to a worker."""

    def __init__(
        self,
        *,
        socket_paths: Mapping[str, str] | None = None,
        http_urls: Mapping[str, str] | None = None,
        client_factory: Callable[[TenantContext], IpcClient] | None = None,
        max_clients: int = DEFAULT_POOL_MAX_CLIENTS,
        idle_ttl_s: float = DEFAULT_POOL_IDLE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._socket_paths = dict(socket_paths or {})
        self._http_urls = dict(http_urls or {})
        self._factory = client_factory
        self._pool = _ClientPool(
            max_clients=max_clients, idle_ttl_s=idle_ttl_s, clock=clock
        )

    @staticmethod
    def _key(context: TenantContext) -> tuple[str, str, str]:
        return (context.tenant_id, context.root, context.user_id)

    def _make_client(self, context: TenantContext) -> Any:
        if self._factory is not None:
            return self._factory(context)
        if context.tenant_id in self._http_urls:
            return IpcClient(http_url=self._http_urls[context.tenant_id])
        path = self._socket_paths.get(context.tenant_id) or socket_path(
            context, ROLE_MEMORY_WORKER
        )
        return IpcClient(
            socket_path=path,
            context=context,
            role=ROLE_MEMORY_WORKER,
            connect_timeout_s=HEALTH_TIMEOUT_S,
        )

    @asynccontextmanager
    async def _borrow(self, context: TenantContext) -> AsyncIterator[Any]:
        key = self._key(context)
        entry = await self._pool.acquire(key, context, self._make_client)
        try:
            yield entry.client
        finally:
            await self._pool.release(key, entry)

    def _timeout(self, method: str, timeout_s: float | None) -> float:
        if timeout_s is not None:
            return float(timeout_s)
        return LONG_TIMEOUT_S if is_long_method(method) else DEFAULT_TIMEOUT_S

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> Any:
        async with self._borrow(context) as client:
            return await client.call(
                method,
                params,
                context,
                self._timeout(method, timeout_s),
                on_progress=on_progress,
            )

    async def stream(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> AsyncIterator[RpcProgress | RpcResponse]:
        async with self._borrow(context) as client:
            async for item in client.stream(
                method,
                params,
                context,
                self._timeout(method, timeout_s),
            ):
                yield item

    async def tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> Any:
        return await self.call(
            f"tool.{name}",
            {"arguments": dict(arguments)},
            context,
            timeout_s,
            on_progress=on_progress,
        )

    async def rest(
        self,
        method: str,
        context: TenantContext,
        *,
        http_method: str = "POST",
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        result: Any = await self.call(
            method,
            {
                "method": http_method,
                "query": dict(query or {}),
                "body": dict(body or {}),
            },
            context,
            timeout_s,
        )
        if isinstance(result, dict):
            return result
        return {
            "status_code": 200,
            "body": {"ok": True, "result": result},
            "headers": {},
        }

    async def maintenance(
        self,
        name: str,
        params: Mapping[str, Any] | None,
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        result: Any = await self.call(
            f"maintenance.{name}", dict(params or {}), context, timeout_s
        )
        return result if isinstance(result, dict) else {"result": result}

    async def health(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("health", {}, context, timeout_s=HEALTH_TIMEOUT_S)
        return result if isinstance(result, dict) else {"status": "ok", "raw": result}

    async def status(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("status", {}, context, timeout_s=HEALTH_TIMEOUT_S)
        return result if isinstance(result, dict) else {"raw": result}

    async def service_health(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call(
            "service.health", {}, context, timeout_s=HEALTH_TIMEOUT_S
        )
        return result if isinstance(result, dict) else {"raw": result}

    def pool_stats(self) -> dict[str, int]:
        return self._pool.stats()

    async def sweep_idle(self) -> int:
        return await self._pool.sweep_idle()

    async def evict(
        self,
        *,
        context: TenantContext | None = None,
        tenant_id: str = "",
    ) -> int:
        return await self._pool.evict(
            key=self._key(context) if context is not None else None,
            tenant_id=tenant_id,
        )

    async def close(self) -> None:
        await self._pool.close()


class SchedulerWorkerClient:
    """Optional IPC client for scheduler-worker status and triggers."""

    def __init__(
        self,
        *,
        socket_paths: Mapping[str, str] | None = None,
        http_urls: Mapping[str, str] | None = None,
        max_clients: int = DEFAULT_POOL_MAX_CLIENTS,
        idle_ttl_s: float = DEFAULT_POOL_IDLE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._socket_paths = dict(socket_paths or {})
        self._http_urls = dict(http_urls or {})
        self._pool = _ClientPool(
            max_clients=max_clients, idle_ttl_s=idle_ttl_s, clock=clock
        )

    @staticmethod
    def _key(context: TenantContext) -> tuple[str, str, str]:
        return (context.tenant_id, context.root, context.user_id)

    def _make_client(self, context: TenantContext) -> Any:
        if context.tenant_id in self._http_urls:
            return IpcClient(http_url=self._http_urls[context.tenant_id])
        path = self._socket_paths.get(context.tenant_id) or socket_path(
            context, ROLE_SCHEDULER_WORKER
        )
        return IpcClient(
            socket_path=path,
            context=context,
            role=ROLE_SCHEDULER_WORKER,
            connect_timeout_s=HEALTH_TIMEOUT_S,
        )

    @asynccontextmanager
    async def _borrow(self, context: TenantContext) -> AsyncIterator[Any]:
        key = self._key(context)
        entry = await self._pool.acquire(key, context, self._make_client)
        try:
            yield entry.client
        finally:
            await self._pool.release(key, entry)

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> Any:
        async with self._borrow(context) as client:
            return await client.call(
                method, params, context, timeout_s or DEFAULT_TIMEOUT_S
            )

    async def status(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("status", {}, context, timeout_s=HEALTH_TIMEOUT_S)
        return result if isinstance(result, dict) else {"raw": result}

    def pool_stats(self) -> dict[str, int]:
        return self._pool.stats()

    async def sweep_idle(self) -> int:
        return await self._pool.sweep_idle()

    async def evict(
        self,
        *,
        context: TenantContext | None = None,
        tenant_id: str = "",
    ) -> int:
        return await self._pool.evict(
            key=self._key(context) if context is not None else None,
            tenant_id=tenant_id,
        )

    async def close(self) -> None:
        await self._pool.close()
