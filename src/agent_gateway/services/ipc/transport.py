"""Unix domain socket and HTTP loopback framing helpers for internal IPC."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.errors import (
    IPC_PAYLOAD_TOO_LARGE,
    IPC_PROTOCOL_ERROR,
    IpcError,
)
from agent_gateway.services.ipc.protocol import (
    MAX_FRAME_BYTES,
    decode_frame,
    encode_frame,
)

ROLE_MEMORY_WORKER = "memory-worker"
ROLE_SCHEDULER_WORKER = "scheduler-worker"
ROLE_GATEWAY_EDGE = "gateway-edge"
RUN_SUBDIR = "run"


def socket_path(context: TenantContext, role: str) -> str:
    candidate = context.path(RUN_SUBDIR, f"{role}.sock")
    if len(candidate.encode("utf-8")) <= 100:
        return candidate
    digest = hashlib.sha256(
        f"{context.tenant_id}\0{context.root}".encode("utf-8")
    ).hexdigest()[:12]
    base = f"/tmp/agent-gateway-{os.getuid()}"
    return os.path.join(base, f"{role}-{digest}.sock")


def ensure_run_dir(context: TenantContext) -> str:
    directory = context.path(RUN_SUBDIR)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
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
    try:
        os.chmod(socket_path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
