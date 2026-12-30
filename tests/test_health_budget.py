"""Health probe must stay within the host watchdog budget under IPC contention."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import patch

from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.ipc.client import IpcClient
from agent_gateway.services.ipc.protocol import RpcRequest
from agent_gateway.services.ipc.server import IpcDispatcher, IpcServer
from agent_gateway.services.rest.routes import health_route
from starlette.applications import Starlette
from starlette.testclient import TestClient

HEALTH_WATCHDOG_TIMEOUT_S = 2.0


class _SlowMemoryClient:
    def __init__(self, delay: float = 1.0) -> None:
        self.delay = delay

    async def service_health(self, context: TenantContext) -> dict[str, Any]:
        await asyncio.sleep(self.delay)
        return {"status": "ok"}


class _FastScheduler:
    async def status(self, context: TenantContext) -> dict[str, Any]:
        return {"status": "ok"}


class HealthBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_answers_within_host_probe_timeout(self) -> None:
        ctx = TenantContext("t1", "u1", tempfile.mkdtemp())
        route = health_route(_SlowMemoryClient(2.0), _FastScheduler())
        app = Starlette(routes=[route])
        with TestClient(app, base_url="http://127.0.0.1:9001") as client:
            started = time.monotonic()
            with bind_tenant_context(ctx):
                response = client.get("/health")
            elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 200)
        self.assertLess(elapsed, HEALTH_WATCHDOG_TIMEOUT_S)
        self.assertEqual(response.json()["status"], "degraded")

    async def test_health_ipc_bypasses_saturated_heavy_budget(self) -> None:
        ctx = TenantContext("t1", "u1", tempfile.mkdtemp())
        dispatcher = IpcDispatcher()
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking(
            _context: TenantContext, _params: dict[str, Any], _p: Any
        ) -> dict[str, Any]:
            started.set()
            await release.wait()
            return {"ok": True}

        async def service_health(
            _context: TenantContext, _params: dict[str, Any], _p: Any
        ) -> dict[str, Any]:
            await asyncio.sleep(0.05)
            return {
                "status": "ok",
                "memory_network": {},
                "quality": {},
                "schedules": {},
            }

        dispatcher.register("tool.recall", blocking, heavy=True)
        dispatcher.register("service.health", service_health, heavy=False)
        with tempfile.TemporaryDirectory() as tmp:
            server = IpcServer(
                dispatcher,
                socket_path=os.path.join(tmp, "run", "health.sock"),
                contexts=[ctx],
                max_concurrency=1,
                heavy_per_tenant=1,
            )
            await server.start()
            client = IpcClient(socket_path=server.socket_path)
            held = asyncio.create_task(client.call("tool.recall", {}, ctx, timeout_s=5))
            await started.wait()
            try:
                begin = time.monotonic()
                result = await asyncio.wait_for(
                    client.call("service.health", {}, ctx, timeout_s=1.0),
                    timeout=HEALTH_WATCHDOG_TIMEOUT_S,
                )
                self.assertLess(time.monotonic() - begin, HEALTH_WATCHDOG_TIMEOUT_S)
                self.assertEqual(result["status"], "ok")
            finally:
                release.set()
                await held
                await client.close()
                await server.stop()

    async def test_validate_tenant_error_does_not_leak_light_budget(self) -> None:
        ctx = TenantContext("t1", "u1", tempfile.mkdtemp())
        dispatcher = IpcDispatcher()

        async def service_health(
            _context: TenantContext, _params: dict[str, Any], _p: Any
        ) -> dict[str, Any]:
            return {"status": "ok"}

        dispatcher.register("service.health", service_health, heavy=False)
        with tempfile.TemporaryDirectory() as tmp:
            server = IpcServer(
                dispatcher,
                socket_path=os.path.join(tmp, "run", "health.sock"),
                contexts=[ctx],
                heavy_per_tenant=1,
            )
            await server.start()
            bad = TenantContext("t1", "u1", os.path.join(tmp, "missing"))
            request = RpcRequest(
                request_id="r1",
                trace_id="t1",
                tenant=bad,
                method="service.health",
                params={},
            )

            async def send(_frame: Any) -> None:
                return None

            with patch.object(
                server, "_validate_tenant", side_effect=RuntimeError("sqlite corrupted")
            ):
                with self.assertRaises(RuntimeError):
                    await server._process_request(request, send)
            await server.stop()
            self.assertEqual(
                server._light_budget.snapshot(), {"active": 0, "waiting": 0}
            )

    async def test_cancel_send_is_bounded(self) -> None:
        ctx = TenantContext("t1", "u1", tempfile.mkdtemp())
        client = IpcClient(socket_path=os.path.join(ctx.root, "run", "s.sock"))
        lock = asyncio.Lock()
        await lock.acquire()
        client._write_lock = lock
        client._writer = type("_Writer", (), {"is_closing": lambda self: False})()
        begin = time.monotonic()
        await asyncio.wait_for(client._send_cancel("req-1"), timeout=0.5)
        self.assertLess(time.monotonic() - begin, 0.4)
