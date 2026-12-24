"""Tenant-scoped clients for memory-worker and scheduler-worker IPC."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.client import IpcClient
from agent_gateway.services.ipc.protocol import (
    DEFAULT_TIMEOUT_S,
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


class MemoryWorkerClient:
    """Forward memory/retrieval/graph/anchor/snapshot/schedule calls to a worker."""

    def __init__(
        self,
        *,
        socket_paths: Mapping[str, str] | None = None,
        http_urls: Mapping[str, str] | None = None,
        client_factory: Callable[[TenantContext], IpcClient] | None = None,
    ) -> None:
        self._socket_paths = dict(socket_paths or {})
        self._http_urls = dict(http_urls or {})
        self._factory = client_factory
        self._clients: dict[tuple[str, str, str], IpcClient] = {}

    def _client(self, context: TenantContext) -> IpcClient:
        key = (context.tenant_id, context.root, context.user_id)
        existing = self._clients.get(key)
        if existing is not None:
            return existing
        if self._factory is not None:
            client = self._factory(context)
        elif context.tenant_id in self._http_urls:
            client = IpcClient(http_url=self._http_urls[context.tenant_id])
        else:
            path = self._socket_paths.get(context.tenant_id) or socket_path(
                context, ROLE_MEMORY_WORKER
            )
            client = IpcClient(socket_path=path)
        self._clients[key] = client
        return client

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
        return await self._client(context).call(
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
        async for item in self._client(context).stream(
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
        result: Any = await self.call("health", {}, context, timeout_s=2.0)
        return result if isinstance(result, dict) else {"status": "ok", "raw": result}

    async def status(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("status", {}, context, timeout_s=2.0)
        return result if isinstance(result, dict) else {"raw": result}

    async def service_health(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("service.health", {}, context, timeout_s=2.0)
        return result if isinstance(result, dict) else {"raw": result}

    async def service_status(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("service.status", {}, context, timeout_s=2.0)
        return result if isinstance(result, dict) else {"raw": result}

    def client_for(self, context: TenantContext) -> IpcClient:
        return self._client(context)

    async def close(self) -> None:
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.close()


class SchedulerWorkerClient:
    """Optional IPC client for scheduler-worker status and triggers."""

    def __init__(
        self,
        *,
        socket_paths: Mapping[str, str] | None = None,
        http_urls: Mapping[str, str] | None = None,
    ) -> None:
        self._socket_paths = dict(socket_paths or {})
        self._http_urls = dict(http_urls or {})
        self._clients: dict[tuple[str, str, str], IpcClient] = {}

    def _client(self, context: TenantContext) -> IpcClient:
        key = (context.tenant_id, context.root, context.user_id)
        existing = self._clients.get(key)
        if existing is not None:
            return existing
        if context.tenant_id in self._http_urls:
            client = IpcClient(http_url=self._http_urls[context.tenant_id])
        else:
            path = self._socket_paths.get(context.tenant_id) or socket_path(
                context, ROLE_SCHEDULER_WORKER
            )
            client = IpcClient(socket_path=path)
        self._clients[key] = client
        return client

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> Any:
        return await self._client(context).call(
            method, params, context, timeout_s or DEFAULT_TIMEOUT_S
        )

    async def status(self, context: TenantContext) -> dict[str, Any]:
        result: Any = await self.call("status", {}, context, timeout_s=2.0)
        return result if isinstance(result, dict) else {"raw": result}

    async def close(self) -> None:
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.close()
