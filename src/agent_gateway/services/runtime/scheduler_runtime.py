"""Tenant scheduler runtime: leases, heartbeats, IPC-triggered jobs, stop budget."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Mapping
from typing import Any, Protocol

from agent_gateway.core.identity import current_identity
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.platform import process_rss_mb
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.protocol import (
    DEFAULT_TIMEOUT_S,
    LONG_TIMEOUT_S,
    is_long_method,
)
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.scheduler.jobs import SchedulerJobSpec, job_specs
from agent_gateway.services.scheduler.leases import (
    DEFAULT_TTL_SECONDS,
    HEARTBEAT_SECONDS,
    LeaseStore,
)

logger = setup_logging("server")

ROLE_SCHEDULER = "scheduler-worker"


class _LeaseLostError(RuntimeError):
    pass


class SchedulerClient(Protocol):
    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> Any: ...


def rss_peak_mb() -> float:
    """Current RSS in MiB across platforms."""
    return process_rss_mb()


class SchedulerRuntime:
    """Runs the tenant job catalog with per-job leases and bounded shutdown."""

    def __init__(
        self,
        context: TenantContext,
        memory_client: SchedulerClient,
        *,
        store: LeaseStore | None = None,
        owner: str | None = None,
        intervals: dict[str, float | None] | None = None,
        initial_delays: dict[str, float] | None = None,
        selected: list[str] | tuple[str, ...] | None = None,
        ttl_s: float = DEFAULT_TTL_SECONDS,
        heartbeat_s: float = HEARTBEAT_SECONDS,
    ) -> None:
        self.context = context
        self.memory_client = memory_client
        self.store = store or LeaseStore(context, ttl_s=ttl_s)
        self.owner = owner or f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.ttl_s = ttl_s
        self.heartbeat_s = heartbeat_s
        self.specs: dict[str, SchedulerJobSpec] = {
            spec.name: spec
            for spec in job_specs(
                context,
                intervals=intervals,
                initial_delays=initial_delays,
                selected=selected,
            )
        }
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._heartbeats: dict[str, asyncio.Task[Any]] = {}
        self._stop_event: asyncio.Event | None = None
        self.started = False

    def _log(self, event: str, **fields: object) -> None:
        identity = current_identity()
        identity["tenant_id"] = self.context.tenant_id
        logger.info(
            json.dumps(
                {
                    "role": ROLE_SCHEDULER,
                    "event": event,
                    **identity,
                    **fields,
                },
                ensure_ascii=False,
            )
        )

    def _persist_schedule_status(self) -> None:
        try:
            snapshot = schedule_status.snapshot(self.context)
            self.store.set_state(
                "schedule_status", json.dumps(snapshot, ensure_ascii=False)
            )
        except Exception as exc:  # noqa: BLE001 - status mirror must not break jobs
            logger.warning("schedule status persist failed: %s", type(exc).__name__)

    async def start(self) -> None:
        if self.started:
            return
        self._stop_event = asyncio.Event()
        self.started = True
        for spec in self.specs.values():
            schedule_status.configure(
                spec.name,
                enabled=True,
                interval_seconds=spec.interval_s or 0,
                next_run_in_seconds=spec.initial_delay_s,
                context=self.context,
            )
            task = asyncio.create_task(self._loop(spec))
            self._tasks[spec.name] = task
        self._persist_schedule_status()
        self._log("scheduler_started", jobs=sorted(self.specs))

    async def stop(self, timeout: float = 2.0) -> None:
        if not self.started and not self._tasks:
            return
        self.started = False
        if self._stop_event is not None:
            self._stop_event.set()
        tasks = [*self._tasks.values(), *self._heartbeats.values()]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
                )
            except asyncio.TimeoutError:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._heartbeats.clear()

    async def _loop(self, spec: SchedulerJobSpec) -> None:
        assert self._stop_event is not None
        try:
            if spec.initial_delay_s > 0:
                await asyncio.sleep(spec.initial_delay_s)
            while self._stop_event is not None and not self._stop_event.is_set():
                await self.run_job(spec.name)
                if spec.interval_s is None:
                    await self._stop_event.wait()
                    return
                await asyncio.sleep(spec.interval_s)
        except asyncio.CancelledError:
            raise

    async def run_job(self, name: str) -> dict[str, Any]:
        spec = self.specs.get(name)
        if spec is None:
            return {"skipped": True, "reason": "unknown_job"}
        acquired = await asyncio.to_thread(
            self.store.acquire, spec.name, self.owner, ttl_s=self.ttl_s
        )
        if not acquired:
            schedule_status.mark_skipped(spec.name, "lease_busy", context=self.context)
            self._persist_schedule_status()
            self._log("scheduler_skip", job_id=spec.name, reason="lease_busy")
            return {"skipped": True, "reason": "lease_busy"}
        trace_id = schedule_status.start(spec.name, context=self.context)
        self._persist_schedule_status()
        heartbeat = asyncio.create_task(self._heartbeat(spec.name))
        self._heartbeats[spec.name] = heartbeat
        timeout = LONG_TIMEOUT_S if is_long_method(spec.method) else DEFAULT_TIMEOUT_S
        started = time.monotonic()
        work = asyncio.create_task(
            self.memory_client.call(
                spec.method, spec.params, self.context, timeout_s=timeout
            )
        )
        try:
            done, _ = await asyncio.wait(
                {work, heartbeat}, return_when=asyncio.FIRST_COMPLETED
            )
            if heartbeat in done and not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                raise _LeaseLostError()
            result = await work
        except _LeaseLostError:
            schedule_status.finish(
                spec.name,
                "error",
                error="lease_lost",
                trace_id=trace_id,
                context=self.context,
            )
            self._persist_schedule_status()
            self._log("scheduler_lease_lost", job_id=spec.name)
            return {"ok": False, "error": "lease_lost"}
        except asyncio.CancelledError:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            schedule_status.finish(
                spec.name,
                "cancelled",
                error="cancelled",
                trace_id=trace_id,
                context=self.context,
            )
            await self._release(spec, "cancelled", "cancelled")
            raise
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            schedule_status.finish(
                spec.name,
                "error",
                error=error,
                trace_id=trace_id,
                context=self.context,
            )
            await self._release(spec, "error", error)
            self._log(
                "scheduler_error",
                job_id=spec.name,
                error_code=getattr(exc, "code", type(exc).__name__),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            return {"ok": False, "error": error}
        finally:
            heartbeat.cancel()
            self._heartbeats.pop(spec.name, None)
            await asyncio.gather(heartbeat, return_exceptions=True)
        payload = result if isinstance(result, dict) else {"result": result}
        schedule_status.finish(
            spec.name,
            "ok",
            result=payload,
            trace_id=trace_id,
            context=self.context,
        )
        await self._release(spec, "ok", "", payload)
        self._log(
            "scheduler_tick",
            job_id=spec.name,
            status="ok",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return {"ok": True, "result": payload}

    async def _release(
        self,
        spec: SchedulerJobSpec,
        status: str,
        error: str,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        await asyncio.to_thread(self.store.release, spec.name, self.owner)
        next_run = (
            time.time() + spec.interval_s if spec.interval_s is not None else None
        )
        await asyncio.to_thread(
            self.store.record_run,
            spec.name,
            status,
            owner="",
            error=error,
            next_run_at=next_run,
            result=json.dumps(dict(result or {}), ensure_ascii=False),
        )
        schedule_status.configure(
            spec.name,
            next_run_in_seconds=spec.interval_s or 0,
            context=self.context,
        )
        self._persist_schedule_status()

    async def _heartbeat(self, job_id: str) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_s)
                ok = await asyncio.to_thread(
                    self.store.renew, job_id, self.owner, ttl_s=self.ttl_s
                )
                if not ok:
                    return
        except asyncio.CancelledError:
            raise

    def status(self) -> dict[str, Any]:
        return {
            "role": ROLE_SCHEDULER,
            "tenant_id": self.context.tenant_id,
            "started": self.started,
            "owner": self.owner,
            "jobs": {
                name: {
                    "method": spec.method,
                    "interval_s": spec.interval_s,
                    "initial_delay_s": spec.initial_delay_s,
                }
                for name, spec in self.specs.items()
            },
            "leases": self.store.list_jobs(),
            "schedules": schedule_status.snapshot(self.context),
        }


async def rss_sampler() -> None:
    """Log peak RSS periodically so a curve exists before an unload threshold."""
    interval = (
        int(os.environ.get("MCP_RSS_SAMPLE_SECONDS") or "600")
        if (os.environ.get("MCP_RSS_SAMPLE_SECONDS") or "600").lstrip("-").isdigit()
        else 600
    )
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        try:
            logger.info("rss_peak_mb=%.0f", rss_peak_mb())
        except Exception as exc:  # noqa: BLE001
            logger.warning("rss sample failed: %s", exc)
