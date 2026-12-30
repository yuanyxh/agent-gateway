"""Transport endpoints and framing helpers for internal IPC.

Unix uses Unix domain sockets; Windows uses a loopback TCP port negotiated
through a private port file under the tenant run directory. Framing stays
identical across platforms.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_gateway.core import platform as plat
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.errors import (
    IPC_PAYLOAD_TOO_LARGE,
    IPC_PROTOCOL_ERROR,
    IpcError,
)
from agent_gateway.services.ipc.protocol import (
    FRAME_HELLO,
    MAX_FRAME_BYTES,
    decode_frame,
    encode_frame,
)

ROLE_MEMORY_WORKER = "memory-worker"
ROLE_SCHEDULER_WORKER = "scheduler-worker"
RUN_SUBDIR = "run"
PORT_SUFFIX = ".port"


def _endpoint_kind(endpoint: str) -> str:
    if endpoint.startswith("tcp:"):
        return "tcp"
    return "unix"


def _port_file(context: TenantContext, role: str) -> Path:
    return Path(context.path(RUN_SUBDIR, f"{role}{PORT_SUFFIX}"))


def socket_path(context: TenantContext, role: str) -> str:
    """Resolve a Unix socket path (or a TCP endpoint descriptor on Windows)."""
    if plat.WINDOWS:
        return f"tcp:{context.tenant_id}:{role}"
    candidate = context.path(RUN_SUBDIR, f"{role}.sock")
    if len(candidate.encode("utf-8")) <= 100:
        return candidate
    digest = hashlib.sha256(
        f"{context.tenant_id}\0{context.root}".encode("utf-8")
    ).hexdigest()[:12]
    base = plat.temp_dir() / f"agent-gateway-{plat.user_id()}"
    return os.path.join(base, f"{role}-{digest}.sock")


def ensure_run_dir(context: TenantContext) -> str:
    directory = context.path(RUN_SUBDIR)
    os.makedirs(directory, exist_ok=True)
    plat.private_dir(directory)
    return directory


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError as exc:
        raise EOFError("connection closed") from exc
    length = int.from_bytes(header, "big")
    if length <= 0 or length > MAX_FRAME_BYTES:
        raise IpcError(
            IPC_PAYLOAD_TOO_LARGE,
            f"frame length {length} exceeds {MAX_FRAME_BYTES}",
        )
    try:
        payload = await reader.readexactly(length)
    except asyncio.IncompleteReadError as exc:
        raise IpcError(IPC_PROTOCOL_ERROR, "truncated frame") from exc
    return decode_frame(payload)


async def write_frame(writer: asyncio.StreamWriter, frame: Mapping[str, Any]) -> None:
    data = encode_frame(frame)
    writer.write(len(data).to_bytes(4, "big") + data)
    await writer.drain()


def ndjson_line(frame: Mapping[str, Any]) -> bytes:
    return encode_frame(frame) + b"\n"


def parse_ndjson_line(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_FRAME_BYTES:
        raise IpcError(IPC_PAYLOAD_TOO_LARGE, "line exceeds max frame size")
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise IpcError(IPC_PROTOCOL_ERROR, f"invalid NDJSON frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise IpcError(IPC_PROTOCOL_ERROR, "frame must be a JSON object")
    return {str(key): value for key, value in parsed.items()}


def secure_socket(socket_path: str) -> None:
    plat.private_file(socket_path)


async def start_listener(
    endpoint: str,
    handler: Any,
    *,
    context: TenantContext | None = None,
    role: str = "",
) -> asyncio.AbstractServer:
    """Start a UDS or loopback TCP listener for `endpoint`."""
    if _endpoint_kind(endpoint) != "tcp":
        Path(endpoint).parent.mkdir(parents=True, exist_ok=True)
        plat.private_dir(Path(endpoint).parent)
        server = await asyncio.start_unix_server(handler, path=endpoint)
        secure_socket(endpoint)
        return server
    if context is None or not role:
        raise ValueError("context and role are required for TCP endpoints")
    port_file = _port_file(context, role)
    port_file.parent.mkdir(parents=True, exist_ok=True)
    plat.private_dir(port_file.parent)
    existing = _read_port_file_optional(port_file)
    if existing is not None and _port_owner_alive(existing, context, role):
        raise RuntimeError(f"ipc tcp listener already active: {endpoint}")
    with plat.file_lock(_port_lock_file(context, role), blocking=False):
        existing = _read_port_file_optional(port_file)
        if existing is not None and _port_owner_alive(existing, context, role):
            raise RuntimeError(f"ipc tcp listener already active: {endpoint}")
        return await _start_tcp_listener(handler, context, role, port_file)


async def _start_tcp_listener(
    handler: Any, context: TenantContext, role: str, port_file: Path
) -> asyncio.AbstractServer:
    token = secrets.token_urlsafe(24)
    server = await asyncio.start_server(
        _tcp_handshake(handler, token), host="127.0.0.1", port=0
    )
    sockets: list[Any] = list(server.sockets or [])
    if not sockets:
        server.close()
        raise RuntimeError("ipc tcp listener has no bound socket")
    port = int(sockets[0].getsockname()[1])
    _write_port_file(
        port_file,
        {
            "port": port,
            "token": token,
            "pid": os.getpid(),
            "started_at": plat.process_started_at(os.getpid()),
        },
    )
    return server


def _tcp_handshake(handler: Any, token: str) -> Any:
    async def wrapped(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            frame = await asyncio.wait_for(read_frame(reader), 5.0)
        except (EOFError, IpcError, OSError, asyncio.TimeoutError):
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return
        offered = frame.get("token")
        valid = (
            frame.get("type") == FRAME_HELLO
            and isinstance(offered, str)
            and secrets.compare_digest(offered, token)
        )
        try:
            await write_frame(writer, {"type": FRAME_HELLO, "ok": valid})
        except OSError:
            writer.close()
            return
        if not valid:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return
        await handler(reader, writer)

    return wrapped


async def probe_endpoint(
    endpoint: str, *, context: TenantContext | None = None, role: str = ""
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Probe an existing listener using the same handshake as real clients."""
    return await connect_endpoint(endpoint, context=context, role=role)


async def connect_endpoint(
    endpoint: str, *, context: TenantContext | None = None, role: str = ""
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to a UDS or loopback TCP endpoint."""
    if _endpoint_kind(endpoint) != "tcp":
        return await asyncio.open_unix_connection(endpoint)
    if context is None or not role:
        raise ValueError("context and role are required for TCP endpoints")
    info = _read_port_file(_port_file(context, role))
    reader, writer = await asyncio.open_connection("127.0.0.1", int(info["port"]))
    try:
        await write_frame(
            writer,
            {
                "type": FRAME_HELLO,
                "token": str(info.get("token") or ""),
            },
        )
        ack = await read_frame(reader)
    except (EOFError, IpcError, OSError) as exc:
        writer.close()
        raise IpcError(IPC_PROTOCOL_ERROR, f"ipc handshake failed: {exc}") from exc
    if ack.get("type") != FRAME_HELLO or not ack.get("ok"):
        writer.close()
        raise IpcError(IPC_PROTOCOL_ERROR, "ipc handshake rejected")
    return reader, writer


async def stop_listener(
    server: asyncio.AbstractServer,
    endpoint: str,
    *,
    context: TenantContext | None = None,
    role: str = "",
) -> None:
    """Close a listener and remove its socket or port descriptor."""
    server.close()
    await server.wait_closed()
    if _endpoint_kind(endpoint) == "tcp":
        if context is not None and role:
            with plat.file_lock(_port_lock_file(context, role), blocking=False):
                _port_file(context, role).unlink(missing_ok=True)
        return
    try:
        os.unlink(endpoint)
    except OSError:
        pass


def _port_lock_file(context: TenantContext, role: str) -> Path:
    return _port_file(context, role).with_name(f"{role}.port.lock")


def _read_port_file_optional(path: Path) -> dict[str, Any] | None:
    try:
        return _read_port_file(path)
    except IpcError:
        return None


def _port_owner_alive(info: dict[str, Any], context: TenantContext, role: str) -> bool:
    port = info.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        return False
    if not plat.is_port_available(port):
        return True
    pid = info.get("pid")
    started_at = info.get("started_at")
    if type(pid) is int:
        stamp = started_at if isinstance(started_at, (int, float)) else None
        if plat.pid_alive(pid, started_at=stamp):
            return True
    return False


def _write_port_file(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    plat.private_file(tmp)
    os.replace(tmp, path)


def _read_port_file(path: Path) -> dict[str, Any]:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IpcError(
            IPC_PROTOCOL_ERROR, f"ipc port file unavailable: {path}"
        ) from exc
    if not isinstance(data, dict):
        raise IpcError(IPC_PROTOCOL_ERROR, f"invalid ipc port file: {path}")
    port = data.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise IpcError(IPC_PROTOCOL_ERROR, f"invalid ipc port file: {path}")
    return data
