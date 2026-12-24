"""Scheduler runtime leases, takeover, tenant schedule status and worker lifecycle."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.runtime.scheduler_runtime import SchedulerRuntime
from agent_gateway.services.scheduler.leases import LeaseStore
from agent_gateway.services.scheduler.worker import SchedulerWorker, WorkerLockError


class _FakeMemoryClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        context: TenantContext,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self.calls.append((method, dict(params), context.tenant_id))
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        return {"ok": True}

    async def close(self) -> None:
        return None


class SchedulerRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tenant-a"
        self.root.mkdir()
        self.context = TenantContext("t1", "u1", str(self.root))
        self.client = _FakeMemoryClient()

    async def asyncTearDown(self) -> None:
        schedule_status.reset()
        self._tmp.cleanup()

    def _runtime(
        self,
        owner: str,
        *,
        store: LeaseStore | None = None,
        initial: dict[str, float] | None = None,
    ) -> SchedulerRuntime:
        return SchedulerRuntime(
            self.context,
            self.client,
            store=store,
            owner=owner,
            selected=["warm_hot", "archive"],
            intervals={"archive": 3600.0},
            initial_delays=initial or {"warm_hot": 3600.0, "archive": 3600.0},
        )

    async def test_duplicate_start_and_bounded_stop(self) -> None:
        runtime = self._runtime("a")
        await runtime.start()
        await runtime.start()
        self.assertEqual(len(runtime._tasks), 2)
        started = time.monotonic()
        await runtime.stop(timeout=2.0)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertFalse(runtime.started)
        self.assertFalse(runtime._tasks)

    async def test_two_instances_compete_for_same_lease(self) -> None:
        first = self._runtime("owner-a")
        second = self._runtime("owner-b")
        self.client.gate = asyncio.Event()
        task = asyncio.create_task(first.run_job("warm_hot"))
        await asyncio.wait_for(self.client.started.wait(), timeout=2)
        skipped = await second.run_job("warm_hot")
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["reason"], "lease_busy")
        self.assertEqual(len(self.client.calls), 1)
        self.client.gate.set()
        result = await asyncio.wait_for(task, timeout=2)
        self.assertTrue(result["ok"])
        leases = first.store.list_jobs()
        self.assertEqual(leases[0]["status"], "ok")

    async def test_expired_lease_is_taken_over(self) -> None:
        now = [1000.0]
        store = LeaseStore(self.context, now_fn=lambda: now[0], ttl_s=60.0)
        self.assertTrue(store.acquire("warm_hot", "dead-owner", ttl_s=60.0))
        runtime = self._runtime("new-owner", store=store)
        now[0] += 61.0
        result = await runtime.run_job("warm_hot")
        self.assertTrue(result["ok"])
        self.assertEqual(self.client.calls[0][0], "maintenance.warm_hot")

    async def test_schedule_status_is_tenant_scoped(self) -> None:
        other_root = Path(self._tmp.name) / "tenant-b"
        other_root.mkdir()
        other = TenantContext("t2", "u2", str(other_root))
        schedule_status.reset()
        trace = schedule_status.start("archive", context=self.context)
        schedule_status.finish(
            "archive",
            "ok",
            result={"tenant": "t1"},
            trace_id=trace,
            context=self.context,
        )
        mine = schedule_status.snapshot(self.context)
        theirs = schedule_status.snapshot(other)
        self.assertEqual(mine["archive"]["status"], "ok")
        self.assertEqual(theirs["archive"]["status"], "idle")
        schedule_status.reset(context=self.context)
        self.assertEqual(
            schedule_status.snapshot(self.context)["archive"]["status"], "idle"
        )

    async def test_job_exception_isolated_and_logged(self) -> None:
        class _Boom:
            async def call(self, *_args: Any, **_kwargs: Any) -> Any:
                raise RuntimeError("boom")

            async def close(self) -> None:
                return None

        runtime = SchedulerRuntime(
            self.context,
            _Boom(),
            selected=["warm_hot"],
            initial_delays={"warm_hot": 3600.0},
        )
        result = await runtime.run_job("warm_hot")
        self.assertFalse(result["ok"])
        self.assertIn("boom", result["error"])
        state = schedule_status.snapshot(self.context)["warm_hot"]
        self.assertEqual(state["status"], "error")


class SchedulerWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tenant-a"
        self.root.mkdir()
        self.context = TenantContext("t1", "u1", str(self.root))

    async def asyncTearDown(self) -> None:
        schedule_status.reset()
        self._tmp.cleanup()

    async def test_worker_start_ipc_health_lock_and_cleanup(self) -> None:
        from agent_gateway.core import daemon
        from agent_gateway.services.ipc.client import IpcClient
        from agent_gateway.services.ipc.transport import socket_path

        client = _FakeMemoryClient()
        worker = SchedulerWorker(
            [self.context],
            memory_client=client,
            selected=["warm_hot"],
            initial_delays={"warm_hot": 3600.0},
        )
        await worker.start()
        try:
            self.assertTrue(worker.health(self.context)["ready"])
            state = daemon.read_state_for("scheduler-worker", self.context)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual(state["service"], "scheduler-worker")
            ipc = IpcClient(socket_path=socket_path(self.context, "scheduler-worker"))
            try:
                health = await ipc.call("health", {}, self.context, timeout_s=2)
                self.assertEqual(health["service"], "scheduler-worker")
                jobs = await ipc.call("jobs.list", {}, self.context, timeout_s=2)
                self.assertEqual(jobs["jobs"], ["warm_hot"])
            finally:
                await ipc.close()
            second = SchedulerWorker([self.context], memory_client=_FakeMemoryClient())
            with self.assertRaises(WorkerLockError):
                await second.start()
        finally:
            await worker.stop()
        self.assertIsNone(daemon.read_state_for("scheduler-worker", self.context))
        self.assertFalse(Path(socket_path(self.context, "scheduler-worker")).exists())


if __name__ == "__main__":
    unittest.main()
