"""Stable internal IPC error codes and exception type."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent_gateway.core.conventions import (
    ERROR_INTERNAL,
    ERROR_IPC_CANCELLED,
    ERROR_IPC_OVERLOADED,
    ERROR_IPC_PAYLOAD_TOO_LARGE,
    ERROR_IPC_PROTOCOL_ERROR,
    ERROR_IPC_TENANT_INVALID,
    ERROR_IPC_TIMEOUT,
    ERROR_IPC_WORKER_UNAVAILABLE,
)

IPC_TIMEOUT = ERROR_IPC_TIMEOUT
IPC_CANCELLED = ERROR_IPC_CANCELLED
IPC_PAYLOAD_TOO_LARGE = ERROR_IPC_PAYLOAD_TOO_LARGE
IPC_OVERLOADED = ERROR_IPC_OVERLOADED
IPC_WORKER_UNAVAILABLE = ERROR_IPC_WORKER_UNAVAILABLE
IPC_TENANT_INVALID = ERROR_IPC_TENANT_INVALID
IPC_PROTOCOL_ERROR = ERROR_IPC_PROTOCOL_ERROR
IPC_INTERNAL = ERROR_INTERNAL

IPC_ERROR_CODES = (
    IPC_TIMEOUT,
    IPC_CANCELLED,
    IPC_PAYLOAD_TOO_LARGE,
    IPC_OVERLOADED,
    IPC_WORKER_UNAVAILABLE,
    IPC_TENANT_INVALID,
    IPC_PROTOCOL_ERROR,
)


class IpcError(RuntimeError):
    """Error frame payload carried across the internal IPC boundary."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        retry_after_ms: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retry_after_ms = retry_after_ms
        self.details = dict(details or {})

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.retry_after_ms is not None:
            payload["retry_after_ms"] = int(self.retry_after_ms)
        if self.details:
            payload["details"] = self.details
        return payload

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> IpcError:
        code = str(payload.get("code") or IPC_PROTOCOL_ERROR)
        message = str(payload.get("message") or code)
        retry_raw = payload.get("retry_after_ms")
        retry = int(retry_raw) if isinstance(retry_raw, (int, float)) else None
        raw_details = payload.get("details")
        details = raw_details if isinstance(raw_details, Mapping) else None
        return cls(code, message, retry_after_ms=retry, details=details)
