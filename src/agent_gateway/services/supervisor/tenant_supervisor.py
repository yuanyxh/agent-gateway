"""Supervise per-tenant memory and scheduler worker processes."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from agent_gateway.core import daemon
from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext

logger = setup_logging("server")

ROLE_MODULES = {
    "memory-worker": "agent_gateway.services.memory.worker",
    "scheduler-worker": "agent_gateway.services.scheduler.worker",
}
DEFAULT_ROLES = ("memory-worker", "scheduler-worker")


@dataclass
class RoleStatus:
    tenant_id: str
    role: str
    pid: int = 0
    state: str = "stopped"
    restarts: int = 0
    failures: int = 0
    next_restart_at: float = 0.0
    last_error: str = ""
    started_at: float = 0.0
    process: Any = field(default=None, repr=False)


class TenantProcessSupervisor:
    """Runs memory/scheduler workers per tenant with isolated restarts."""

    def __init__(
        self,
        contexts: list[TenantContext],
        *,
        roles: tuple[str, ...] = DEFAULT_ROLES,
        spawn: Callable[[str, TenantContext], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        backoff_base: float = 0.5,
        backoff_max: float = 30.0,
        stop_timeout: float = 10.0,
        write_state: bool = True,
    ) -> None:
        if not contexts:
            raise ValueError("at least one tenant context is required")
        self.contexts = list(contexts)
        self.roles = tuple(roles)
        self._spawn = spawn or self._default_spawn
        self._clock = clock
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.stop_timeout = stop_timeout
        self.write_state = write_state
        self._lock = threading.RLock()
        self._statuses: dict[tuple[str, str], RoleStatus] = {}
        for context in self.contexts:
            for role in self.roles:
                self._statuses[(context.tenant_id, role)] = RoleStatus(
                    tenant_id=context.tenant_id, role=role
                )

    def _env(self, context: TenantContext) -> dict[str, str]:
        from agent_gateway.cli import env_builder

        env = dict(os.environ)
        env.update(env_builder.worker_environment(context))
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["GATEWAY_TENANT_ID"] = context.tenant_id
        env["GATEWAY_TENANT_ROOT"] = context.root
        env["GATEWAY_USER_ID"] = context.user_id
        env.pop("GATEWAY_TENANTS", None)
        return env

    def _default_spawn(self, role: str, context: TenantContext) -> Any:
        module = ROLE_MODULES[role]
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"from {module} import main; raise SystemExit(main())",
            ],
            env=self._env(context),
        )

    def _launch(self, context: TenantContext, status: RoleStatus) -> None:
        try:
            process = self._spawn(status.role, context)
        except Exception as exc:  # noqa: BLE001 - isolate tenant failure
            status.state = "degraded"
            status.last_error = str(exc)
            status.failures += 1
            status.next_restart_at = self._clock() + self._backoff(status.failures)
            return
        status.process = process
        status.pid = int(getattr(process, "pid", 0) or 0)
        status.started_at = self._clock()
        status.state = "running"
        status.last_error = ""
        status.next_restart_at = 0.0
        if self.write_state:
            try:
                daemon.write_state_for(
                    status.role,
                    context,
                    port=None,
                    pid=status.pid,
                    supervised=True,
                )
            except OSError:
                pass

    def _backoff(self, failures: int) -> float:
        return min(self.backoff_max, self.backoff_base * (2 ** max(0, failures - 1)))

    def start_all(self) -> None:
        with self._lock:
            for context in self.contexts:
                for role in self.roles:
                    status = self._statuses[(context.tenant_id, role)]
                    if status.process is None:
                        self._launch(context, status)

    def _context(self, tenant_id: str) -> TenantContext:
        for context in self.contexts:
            if context.tenant_id == tenant_id:
                return context
        raise KeyError(tenant_id)

    def poll_once(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            for context in self.contexts:
                for role in self.roles:
                    status = self._statuses[(context.tenant_id, role)]
                    process = status.process
                    if process is not None:
                        code = process.poll()
                        if code is None:
                            continue
                        status.process = None
                        status.pid = 0
                        status.state = "degraded"
                        if (
                            status.started_at
                            and now - status.started_at >= self.backoff_max
                        ):
                            status.failures = 0
                        status.started_at = 0.0
                        status.failures += 1
                        status.restarts += 1
                        status.last_error = f"exit:{code}"
                        status.next_restart_at = now + self._backoff(status.failures)
                        if self.write_state:
                            try:
                                daemon.clear_state_for(role, context)
                            except OSError:
                                pass
                        logger.warning(
                            json.dumps(
                                {
                                    "ts": format_utc_timestamp(),
                                    "event": "supervisor_worker_exited",
                                    "tenant_id": context.tenant_id,
                                    "role": role,
                                    "exit_code": code,
                                }
                            )
                        )
                    if (
                        status.process is None
                        and status.state == "degraded"
                        and now >= status.next_restart_at
                    ):
                        self._launch(context, status)
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            rows: dict[str, Any] = {}
            for context in self.contexts:
                roles: dict[str, Any] = {}
                for role in self.roles:
                    status = self._statuses[(context.tenant_id, role)]
                    roles[role] = {
                        "pid": status.pid,
                        "state": status.state,
                        "restarts": status.restarts,
                        "failures": status.failures,
                        "last_error": status.last_error,
                    }
                rows[context.tenant_id] = {
                    "tenant_id": context.tenant_id,
                    "root": context.root,
                    "degraded": any(
                        item["state"] != "running" for item in roles.values()
                    ),
                    "roles": roles,
                }
            return rows

    def stop_all(self, timeout: float | None = None) -> None:
        limit = self.stop_timeout if timeout is None else timeout
        with self._lock:
            entries = list(self._statuses.values())
            processes = [item.process for item in entries if item.process is not None]
            for process in processes:
                try:
                    if process.poll() is None:
                        process.terminate()
                except OSError:
                    pass
        deadline = time.monotonic() + limit

        def _wait(process: Any) -> bool:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
                return True
            except Exception:  # noqa: BLE001 - timeout or wait failure
                return False

        if processes:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=len(processes)) as pool:
                results = list(pool.map(_wait, processes))
            for process, exited in zip(processes, results, strict=True):
                if exited:
                    continue
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1.0)
                except Exception:  # noqa: BLE001 - best effort reap
                    pass
        with self._lock:
            for status in entries:
                status.process = None
                status.pid = 0
                status.state = "stopped"
                if self.write_state:
                    try:
                        daemon.clear_state_for(
                            status.role, self._context(status.tenant_id)
                        )
                    except OSError:
                        pass

    def run_forever(self, *, interval: float = 0.5) -> int:
        stop = threading.Event()
        previous = {}

        def _handle(_signum: int, _frame: object) -> None:
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
            if sig is None:
                continue
            try:
                previous[sig] = signal.signal(sig, _handle)
            except (ValueError, OSError):
                pass
        try:
            self.start_all()
            while not stop.is_set():
                self.poll_once()
                stop.wait(interval)
            return 0
        finally:
            self.stop_all()
            for sig, handler in previous.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
