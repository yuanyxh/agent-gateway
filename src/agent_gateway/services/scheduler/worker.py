"""scheduler-worker process entry: tenant runtimes served over internal IPC."""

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
from agent_gateway.core.tenant import (
    TenantContext,
    TenantError,
    load_tenant_contexts_strict,
    tenant_from_env,
)
from agent_gateway.services.edge.worker_client import MemoryWorkerClient
from agent_gateway.services.ipc.server import IpcDispatcher, IpcServer
from agent_gateway.services.ipc.transport import (
    ROLE_SCHEDULER_WORKER,
    ensure_run_dir,
    socket_path,
)
from agent_gateway.services.runtime.scheduler_runtime import SchedulerRuntime

logger = setup_logging("server")

VERSION = PACKAGE_NAME
SERVICE_NAME = ROLE_SCHEDULER_WORKER


class WorkerLockError(RuntimeError):
    code = "storage_locked"
    error_code = "storage_locked"


class _TenantLock:
    def __init__(self, context: TenantContext) -> None:
        self.path = context.path(storage.RUN_DIR, f"{ROLE_SCHEDULER_WORKER}.lock")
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
                f"scheduler-worker already active for tenant at {self.path}"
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


@dataclass
class _TenantState:
    context: TenantContext
    socket_path: str
    runtime: SchedulerRuntime
    server: IpcServer | None = None


class SchedulerWorker:
    """Starts one scheduler runtime per configured tenant and serves IPC."""

    def __init__(
        self,
        contexts: list[TenantContext],
        *,
        memory_client: Any | None = None,
        socket_paths: dict[str, str] | None = None,
        stop_event: asyncio.Event | None = None,
        intervals: dict[str, float | None] | None = None,
        initial_delays: dict[str, float] | None = None,
        selected: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if not contexts:
            raise ValueError("at least one tenant context is required")
        self.contexts = list(contexts)
        self.memory_client = memory_client or MemoryWorkerClient()
        self._socket_paths = socket_paths or {}
        self._stop_event = stop_event or asyncio.Event()
        self._intervals = intervals
        self._initial_delays = initial_delays
        self._selected = selected
        self.dispatcher = IpcDispatcher()
        self.tenants: dict[str, _TenantState] = {}
        self.started = False
        self._locks: dict[str, _TenantLock] = {}

    def _state_for(self, context: TenantContext) -> _TenantState:
        state = self.tenants.get(context.tenant_id)
        if state is None or state.context.root != context.root:
            raise TenantError("tenant is not configured on this worker")
        return state

    def health(self, context: TenantContext) -> dict[str, Any]:
        state = self._state_for(context)
        ready = bool(self.started and state.runtime.started)
        return {
            "status": HEALTH_STATUS_OK if ready else "degraded",
            "service": SERVICE_NAME,
            "version": VERSION,
            "ready": ready,
            "tenant_id": context.tenant_id,
            "components": {
                SERVICE_NAME: {
                    "status": HEALTH_STATUS_OK if ready else "degraded",
                    "pid": os.getpid(),
                    "runtime": state.runtime.status(),
                }
            },
        }

    def status(self, context: TenantContext) -> dict[str, Any]:
        state = self._state_for(context)
        server = state.server.snapshot() if state.server is not None else {}
        server = {key: value for key, value in server.items() if key != "socket"}
        return {
            "service": SERVICE_NAME,
            "version": VERSION,
            "pid": os.getpid(),
            "ready": bool(self.started and state.runtime.started),
            "tenant_id": context.tenant_id,
            "runtime": state.runtime.status(),
            "ipc": server,
        }

    async def start(self) -> None:
        try:
            for context in self.contexts:
                lock = _TenantLock(context)
                lock.acquire()
                self._locks[context.tenant_id] = lock
                await asyncio.to_thread(ensure_run_dir, context)
                runtime = SchedulerRuntime(
                    context,
                    self.memory_client,
                    intervals=self._intervals,
                    initial_delays=self._initial_delays,
                    selected=self._selected,
                )
                await runtime.start()
                state = _TenantState(
                    context=context,
                    socket_path=self._socket_paths.get(context.tenant_id)
                    or socket_path(context, ROLE_SCHEDULER_WORKER),
                    runtime=runtime,
                )
                self.tenants[context.tenant_id] = state
            self._register_methods()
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

    def _register_methods(self) -> None:
        async def _health(
            context: TenantContext, _params: dict[str, Any], _progress: Any
        ) -> dict[str, Any]:
            return self.health(context)

        async def _status(
            context: TenantContext, _params: dict[str, Any], _progress: Any
        ) -> dict[str, Any]:
            return self.status(context)

        async def _trigger(
            context: TenantContext, params: dict[str, Any], _progress: Any
        ) -> dict[str, Any]:
            return await self._state_for(context).runtime.run_job(
                str(params.get("job_id") or params.get("job") or "")
            )

        async def _jobs(
            context: TenantContext, _params: dict[str, Any], _progress: Any
        ) -> dict[str, Any]:
            return {
                "tenant_id": context.tenant_id,
                "jobs": sorted(self._state_for(context).runtime.specs),
            }

        async def _schedule_status(
            context: TenantContext, _params: dict[str, Any], _progress: Any
        ) -> dict[str, Any]:
            from agent_gateway.services.memory import schedule_status

            runtime = self._state_for(context).runtime
            return {
                "tenant_id": context.tenant_id,
                "schedules": schedule_status.snapshot(context),
                "leases": runtime.store.list_jobs(),
            }

        self.dispatcher.register("health", _health)
        self.dispatcher.register("status", _status)
        self.dispatcher.register("trigger", _trigger)
        self.dispatcher.register("jobs.list", _jobs)
        self.dispatcher.register("schedule.status", _schedule_status)

    async def stop(self) -> None:
        for state in list(self.tenants.values()):
            if state.server is not None:
                await state.server.stop()
                state.server = None
            try:
                await state.runtime.stop(timeout=2.0)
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
        close = getattr(self.memory_client, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:
                pass

    async def wait(self) -> None:
        await self._stop_event.wait()


async def serve(
    context: TenantContext | None = None,
    *,
    contexts: list[TenantContext] | None = None,
    memory_client: Any | None = None,
    socket_paths: dict[str, str] | None = None,
    stop_event: asyncio.Event | None = None,
    ready_event: asyncio.Event | None = None,
    intervals: dict[str, float | None] | None = None,
    initial_delays: dict[str, float] | None = None,
    selected: list[str] | tuple[str, ...] | None = None,
) -> int:
    selected_contexts = (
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
    worker = SchedulerWorker(
        selected_contexts,
        memory_client=memory_client,
        socket_paths=socket_paths,
        stop_event=stop,
        intervals=intervals,
        initial_delays=initial_delays,
        selected=selected,
    )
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
        {"event": "scheduler_worker_ready", "role": SERVICE_NAME, "ready": True}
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
