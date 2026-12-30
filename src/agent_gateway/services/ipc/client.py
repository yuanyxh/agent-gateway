"""Internal IPC client with UDS multiplexing and HTTP loopback streaming."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

from agent_gateway.core import trace_context
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.principal import Principal, ScopeRef
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.errors import (
    IPC_PAYLOAD_TOO_LARGE,
    IPC_PROTOCOL_ERROR,
    IPC_TENANT_INVALID,
    IPC_TIMEOUT,
    IPC_WORKER_UNAVAILABLE,
    IpcError,
)
from agent_gateway.services.ipc.protocol import (
    CONNECT_TIMEOUT_S,
    DEFAULT_TIMEOUT_S,
    FRAME_CANCEL,
    FRAME_ERROR,
    FRAME_PROGRESS,
    FRAME_RESPONSE,
    RpcProgress,
    RpcRequest,
    RpcResponse,
    decode_frame,
    new_request_id,
)
from agent_gateway.services.ipc.transport import (
    connect_endpoint,
    parse_ndjson_line,
    write_frame,
)

logger = setup_logging("server")

ProgressCallback = Callable[[int, int, str], Awaitable[None] | None]


def _identity_for(
    context: TenantContext,
) -> tuple[TenantContext, Principal, ScopeRef]:
    from agent_gateway.core.scope import current_principal, current_scope_ref

    normalized = context
    if not context.user_id and context.tenant_id == "local":
        normalized = TenantContext(context.tenant_id, "local", context.root)
    principal = current_principal()
    scope = current_scope_ref()
    if (
        principal is not None
        and principal.tenant_id == normalized.tenant_id
        and principal.user_id == normalized.user_id
    ):
        if scope is None or scope.scope_id not in principal.readable_scope_ids:
            scope = ScopeRef(
                normalized.tenant_id, principal.active_scope_id, principal.user_id
            )
        return normalized, principal, scope
    if normalized.tenant_id != "local" and not normalized.user_id:
        raise IpcError(IPC_TENANT_INVALID, "request identity is missing")
    principal = Principal.local(normalized.tenant_id, normalized.user_id)
    scope = ScopeRef(
        normalized.tenant_id, principal.active_scope_id, normalized.user_id
    )
    return normalized, principal, scope


class IpcClient:
    """Client for one worker socket or HTTP loopback endpoint."""

    def __init__(
        self,
        *,
        socket_path: str | None = None,
        http_url: str | None = None,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        default_timeout_s: float = DEFAULT_TIMEOUT_S,
        context: TenantContext | None = None,
        role: str = "",
    ) -> None:
        if not socket_path and not http_url:
            raise ValueError("socket_path or http_url is required")
        self.socket_path = socket_path
        self.context = context
        self.role = role
        self.http_url = http_url.rstrip("/") if http_url else None
        self.connect_timeout_s = connect_timeout_s
        self.default_timeout_s = default_timeout_s
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._progress: dict[str, ProgressCallback] = {}

    async def _ensure_connection(self) -> asyncio.StreamWriter:
        if (
            self._writer is not None
            and not self._writer.is_closing()
            and self._reader_task is not None
            and not self._reader_task.done()
        ):
            return self._writer
        async with self._connect_lock:
            if (
                self._writer is not None
                and not self._writer.is_closing()
                and self._reader_task is not None
                and not self._reader_task.done()
            ):
                return self._writer
            if not self.socket_path:
                raise IpcError(IPC_WORKER_UNAVAILABLE, "no socket configured")
            try:
                reader, writer = await asyncio.wait_for(
                    connect_endpoint(
                        self.socket_path, context=self.context, role=self.role
                    ),
                    self.connect_timeout_s,
                )
            except (OSError, asyncio.TimeoutError) as exc:
                raise IpcError(
                    IPC_WORKER_UNAVAILABLE, f"worker unavailable: {exc}"
                ) from exc
            self._reader = reader
            self._writer = writer
            self._reader_task = asyncio.create_task(self._read_loop(reader, writer))
            return writer

    async def _read_loop(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                try:
                    header = await reader.readexactly(4)
                except asyncio.IncompleteReadError:
                    break
                except Exception:
                    break
                length = int.from_bytes(header, "big")
                if length <= 0 or length > 8 * 1024 * 1024:
                    self._fail_pending(
                        IpcError(
                            IPC_PAYLOAD_TOO_LARGE,
                            f"frame length {length} out of range",
                        )
                    )
                    break
                try:
                    raw = await reader.readexactly(length)
                except asyncio.IncompleteReadError:
                    break
                try:
                    frame = decode_frame(raw)
                except IpcError:
                    continue
                await self._route_frame(frame)
        finally:
            current = self._writer is writer
            if current:
                self._fail_pending(
                    IpcError(IPC_WORKER_UNAVAILABLE, "worker disconnected")
                )
                self._writer = None
                self._reader = None
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def _fail_pending(self, error: IpcError) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
        for queue in list(self._queues.values()):
            queue.put_nowait({"type": FRAME_ERROR, "error": error.to_payload()})
        self._queues.clear()

    async def _route_frame(self, frame: dict[str, Any]) -> None:
        request_id = str(frame.get("request_id") or "")
        kind = frame.get("type")
        if kind == FRAME_PROGRESS:
            queue = self._queues.get(request_id)
            if queue is not None:
                queue.put_nowait(frame)
            callback = self._progress.get(request_id)
            if callback is not None:
                try:
                    result = callback(
                        int(frame.get("value") or 0),
                        int(frame.get("total") or 0),
                        str(frame.get("message") or ""),
                    )
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    pass
            return
        if kind in (FRAME_RESPONSE, FRAME_ERROR):
            queue = self._queues.get(request_id)
            if queue is not None:
                queue.put_nowait(frame)
                return
            future = self._pending.pop(request_id, None)
            self._progress.pop(request_id, None)
            if future is None or future.done():
                return
            if kind == FRAME_ERROR:
                raw_error = frame.get("error")
                payload = raw_error if isinstance(raw_error, Mapping) else {}
                future.set_exception(IpcError.from_payload(payload))
            else:
                future.set_result(frame.get("result"))

    async def _send_frame(self, frame: Mapping[str, Any]) -> None:
        writer = await self._ensure_connection()
        async with self._write_lock:
            try:
                await write_frame(writer, frame)
            except IpcError:
                raise
            except Exception as exc:
                raise IpcError(IPC_WORKER_UNAVAILABLE, f"send failed: {exc}") from exc

    def _trace_id(self, trace_id: str | None) -> str:
        if trace_id:
            return trace_id
        try:
            current = trace_context.current()
            if current:
                return current
        except Exception:
            pass
        try:
            return trace_context.new_id()
        except Exception:
            return new_request_id()

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
        *,
        trace_id: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> Any:
        timeout = self.default_timeout_s if timeout_s is None else float(timeout_s)
        if self.http_url:
            return await self._http_call(
                method, params, context, timeout, trace_id, on_progress
            )
        request_id = new_request_id()
        identity_context, principal, scope = _identity_for(context)
        request = RpcRequest(
            request_id=request_id,
            trace_id=self._trace_id(trace_id),
            tenant=identity_context,
            method=method,
            params=dict(params),
            deadline_ms=int((time.time() + timeout) * 1000),
            principal=principal,
            scope=scope,
        )
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        if on_progress is not None:
            self._progress[request_id] = on_progress
        try:
            await self._send_frame(request.to_frame())
            result: Any = await asyncio.wait_for(future, timeout=timeout)
            return result
        except asyncio.TimeoutError as exc:
            await self._send_cancel(request_id)
            raise IpcError(IPC_TIMEOUT, f"ipc request timed out: {method}") from exc
        except asyncio.CancelledError:
            await self._send_cancel(request_id)
            raise
        finally:
            self._pending.pop(request_id, None)
            self._progress.pop(request_id, None)

    async def _send_cancel(self, request_id: str) -> None:
        if self._writer is None or self._writer.is_closing():
            return
        try:
            await asyncio.wait_for(
                self._send_frame({"type": FRAME_CANCEL, "request_id": request_id}),
                timeout=0.1,
            )
        except Exception:
            pass

    async def cancel(self, request_id: str) -> None:
        if self.http_url:
            await self._http_cancel(request_id)
            return
        await self._send_cancel(request_id)

    async def stream(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
        *,
        trace_id: str | None = None,
    ) -> AsyncIterator[RpcProgress | RpcResponse]:
        timeout = self.default_timeout_s if timeout_s is None else float(timeout_s)
        if self.http_url:
            async for item in self._http_stream(
                method, params, context, timeout, trace_id
            ):
                yield item
            return
        request_id = new_request_id()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        identity_context, principal, scope = _identity_for(context)
        request = RpcRequest(
            request_id=request_id,
            trace_id=self._trace_id(trace_id),
            tenant=identity_context,
            method=method,
            params=dict(params),
            deadline_ms=int((time.time() + timeout) * 1000),
            principal=principal,
            scope=scope,
        )
        self._queues[request_id] = queue
        try:
            await self._send_frame(request.to_frame())
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await self._send_cancel(request_id)
                    raise IpcError(IPC_TIMEOUT, f"ipc stream timed out: {method}")
                frame = await asyncio.wait_for(queue.get(), timeout=remaining)
                kind = frame.get("type")
                if kind == FRAME_PROGRESS:
                    yield RpcProgress(
                        request_id=request_id,
                        value=int(frame.get("value") or 0),
                        total=int(frame.get("total") or 0),
                        message=str(frame.get("message") or ""),
                    )
                elif kind == FRAME_ERROR:
                    raw_error = frame.get("error")
                    payload = raw_error if isinstance(raw_error, Mapping) else {}
                    raise IpcError.from_payload(payload)
                elif kind == FRAME_RESPONSE:
                    yield RpcResponse(
                        request_id=request_id,
                        result=frame.get("result"),
                        trace_id=str(frame.get("trace_id") or ""),
                    )
                    return
        finally:
            self._queues.pop(request_id, None)

    async def close(self) -> None:
        for request_id in list(self._pending):
            await self._send_cancel(request_id)
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
            self._reader_task = None
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
        self._reader = None
        self._fail_pending(IpcError(IPC_WORKER_UNAVAILABLE, "client closed"))

    async def _http_call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout: float,
        trace_id: str | None,
        on_progress: ProgressCallback | None,
    ) -> Any:
        request_id = new_request_id()
        identity_context, principal, scope = _identity_for(context)
        request = RpcRequest(
            request_id=request_id,
            trace_id=self._trace_id(trace_id),
            tenant=identity_context,
            method=method,
            params=dict(params),
            deadline_ms=int((time.time() + timeout) * 1000),
            principal=principal,
            scope=scope,
        )
        result: Any = None
        found = False
        async for frame in self._http_frames(request.to_frame(), request_id, timeout):
            kind = frame.get("type")
            if kind == FRAME_PROGRESS:
                if on_progress is not None:
                    value = on_progress(
                        int(frame.get("value") or 0),
                        int(frame.get("total") or 0),
                        str(frame.get("message") or ""),
                    )
                    if asyncio.iscoroutine(value):
                        await value
            elif kind == FRAME_ERROR:
                raw_error = frame.get("error")
                payload = raw_error if isinstance(raw_error, Mapping) else {}
                raise IpcError.from_payload(payload)
            elif kind == FRAME_RESPONSE:
                result = frame.get("result")
                found = True
        if not found:
            raise IpcError(IPC_WORKER_UNAVAILABLE, "http worker closed stream")
        return result

    async def _http_stream(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout: float,
        trace_id: str | None,
    ) -> AsyncIterator[RpcProgress | RpcResponse]:
        request_id = new_request_id()
        identity_context, principal, scope = _identity_for(context)
        request = RpcRequest(
            request_id=request_id,
            trace_id=self._trace_id(trace_id),
            tenant=identity_context,
            method=method,
            params=dict(params),
            deadline_ms=int((time.time() + timeout) * 1000),
            principal=principal,
            scope=scope,
        )
        async for frame in self._http_frames(request.to_frame(), request_id, timeout):
            kind = frame.get("type")
            if kind == FRAME_PROGRESS:
                yield RpcProgress(
                    request_id=request_id,
                    value=int(frame.get("value") or 0),
                    total=int(frame.get("total") or 0),
                    message=str(frame.get("message") or ""),
                )
            elif kind == FRAME_ERROR:
                raw_error = frame.get("error")
                payload = raw_error if isinstance(raw_error, Mapping) else {}
                raise IpcError.from_payload(payload)
            elif kind == FRAME_RESPONSE:
                yield RpcResponse(
                    request_id=request_id,
                    result=frame.get("result"),
                    trace_id=str(frame.get("trace_id") or ""),
                )
                return

    async def _http_frames(
        self, frame: Mapping[str, Any], request_id: str, timeout: float
    ) -> AsyncIterator[dict[str, Any]]:
        import aiohttp

        url = f"{self.http_url}/rpc"
        try:
            client_timeout = aiohttp.ClientTimeout(
                total=timeout, connect=self.connect_timeout_s
            )
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.post(url, json=frame) as response:
                    if response.status >= 500:
                        raise IpcError(
                            IPC_WORKER_UNAVAILABLE,
                            f"http worker status {response.status}",
                        )
                    if response.status >= 400:
                        body = await response.json(content_type=None)
                        raw_error = (
                            body.get("error")
                            if isinstance(body, dict)
                            and isinstance(body.get("error"), Mapping)
                            else {}
                        )
                        payload: Mapping[str, Any] = (
                            raw_error if isinstance(raw_error, Mapping) else {}
                        )
                        raise IpcError.from_payload(payload)
                    async for raw_line in response.content:
                        line = raw_line.strip()
                        if not line:
                            continue
                        yield parse_ndjson_line(line)
        except IpcError:
            raise
        except asyncio.TimeoutError as exc:
            await self._http_cancel(request_id)
            raise IpcError(IPC_TIMEOUT, "http ipc request timed out") from exc
        except asyncio.CancelledError:
            await asyncio.shield(self._http_cancel(request_id))
            raise
        except aiohttp.ClientConnectorError as exc:
            raise IpcError(
                IPC_WORKER_UNAVAILABLE, f"worker unavailable: {exc}"
            ) from exc
        except aiohttp.ClientError as exc:
            raise IpcError(IPC_PROTOCOL_ERROR, f"http ipc error: {exc}") from exc

    async def _http_cancel(self, request_id: str) -> None:
        import aiohttp

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.connect_timeout_s)
            ) as session:
                async with session.post(
                    f"{self.http_url}/cancel", json={"request_id": request_id}
                ):
                    return
        except Exception:
            return
