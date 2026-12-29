"""UDS and HTTP-loopback IPC transport, timeout, cancellation and progress."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_gateway.core import trace_context
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.client import IpcClient
from agent_gateway.services.ipc.errors import IpcError
from agent_gateway.services.ipc.protocol import RpcProgress, RpcResponse
from agent_gateway.services.ipc.server import (
    IpcDispatcher,
    IpcServer,
    create_http_app,
)


class IpcTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.context = TenantContext("t1", "u1", self._tmp.name)
        self.other = TenantContext("t2", "u2", str(Path(self._tmp.name) / "other"))
        Path(self.other.root).mkdir()
        self.socket_path = os.path.join(self._tmp.name, "run", "test.sock")
        self.dispatcher = IpcDispatcher()
        self.dispatcher.register("echo", self._echo)
        self.dispatcher.register("slow", self._slow)
        self.dispatcher.register("trace_probe", self._trace_probe)
        self.client: IpcClient | None = None

    async def asyncTearDown(self) -> None:
        if self.client is not None:
            await self.client.close()
        self._tmp.cleanup()

    async def _echo(
        self,
        context: TenantContext,
        params: dict[str, Any],
        progress: Any,
    ) -> dict[str, Any]:
        if params.get("progress"):
            await progress(1, 2, "half")
            await progress(2, 2, "done")
        return {"tenant_id": context.tenant_id, "params": params}

    async def _slow(
        self,
        context: TenantContext,
        params: dict[str, Any],
        progress: Any,
    ) -> dict[str, Any]:
        await asyncio.sleep(float(params.get("seconds", 1.0)))
        return {"ok": True}

    async def _trace_probe(
        self,
        context: TenantContext,
        params: dict[str, Any],
        progress: Any,
    ) -> dict[str, Any]:
        return {"trace_id": trace_context.current()}

    async def test_dispatch_binds_request_trace_id(self) -> None:
        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
        )
        await server.start()
        try:
            self.client = IpcClient(socket_path=self.socket_path)
            trace_id = "rt_20261229_140000_abcdef"
            result = await self.client.call(
                "trace_probe", {}, self.context, trace_id=trace_id
            )
            self.assertEqual(result["trace_id"], trace_id)
        finally:
            await server.stop()

    async def test_uds_call_stream_progress_and_permissions(self) -> None:
        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
        )
        await server.start()
        try:
            mode = stat.S_IMODE(os.stat(self.socket_path).st_mode)
            self.assertEqual(mode, 0o600)
            dir_mode = stat.S_IMODE(os.stat(os.path.dirname(self.socket_path)).st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.client = IpcClient(socket_path=self.socket_path)
            seen: list[tuple[int, int, str]] = []
            result = await self.client.call(
                "echo",
                {"progress": True},
                self.context,
                on_progress=lambda v, t, m: seen.append((v, t, m)),
            )
            self.assertEqual(result["tenant_id"], "t1")
            self.assertEqual(seen, [(1, 2, "half"), (2, 2, "done")])
            items: list[object] = []
            async for item in self.client.stream("echo", {}, self.context):
                items.append(item)
            self.assertIsInstance(items[-1], RpcResponse)
            self.assertEqual(len([i for i in items if isinstance(i, RpcProgress)]), 0)
        finally:
            await server.stop()
        self.assertFalse(os.path.exists(self.socket_path))

    async def test_tenant_mismatch_and_unavailable_errors(self) -> None:
        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
        )
        await server.start()
        try:
            self.client = IpcClient(socket_path=self.socket_path)
            with self.assertRaises(IpcError) as wrong:
                await self.client.call("echo", {}, self.other)
            self.assertEqual(wrong.exception.code, "tenant_invalid")
        finally:
            await server.stop()
        with self.assertRaises(IpcError) as missing:
            await self.client.call("echo", {}, self.context)
        self.assertEqual(missing.exception.code, "worker_unavailable")

    async def test_timeout_and_cancel(self) -> None:
        cancelled = asyncio.Event()
        self.dispatcher.register(
            "cancel_probe",
            lambda _c, _p, _progress: self._cancel_probe(cancelled),
        )
        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
        )
        await server.start()
        try:
            self.client = IpcClient(socket_path=self.socket_path)
            with self.assertRaises(IpcError) as timeout:
                await self.client.call(
                    "slow", {"seconds": 2}, self.context, timeout_s=0.05
                )
            self.assertEqual(timeout.exception.code, "ipc_timeout")
            task = asyncio.create_task(
                self.client.call("cancel_probe", {}, self.context, timeout_s=5)
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(cancelled.wait(), timeout=1.0)
            unknown = await self.client.call("echo", {}, self.context)
            self.assertEqual(unknown["tenant_id"], "t1")
        finally:
            await server.stop()

    async def _cancel_probe(self, event: asyncio.Event) -> dict[str, Any]:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            event.set()
            raise
        return {"ok": True}

    async def test_http_loopback_streams_and_cancels(self) -> None:
        from aiohttp import web

        server = IpcServer(
            self.dispatcher,
            socket_path=self.socket_path,
            contexts=[self.context],
        )
        app = create_http_app(server)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        sockets = getattr(site._server, "sockets", None) or []
        port = sockets[0].getsockname()[1] if sockets else 0
        try:
            self.client = IpcClient(http_url=f"http://127.0.0.1:{port}")
            seen: list[tuple[int, int, str]] = []
            result = await self.client.call(
                "echo",
                {"progress": True},
                self.context,
                on_progress=lambda v, t, m: seen.append((v, t, m)),
            )
            self.assertEqual(result["tenant_id"], "t1")
            self.assertEqual(seen, [(1, 2, "half"), (2, 2, "done")])
            items: list[object] = []
            async for item in self.client.stream(
                "echo", {"progress": True}, self.context
            ):
                items.append(item)
            self.assertTrue(any(isinstance(item, RpcProgress) for item in items))
            self.assertIsInstance(items[-1], RpcResponse)
        finally:
            assert self.client is not None
            await self.client.close()
            self.client = None
            await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
