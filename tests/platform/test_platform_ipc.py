"""Platform IPC endpoint abstraction: UDS and Windows loopback TCP."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent_gateway.core import platform as plat
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.errors import IpcError
from agent_gateway.services.ipc.transport import (
    connect_endpoint,
    socket_path,
    start_listener,
    stop_listener,
)


class PlatformIpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_tcp_endpoint_negotiates_port_and_token(self) -> None:
        with TemporaryDirectory() as root:
            context = TenantContext("local", "u1", root)
            endpoint = "tcp:local:memory-worker"
            received: list[bytes] = []

            async def handler(
                reader: asyncio.StreamReader, writer: asyncio.StreamWriter
            ) -> None:
                data = await reader.readexactly(4)
                received.append(data)
                writer.write(b"pong")
                await writer.drain()
                writer.close()

            with mock.patch.object(plat, "WINDOWS", True):
                self.assertEqual(socket_path(context, "memory-worker"), endpoint)
                server = await start_listener(
                    endpoint, handler, context=context, role="memory-worker"
                )
                try:
                    port_file = Path(context.path("run", "memory-worker.port"))
                    info = json.loads(port_file.read_text(encoding="utf-8"))
                    self.assertIsInstance(info["port"], int)
                    self.assertGreater(info["port"], 0)
                    self.assertTrue(info["token"])
                    reader, writer = await connect_endpoint(
                        endpoint, context=context, role="memory-worker"
                    )
                    writer.write(b"ping")
                    await writer.drain()
                    self.assertEqual(await reader.readexactly(4), b"pong")
                    writer.close()
                    await writer.wait_closed()
                    self.assertEqual(received, [b"ping"])
                finally:
                    await stop_listener(
                        server, endpoint, context=context, role="memory-worker"
                    )
            self.assertFalse(Path(context.path("run", "memory-worker.port")).exists())

    async def test_tcp_endpoint_rejects_wrong_token(self) -> None:
        with TemporaryDirectory() as root:
            context = TenantContext("local", "u1", root)
            endpoint = "tcp:local:memory-worker"

            async def handler(
                reader: asyncio.StreamReader, writer: asyncio.StreamWriter
            ) -> None:
                writer.write(b"unexpected")
                await writer.drain()

            server = await start_listener(
                endpoint, handler, context=context, role="memory-worker"
            )
            try:
                port_file = Path(context.path("run", "memory-worker.port"))
                info = json.loads(port_file.read_text(encoding="utf-8"))
                info["token"] = "tampered"
                port_file.write_text(json.dumps(info), encoding="utf-8")
                with self.assertRaises(IpcError):
                    await connect_endpoint(
                        endpoint, context=context, role="memory-worker"
                    )
            finally:
                await stop_listener(
                    server, endpoint, context=context, role="memory-worker"
                )

    async def test_tcp_endpoint_rejects_duplicate_listener(self) -> None:
        with TemporaryDirectory() as root:
            context = TenantContext("local", "u1", root)
            endpoint = "tcp:local:memory-worker"

            async def handler(
                reader: asyncio.StreamReader, writer: asyncio.StreamWriter
            ) -> None:
                writer.close()

            first = await start_listener(
                endpoint, handler, context=context, role="memory-worker"
            )
            try:
                with self.assertRaises(RuntimeError):
                    await start_listener(
                        endpoint, handler, context=context, role="memory-worker"
                    )
            finally:
                await stop_listener(
                    first, endpoint, context=context, role="memory-worker"
                )

    async def test_tcp_endpoint_rejects_invalid_port(self) -> None:
        with TemporaryDirectory() as root:
            context = TenantContext("local", "u1", root)
            from agent_gateway.services.ipc.transport import _read_port_file, _port_file

            with self.assertRaises(IpcError):
                _read_port_file(_port_file(context, "memory-worker"))

    async def test_tcp_endpoint_requires_context_and_role(self) -> None:
        with self.assertRaises(ValueError):
            await start_listener("tcp:local:memory-worker", mock.AsyncMock())
        with self.assertRaises(ValueError):
            await connect_endpoint("tcp:local:memory-worker")


if __name__ == "__main__":
    unittest.main()
