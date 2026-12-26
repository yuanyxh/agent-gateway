"""memory-worker process entry: tenant runtimes served over internal IPC."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from typing import Any

from agent_gateway.core import daemon, storage
from agent_gateway.core.conventions import HEALTH_STATUS_OK, PACKAGE_NAME
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import (
    TenantContext,
    TenantError,
    load_tenant_contexts_strict,
    tenant_from_env,
)
from agent_gateway.services.ipc.server import IpcDispatcher, IpcServer
from agent_gateway.services.ipc.transport import (
    ROLE_MEMORY_WORKER,
    ensure_run_dir,
    socket_path,
)
from agent_gateway.services.memory.worker_rpc import register_memory_methods

logger = setup_logging("server")

VERSION = PACKAGE_NAME
SERVICE_NAME = ROLE_MEMORY_WORKER


class WorkerLockError(RuntimeError):
    code = "storage_locked"
    error_code = "storage_locked"


@dataclass
class _TenantState:
    context: TenantContext
    socket_path: str
    runtime: Any
    service: Any
    refresh_runtime: Any
    lock_handle: Any = None
    lock_path: str = ""
    server: IpcServer | None = None


class _TenantLock:
    META_SUFFIX = ".lock"

    def __init__(self, context: TenantContext) -> None:
        self.path = context.path(
            storage.RUN_DIR, f"{ROLE_MEMORY_WORKER}{self.META_SUFFIX}"
        )
        self._handle: Any = None

    def acquire(self) -> None:
        import fcntl

        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise WorkerLockError(
                f"memory-worker already active for tenant at {self.path}"
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"pid": os.getpid(), "started_at": time.time()}))
        handle.flush()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._handle = handle

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            import fcntl

            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._handle.close()
        except Exception:
            pass
        self._handle = None
        try:
            os.unlink(self.path)
        except OSError:
            pass


class MemoryWorker:
    """Starts one runtime/service per configured tenant and serves IPC sockets."""

    def __init__(
        self,
        contexts: list[TenantContext],
        *,
        socket_paths: dict[str, str] | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        if not contexts:
            raise ValueError("at least one tenant context is required")
        self.contexts = list(contexts)
        self._socket_paths = socket_paths or {}
        self._stop_event = stop_event or asyncio.Event()
        self.dispatcher = IpcDispatcher()
        self.tenants: dict[str, _TenantState] = {}
        self.started = False
        self._locks: dict[str, _TenantLock] = {}

    def _state_for(self, context: TenantContext) -> _TenantState:
        state = self.tenants.get(context.tenant_id)
        if state is None or state.context.root != context.root:
            raise TenantError("tenant is not configured on this worker")
        return state

    def lookup(self, context: TenantContext) -> Any:
        return self._state_for(context).service

    @staticmethod
    def _runtime_status(state: _TenantState) -> dict[str, Any]:
        status = state.runtime.status()
        return {
            "tenant_id": status.get("tenant_id", state.context.tenant_id),
            "started": bool(status.get("started")),
            "cold_ready": bool(status.get("cold_ready")),
            "hot_ready": bool(status.get("hot_ready")),
            "qdrant_mode": str(status.get("qdrant_mode") or ""),
            "last_error": str(status.get("last_error") or ""),
        }

    def health(self, context: TenantContext) -> dict[str, Any]:
        state = self._state_for(context)
        runtime_status = self._runtime_status(state)
        ready = bool(self.started and state.runtime.started)
        return {
            "status": HEALTH_STATUS_OK if ready else "degraded",
            "service": SERVICE_NAME,
            "version": VERSION,
            "ready": ready,
            "components": {
                SERVICE_NAME: {
                    "status": HEALTH_STATUS_OK if ready else "degraded",
                    "pid": os.getpid(),
                    "runtime": runtime_status,
                }
            },
        }

    def status(self, context: TenantContext) -> dict[str, Any]:
        state = self._state_for(context)
        try:
            runtime_status = self._runtime_status(state)
        except Exception as exc:  # noqa: BLE001
            runtime_status = {"error_code": type(exc).__name__}
        server = state.server.snapshot() if state.server is not None else {}
        server = {key: value for key, value in server.items() if key != "socket"}
        from agent_gateway.services.memory.sync_store import (
            SyncStore,
            readonly_queue_stats,
        )

        queue = readonly_queue_stats(str(SyncStore(context).path))
        queue["quarantine"] = queue.get("quarantined", 0)
        return {
            "service": SERVICE_NAME,
            "version": VERSION,
            "pid": os.getpid(),
            "ready": bool(self.started and state.runtime.started),
            "tenant_id": context.tenant_id,
            "runtime": runtime_status,
            "queue": queue,
            "ipc": server,
        }

    async def start(self) -> None:
        os.environ.setdefault("POSTHOG_DISABLED", "1")
        os.environ.setdefault("MEM0_TELEMETRY", "False")
        from agent_gateway.services.memory.anchor_summary_refresh import (
            AnchorSummaryRefreshRuntime,
        )
        from agent_gateway.services.memory.runtime import MemoryRuntime
        from agent_gateway.services.memory.service import MemoryService

        try:
            for context in self.contexts:
                lock = _TenantLock(context)
                lock.acquire()
                self._locks[context.tenant_id] = lock
                await asyncio.to_thread(ensure_run_dir, context)
                layout = StorageLayout.from_config(context)
                runtime = MemoryRuntime(layout, context)
                runtime.start()
                refresh = AnchorSummaryRefreshRuntime(context=context)
                await refresh.start()
                service = MemoryService(context, runtime, refresh)
                path = self._socket_paths.get(context.tenant_id) or socket_path(
                    context, ROLE_MEMORY_WORKER
                )
                state = _TenantState(
                    context=context,
                    socket_path=path,
                    runtime=runtime,
                    service=service,
                    refresh_runtime=refresh,
                    lock_handle=lock,
                    lock_path=lock.path,
                )
                self.tenants[context.tenant_id] = state
            register_memory_methods(
                self.dispatcher, self.lookup, self.health, self.status
            )
            for state in self.tenants.values():
                server = IpcServer(
                    self.dispatcher,
                    socket_path=state.socket_path,
                    contexts=[state.context],
                    service_name=SERVICE_NAME,
                )
                await server.start()
                state.server = server
                daemon.write_state_for(
                    SERVICE_NAME,
                    state.context,
                    socket=state.socket_path,
                    tenant_id=state.context.tenant_id,
                    version=VERSION,
                    ready=True,
                )
            self.started = True
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        for state in list(self.tenants.values()):
            if state.server is not None:
                await state.server.stop()
                state.server = None
            try:
                await state.refresh_runtime.stop()
            except Exception:
                pass
            try:
                state.runtime.stop()
            except Exception:
                pass
            daemon.clear_state_for(SERVICE_NAME, state.context)
            lock = self._locks.pop(state.context.tenant_id, None)
            if lock is not None:
                lock.release()
        for lock in list(self._locks.values()):
            lock.release()
        self._locks.clear()
        self.tenants.clear()
        self.started = False

    async def wait(self) -> None:
        await self._stop_event.wait()


async def serve(
    context: TenantContext | None = None,
    *,
    contexts: list[TenantContext] | None = None,
    socket_paths: dict[str, str] | None = None,
    stop_event: asyncio.Event | None = None,
    ready_event: asyncio.Event | None = None,
) -> int:
    selected = (
        list(contexts)
        if contexts is not None
        else [context or TenantContext.default_local()]
    )
    stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    registered_signals: list[int] = []
    if stop_event is None:
        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, stop.set)
                registered_signals.append(int(sig))
            except (NotImplementedError, RuntimeError):
                pass
    worker = MemoryWorker(selected, socket_paths=socket_paths, stop_event=stop)
    try:
        await worker.start()
    except WorkerLockError as exc:
        logger.error(
            json.dumps(
                {
                    "event": "startup_failed",
                    "role": SERVICE_NAME,
                    "error_code": exc.code,
                    "error": str(exc),
                }
            )
        )
        return 1
    except Exception as exc:
        logger.error(
            json.dumps(
                {
                    "event": "startup_failed",
                    "role": SERVICE_NAME,
                    "error_code": getattr(exc, "error_code", type(exc).__name__),
                    "error": str(exc),
                }
            )
        )
        return 1
    ready_line = json.dumps(
        {"event": "memory_worker_ready", "role": SERVICE_NAME, "ready": True}
    )
    logger.info(ready_line)
    print(ready_line, file=sys.stderr, flush=True)
    if ready_event is not None:
        ready_event.set()
    try:
        await worker.wait()
    finally:
        await worker.stop()
        for sig in registered_signals:
            try:
                loop.remove_signal_handler(sig)
            except Exception:
                pass
    return 0


def main() -> int:
    try:
        contexts = load_tenant_contexts_strict()
        if len(contexts) > 1:
            raise TenantError(
                "worker process accepts a single tenant; use the tenant supervisor"
            )
        if not contexts:
            contexts = [tenant_from_env()]
    except (TenantError, ValueError, json.JSONDecodeError) as exc:
        logger.error(
            json.dumps(
                {
                    "event": "tenant_invalid",
                    "role": SERVICE_NAME,
                    "error_code": "tenant_invalid",
                    "error": str(exc),
                }
            )
        )
        return 2
    try:
        os.environ["GATEWAY_LOG_ROLE"] = SERVICE_NAME
        os.environ["GATEWAY_TENANT_ID"] = (
            contexts[0].tenant_id if len(contexts) == 1 else "multi"
        )
        return asyncio.run(serve(contexts=contexts))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
