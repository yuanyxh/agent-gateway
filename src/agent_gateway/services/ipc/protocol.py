"""JSON envelope framing for the internal IPC protocol."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from agent_gateway.services.ipc.errors import (
    IPC_PAYLOAD_TOO_LARGE,
    IPC_PROTOCOL_ERROR,
    IPC_TENANT_INVALID,
    IpcError,
)

CONNECT_TIMEOUT_S = 2.0
DEFAULT_TIMEOUT_S = 30.0
LONG_TIMEOUT_S = 600.0
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_CONCURRENCY = 32
MAX_HEAVY_PER_TENANT = 4
MAX_QUEUE = 256
DEFAULT_RETRY_AFTER_MS = 500

FRAME_REQUEST = "request"
FRAME_RESPONSE = "response"
FRAME_PROGRESS = "progress"
FRAME_ERROR = "error"
FRAME_CANCEL = "cancel"

LONG_METHOD_PREFIXES = (
    "rest.memory.snapshot",
    "rest.consolidation",
    "rest.retrieval.rebuild",
    "maintenance.projection",
    "maintenance.archive",
    "maintenance.consolidation",
    "maintenance.auto_rejudge",
    "maintenance.anchor_refresh",
    "maintenance.pending_reconcile",
)

HEAVY_METHOD_PREFIXES = (
    "tool.recall",
    "tool.remember",
    "tool.forget",
    "tool.catch_up",
    "rest.memory.snapshot",
    "rest.consolidation",
    "rest.retrieval",
    "rest.memory.add_knowledge",
    "maintenance.",
)


def new_request_id() -> str:
    return uuid.uuid4().hex


def is_long_method(method: str) -> bool:
    return method == "rest.memory.snapshot_restore" or method.startswith(
        LONG_METHOD_PREFIXES
    )


def is_heavy_method(method: str) -> bool:
    return method.startswith(HEAVY_METHOD_PREFIXES)


@dataclass(frozen=True)
class RpcRequest:
    request_id: str
    trace_id: str
    tenant: Any
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    deadline_ms: int | None = None

    def to_frame(self) -> dict[str, Any]:
        from agent_gateway.core.tenant import TenantContext

        tenant = self.tenant
        if not isinstance(tenant, TenantContext):
            raise IpcError(IPC_TENANT_INVALID, "tenant must be TenantContext")
        frame: dict[str, Any] = {
            "type": FRAME_REQUEST,
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "tenant": tenant_to_dict(tenant),
            "method": self.method,
            "params": self.params,
        }
        if self.deadline_ms is not None:
            frame["deadline_ms"] = int(self.deadline_ms)
        return frame


@dataclass(frozen=True)
class RpcProgress:
    request_id: str
    value: int
    total: int
    message: str = ""

    def to_frame(self) -> dict[str, Any]:
        return {
            "type": FRAME_PROGRESS,
            "request_id": self.request_id,
            "value": int(self.value),
            "total": int(self.total),
            "message": self.message,
        }


@dataclass(frozen=True)
class RpcResponse:
    request_id: str
    result: Any
    trace_id: str = ""

    def to_frame(self) -> dict[str, Any]:
        frame: dict[str, Any] = {
            "type": FRAME_RESPONSE,
            "request_id": self.request_id,
            "result": self.result,
        }
        if self.trace_id:
            frame["trace_id"] = self.trace_id
        return frame


def tenant_to_dict(tenant: Any) -> dict[str, str]:
    return {
        "tenant_id": str(tenant.tenant_id),
        "user_id": str(tenant.user_id),
        "root": str(tenant.root),
    }


def tenant_from_payload(payload: object) -> Any:
    from agent_gateway.core.tenant import TenantContext, TenantError, validate_tenant_id

    if not isinstance(payload, Mapping):
        raise IpcError(IPC_TENANT_INVALID, "tenant envelope is required")
    user_id = payload.get("user_id", "")
    root = payload.get("root")
    if not isinstance(user_id, str) or not isinstance(root, str):
        raise IpcError(IPC_TENANT_INVALID, "tenant fields must be strings")
    try:
        tenant_id = validate_tenant_id(payload.get("tenant_id"))
        return TenantContext(tenant_id=tenant_id, user_id=user_id, root=root)
    except TenantError as exc:
        raise IpcError(IPC_TENANT_INVALID, str(exc)) from exc


def encode_frame(frame: Mapping[str, Any]) -> bytes:
    try:
        data = json.dumps(frame, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise IpcError(IPC_PROTOCOL_ERROR, f"frame is not JSON: {exc}") from exc
    if len(data) > MAX_FRAME_BYTES:
        raise IpcError(
            IPC_PAYLOAD_TOO_LARGE,
            f"frame of {len(data)} bytes exceeds {MAX_FRAME_BYTES}",
        )
    return data


def decode_frame(data: bytes) -> dict[str, Any]:
    if len(data) > MAX_FRAME_BYTES:
        raise IpcError(
            IPC_PAYLOAD_TOO_LARGE,
            f"frame of {len(data)} bytes exceeds {MAX_FRAME_BYTES}",
        )
    try:
        parsed: object = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise IpcError(IPC_PROTOCOL_ERROR, f"invalid JSON frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise IpcError(IPC_PROTOCOL_ERROR, "frame must be a JSON object")
    return {str(key): value for key, value in parsed.items()}


def parse_request(frame: Mapping[str, Any]) -> RpcRequest:
    if frame.get("type") != FRAME_REQUEST:
        raise IpcError(IPC_PROTOCOL_ERROR, "expected request frame")
    request_id = frame.get("request_id")
    trace_id = frame.get("trace_id")
    method = frame.get("method")
    params = frame.get("params", {})
    if not isinstance(request_id, str) or not request_id:
        raise IpcError(IPC_PROTOCOL_ERROR, "request_id is required")
    if not isinstance(trace_id, str):
        raise IpcError(IPC_PROTOCOL_ERROR, "trace_id is required")
    if not isinstance(method, str) or not method:
        raise IpcError(IPC_PROTOCOL_ERROR, "method is required")
    if not isinstance(params, Mapping):
        raise IpcError(IPC_PROTOCOL_ERROR, "params must be an object")
    deadline = frame.get("deadline_ms")
    deadline_ms: int | None = None
    if deadline is not None:
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            raise IpcError(IPC_PROTOCOL_ERROR, "deadline_ms must be a number")
        deadline_ms = int(deadline)
    tenant = tenant_from_payload(frame.get("tenant"))
    return RpcRequest(
        request_id=request_id,
        trace_id=trace_id,
        tenant=tenant,
        method=method,
        params=dict(params),
        deadline_ms=deadline_ms,
    )


def error_frame(request_id: str, error: IpcError) -> dict[str, Any]:
    return {
        "type": FRAME_ERROR,
        "request_id": request_id,
        "error": error.to_payload(),
    }
