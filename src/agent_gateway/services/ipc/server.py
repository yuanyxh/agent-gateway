"""Internal IPC server: UDS framing, HTTP loopback app, budgets and cancellation."""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from agent_gateway.core import trace_context
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.platform import private_dir
from agent_gateway.core.principal import Principal, ScopeError, ScopeRef
from agent_gateway.core.scope import (
    bind_identity,
    readable_scopes,
    resolve_scope,
    scope_filter_for,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.ipc.errors import (
    IPC_CANCELLED,
    IPC_INTERNAL,
    IPC_OVERLOADED,
    IPC_PROTOCOL_ERROR,
    IPC_TENANT_INVALID,
    IPC_TIMEOUT,
    IpcError,
)
from agent_gateway.services.ipc.protocol import (
    DEFAULT_RETRY_AFTER_MS,
    FRAME_CANCEL,
    FRAME_REQUEST,
    HEALTH_LIGHT_CONCURRENCY,
    LIGHT_METHODS,
    MAX_CONCURRENCY,
    MAX_HEAVY_PER_TENANT,
    MAX_QUEUE,
    RpcProgress,
    RpcRequest,
    RpcResponse,
    error_frame,
    is_heavy_method,
    parse_request,
)
from agent_gateway.services.ipc.transport import (
    probe_endpoint,
    read_frame,
    start_listener,
    stop_listener,
    write_frame,
)

logger = setup_logging("server")

ProgressCallback = Callable[[int, int, str], Awaitable[None] | None]
MethodHandler = Callable[
    [TenantContext, dict[str, Any], ProgressCallback], Awaitable[Any] | Any
]


def _scope_connection(tenant: TenantContext) -> Any:
    import sqlite3
    from pathlib import Path

    from agent_gateway.core import storage

    path = Path(tenant.root) / storage.MEMORY_GRAPH_DB
    if not path.is_file():
        return None
    return sqlite3.connect(str(path))


def _close_scope_connection(connection: Any) -> None:
    if connection is not None:
        try:
            connection.close()
        except Exception:
            pass


@dataclass(frozen=True)
class RegisteredHandler:
    method: str
    handler: MethodHandler
    heavy: bool = False


class IpcDispatcher:
    """Method registry shared by UDS and HTTP loopback transports."""

    def __init__(self) -> None:
        self._handlers: dict[str, RegisteredHandler] = {}

    def register(
        self, method: str, handler: MethodHandler, *, heavy: bool | None = None
    ) -> None:
        if not method:
            raise ValueError("method is required")
        self._handlers[method] = RegisteredHandler(
            method=method,
            handler=handler,
            heavy=is_heavy_method(method) if heavy is None else bool(heavy),
        )

    def get(self, method: str) -> RegisteredHandler | None:
        return self._handlers.get(method)

    def method_names(self) -> list[str]:
        return sorted(self._handlers)

    async def dispatch(
        self,
        method: str,
        context: TenantContext,
        params: dict[str, Any],
        progress: ProgressCallback,
    ) -> Any:
        registered = self._handlers.get(method)
        if registered is None:
            raise IpcError(IPC_PROTOCOL_ERROR, f"unknown method: {method}")
        result = registered.handler(context, params, progress)
        if inspect.isawaitable(result):
            return await result
        return result


class _Budget:
    def __init__(
        self,
        max_concurrency: int,
        heavy_per_tenant: int,
        queue_limit: int,
    ) -> None:
        self.max_concurrency = max_concurrency
        self.heavy_per_tenant = heavy_per_tenant
        self.queue_limit = queue_limit
        self._sem = asyncio.Semaphore(max_concurrency)
        self._heavy: dict[str, asyncio.Semaphore] = {}
        self._waiting = 0
        self._active = 0

    def _heavy_sem(self, tenant_id: str) -> asyncio.Semaphore:
        sem = self._heavy.get(tenant_id)
        if sem is None:
            sem = asyncio.Semaphore(self.heavy_per_tenant)
            self._heavy[tenant_id] = sem
        return sem

    async def acquire(self, tenant_id: str, heavy: bool) -> None:
        if self._waiting >= self.queue_limit:
            raise IpcError(
                IPC_OVERLOADED,
                "ipc queue is full",
                retry_after_ms=DEFAULT_RETRY_AFTER_MS,
            )
        if heavy and self._heavy_sem(tenant_id).locked():
            raise IpcError(
                IPC_OVERLOADED,
                "tenant heavy task limit reached",
                retry_after_ms=DEFAULT_RETRY_AFTER_MS,
            )
        self._waiting += 1
        heavy_acquired = False
        try:
            if heavy:
                await self._heavy_sem(tenant_id).acquire()
                heavy_acquired = True
            await self._sem.acquire()
        except BaseException:
            if heavy_acquired:
                self._heavy_sem(tenant_id).release()
            raise
        finally:
            self._waiting -= 1
        self._active += 1

    def release(self, tenant_id: str, heavy: bool) -> None:
        self._active = max(0, self._active - 1)
        self._sem.release()
        if heavy:
            self._heavy_sem(tenant_id).release()

    def snapshot(self) -> dict[str, int]:
        return {"active": self._active, "waiting": self._waiting}


class _Connection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self._lock = asyncio.Lock()
        self.tasks: set[asyncio.Task[Any]] = set()

    async def send(self, frame: Mapping[str, Any]) -> None:
        async with self._lock:
            if self.writer.is_closing():
                return
            await write_frame(self.writer, frame)

    async def close(self) -> None:
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


class IpcServer:
    """Serves registered methods over a tenant-scoped Unix socket and optional HTTP."""

    def __init__(
        self,
        dispatcher: IpcDispatcher,
        *,
        socket_path: str | None = None,
        contexts: Iterable[TenantContext] | None = None,
        max_concurrency: int = MAX_CONCURRENCY,
        heavy_per_tenant: int = MAX_HEAVY_PER_TENANT,
        queue_limit: int = MAX_QUEUE,
        service_name: str = "ipc",
        context: TenantContext | None = None,
        role: str = "",
    ) -> None:
        self.dispatcher = dispatcher
        self.socket_path = socket_path
        self.context = context
        self.role = role
        self.service_name = service_name
        self._allowed: dict[str, TenantContext] | None = (
            {context.tenant_id: context for context in contexts}
            if contexts is not None
            else None
        )
        self._budget = _Budget(max_concurrency, heavy_per_tenant, queue_limit)
        self._light_budget = _Budget(
            HEALTH_LIGHT_CONCURRENCY,
            HEALTH_LIGHT_CONCURRENCY,
            queue_limit,
        )
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[_Connection] = set()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._tasks_by_request: dict[str, asyncio.Task[Any]] = {}
        self._stopping = False
        self._stop_event = asyncio.Event()
        self._http_site: Any = None
        self.started = False

    def _validate_tenant(
        self,
        context: TenantContext | RpcRequest,
        principal: Principal | None = None,
        scope: ScopeRef | None = None,
    ) -> None:
        if isinstance(context, RpcRequest):
            request = context
            tenant = request.tenant
            principal = request.principal
            scope = request.scope
        else:
            tenant = context
        if not isinstance(tenant, TenantContext):
            raise IpcError(IPC_TENANT_INVALID, "tenant envelope is required")
        if not tenant.user_id or not tenant.user_id.strip():
            raise IpcError(IPC_TENANT_INVALID, "user_id is required")
        if principal is None or scope is None:
            raise IpcError(IPC_TENANT_INVALID, "principal and scope are required")
        if principal.tenant_id != tenant.tenant_id:
            raise IpcError(IPC_TENANT_INVALID, "principal tenant mismatch")
        if principal.user_id != tenant.user_id:
            raise IpcError(IPC_TENANT_INVALID, "principal user mismatch")
        if scope.tenant_id != tenant.tenant_id:
            raise IpcError(IPC_TENANT_INVALID, "scope tenant mismatch")
        if scope.user_id and scope.user_id != tenant.user_id:
            raise IpcError(IPC_TENANT_INVALID, "scope user mismatch")
        connection = _scope_connection(tenant)
        try:
            readable = readable_scopes(principal, connection)
        finally:
            _close_scope_connection(connection)
        if scope.scope_id not in readable:
            raise IpcError(IPC_TENANT_INVALID, "scope is not readable")
        if self._allowed is None:
            return
        expected = self._allowed.get(tenant.tenant_id)
        if expected is None:
            raise IpcError(IPC_TENANT_INVALID, "unknown tenant")
        if expected.root != tenant.root:
            raise IpcError(IPC_TENANT_INVALID, "tenant root mismatch")

    def _remaining_timeout(self, deadline_ms: int | None) -> float | None:
        if deadline_ms is None:
            return None
        now = time.time() * 1000.0
        if deadline_ms > 10**11:
            remaining_ms = deadline_ms - now
        else:
            remaining_ms = float(deadline_ms)
        if remaining_ms <= 0:
            return 0.0
        return remaining_ms / 1000.0

    async def _process_request(
        self, request: RpcRequest, send: Callable[[Mapping[str, Any]], Awaitable[None]]
    ) -> None:
        registered = self.dispatcher.get(request.method)
        if registered is None:
            await send(
                error_frame(
                    request.request_id,
                    IpcError(IPC_PROTOCOL_ERROR, f"unknown method: {request.method}"),
                )
            )
            return
        budget = self._light_budget if request.method in LIGHT_METHODS else self._budget
        try:
            await budget.acquire(request.tenant.tenant_id, registered.heavy)
        except IpcError as exc:
            await send(error_frame(request.request_id, exc))
            return
        try:
            self._validate_tenant(request.tenant, request.principal, request.scope)
        except IpcError as exc:
            budget.release(request.tenant.tenant_id, registered.heavy)
            await send(error_frame(request.request_id, exc))
            return
        except BaseException:
            budget.release(request.tenant.tenant_id, registered.heavy)
            raise
        cancelled = False

        async def on_progress(value: int, total: int, message: str) -> None:
            if cancelled:
                return
            await send(
                RpcProgress(request.request_id, value, total, message).to_frame()
            )

        try:
            timeout = self._remaining_timeout(request.deadline_ms)
            if timeout is not None and timeout <= 0:
                await send(
                    error_frame(
                        request.request_id,
                        IpcError(IPC_TIMEOUT, "deadline already exceeded"),
                    )
                )
                return
            coro = self.dispatcher.dispatch(
                request.method, request.tenant, request.params, on_progress
            )
            principal = request.principal
            assert principal is not None
            connection = _scope_connection(request.tenant)
            scope_error: str | None = None
            scope_filter = None
            scope_ref = None
            try:
                requested = request.scope.scope_id if request.scope else None
                scope_filter = scope_filter_for(
                    principal,
                    "authorized",
                    connection,
                    active_scope_id=requested,
                )
                scope_ref = (
                    resolve_scope(principal, request.scope.scope_id, connection)
                    if request.scope
                    else None
                )
            except ScopeError as exc:
                scope_error = str(exc) or "scope is not readable"
            except Exception as exc:
                logger.warning("[ipc] scope resolution failed: %s", type(exc).__name__)
                scope_error = "scope resolution failed"
            finally:
                _close_scope_connection(connection)
            if scope_error is not None or scope_filter is None:
                await send(
                    error_frame(
                        request.request_id,
                        IpcError(IPC_TENANT_INVALID, scope_error or "scope_invalid"),
                    )
                )
                return
            trace_token = (
                trace_context.bind(request.trace_id) if request.trace_id else None
            )
            try:
                with (
                    bind_tenant_context(request.tenant),
                    bind_identity(principal, scope_ref, scope_filter),
                ):
                    result = (
                        await asyncio.wait_for(coro, timeout=timeout)
                        if timeout is not None
                        else await coro
                    )
            finally:
                if trace_token is not None:
                    trace_context.reset(trace_token)
            await send(
                RpcResponse(
                    request.request_id, result, trace_id=request.trace_id
                ).to_frame()
            )
        except asyncio.CancelledError:
            cancelled = True
            await send(
                error_frame(
                    request.request_id, IpcError(IPC_CANCELLED, "request cancelled")
                )
            )
            raise
        except asyncio.TimeoutError:
            cancelled = True
            await send(
                error_frame(
                    request.request_id, IpcError(IPC_TIMEOUT, "request timed out")
                )
            )
        except IpcError as exc:
            await send(error_frame(request.request_id, exc))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[ipc] method failed method=%s code=%s", request.method, IPC_INTERNAL
            )
            await send(
                error_frame(
                    request.request_id,
                    IpcError(IPC_INTERNAL, f"{type(exc).__name__}: {exc}"),
                )
            )
        finally:
            budget.release(request.tenant.tenant_id, registered.heavy)

    async def _read_connection(self, conn: _Connection) -> None:
        while not self._stopping:
            try:
                frame = await read_frame(conn.reader)
            except EOFError:
                break
            except IpcError as exc:
                await conn.send(error_frame("", exc))
                break
            except Exception:
                break
            kind = frame.get("type")
            if kind == FRAME_REQUEST:
                request_id = str(frame.get("request_id") or "")
                try:
                    request = parse_request(frame)
                except IpcError as exc:
                    await conn.send(error_frame(request_id, exc))
                    continue
                task: asyncio.Task[Any] = asyncio.create_task(
                    self._process_request(request, conn.send)
                )
                self._tasks[request.request_id] = task
                self._tasks_by_request[request.request_id] = task
                conn.tasks.add(task)
                request_key = request.request_id

                def _cleanup(
                    finished: asyncio.Task[Any],
                    rid: str = request_key,
                    owner: _Connection = conn,
                ) -> None:
                    self._tasks.pop(rid, None)
                    self._tasks_by_request.pop(rid, None)
                    owner.tasks.discard(finished)

                task.add_done_callback(_cleanup)
            elif kind == FRAME_CANCEL:
                request_id = str(frame.get("request_id") or "")
                cancel_task = self._tasks_by_request.get(request_id)
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        conn = _Connection(reader, writer)
        self._connections.add(conn)
        try:
            await self._read_connection(conn)
        finally:
            tasks = list(conn.tasks)
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            conn.tasks.clear()
            self._connections.discard(conn)
            await conn.close()

    async def start(self) -> None:
        if self.started:
            return
        if self.socket_path is None:
            raise ValueError("socket_path is required")
        self._stopping = False
        if not self.socket_path.startswith("tcp:"):
            directory = os.path.dirname(os.path.abspath(self.socket_path))
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
                private_dir(directory)
            if os.path.exists(self.socket_path):
                probe = probe_endpoint(self.socket_path)
                try:
                    probe_reader, probe_writer = await asyncio.wait_for(probe, 0.5)
                except Exception:
                    try:
                        os.unlink(self.socket_path)
                    except OSError:
                        pass
                else:
                    probe_writer.close()
                    try:
                        await probe_writer.wait_closed()
                    except Exception:
                        pass
                    raise RuntimeError(f"ipc socket already in use: {self.socket_path}")
        self._server = await start_listener(
            self.socket_path,
            self._handle_connection,
            context=self.context,
            role=self.role,
        )
        self.started = True

    async def stop(self, *, cleanup_socket: bool = True) -> None:
        if not self.started:
            return
        self._stopping = True
        server = self._server
        self._server = None
        if server is not None:
            server.close()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._tasks_by_request.clear()
        connections = list(self._connections)
        for conn in connections:
            await conn.close()
        self._connections.clear()
        if cleanup_socket and self.socket_path and server is not None:
            await stop_listener(
                server,
                self.socket_path,
                context=self.context,
                role=self.role,
            )
        self._stop_event.set()
        self.started = False

    async def serve_forever(self) -> None:
        await self.start()
        await self._stop_event.wait()

    def snapshot(self) -> dict[str, Any]:
        return {
            "service": self.service_name,
            "started": self.started,
            "socket": self.socket_path,
            "methods": self.dispatcher.method_names(),
            "budget": self._budget.snapshot(),
        }

    async def dispatch_http_request(
        self, request: RpcRequest, send: Callable[[Mapping[str, Any]], Awaitable[None]]
    ) -> None:
        await self._process_request(request, send)


def create_http_app(server: IpcServer) -> Any:
    """HTTP loopback transport: POST /rpc streams NDJSON frames."""
    from aiohttp import web

    async def rpc(request: Any) -> Any:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                error_frame("", IpcError(IPC_PROTOCOL_ERROR, "invalid JSON body")),
                status=400,
            )
        if not isinstance(payload, dict):
            return web.json_response(
                error_frame("", IpcError(IPC_PROTOCOL_ERROR, "body must be object")),
                status=400,
            )
        try:
            envelope = parse_request({**payload, "type": FRAME_REQUEST})
        except IpcError as exc:
            return web.json_response(
                error_frame(str(payload.get("request_id") or ""), exc), status=400
            )
        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "application/x-ndjson"},
        )
        await response.prepare(request)
        from agent_gateway.services.ipc.transport import ndjson_line

        async def send(frame: Mapping[str, Any]) -> None:
            await response.write(ndjson_line(frame))

        request_id = envelope.request_id
        task: asyncio.Task[Any] = asyncio.create_task(
            server.dispatch_http_request(envelope, send)
        )
        server._tasks[request_id] = task
        server._tasks_by_request[request_id] = task
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            server._tasks.pop(request_id, None)
            server._tasks_by_request.pop(request_id, None)
        try:
            await response.write_eof()
        except Exception:
            pass
        return response

    async def cancel(request: Any) -> Any:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        request_id = (
            str(payload.get("request_id") or "") if isinstance(payload, dict) else ""
        )
        task = server._tasks_by_request.get(request_id)
        if task is not None and not task.done():
            task.cancel()
        return web.json_response({"ok": True})

    async def health(_request: Any) -> Any:
        return web.json_response({"status": "ok", "service": server.service_name})

    app = web.Application(client_max_size=8 * 1024 * 1024)
    app.router.add_post("/rpc", rpc)
    app.router.add_post("/cancel", cancel)
    app.router.add_get("/health", health)
    return app
