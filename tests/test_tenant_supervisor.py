"""Tenant process supervisor isolation and restart tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.supervisor.tenant_supervisor import (
    TenantProcessSupervisor,
)


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = self.returncode if self.returncode is not None else -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = self.returncode if self.returncode is not None else -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class TenantSupervisorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root_a = base / "a"
        self.root_b = base / "b"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.ctx_a = TenantContext("tenant-a", "user-a", str(self.root_a))
        self.ctx_b = TenantContext("tenant-b", "user-b", str(self.root_b))
        self.clock = FakeClock()
        self.spawned: list[tuple[str, str, FakeProcess]] = []
        self.next_pid = 1000

    def _spawn(self, role: str, context: TenantContext) -> FakeProcess:
        self.next_pid += 1
        proc = FakeProcess(self.next_pid)
        self.spawned.append((context.tenant_id, role, proc))
        return proc

    def _supervisor(self) -> TenantProcessSupervisor:
        return TenantProcessSupervisor(
            [self.ctx_a, self.ctx_b],
            spawn=self._spawn,
            clock=self.clock,
            backoff_base=1.0,
            backoff_max=10.0,
            stop_timeout=1.0,
        )

    def test_pids_state_files_and_failure_isolation(self) -> None:
        sup = self._supervisor()
        sup.start_all()
        self.assertEqual(len(self.spawned), 4)
        pids = {proc.pid for _, _, proc in self.spawned}
        self.assertEqual(len(pids), 4)
        for ctx in (self.ctx_a, self.ctx_b):
            for role in ("memory-worker", "scheduler-worker"):
                state = ctx.root + f"/runtime/{role}.json"
                self.assertTrue(os.path.isfile(state), state)
        a_memory = next(
            proc
            for tenant, role, proc in self.spawned
            if tenant == "tenant-a" and role == "memory-worker"
        )
        a_memory.returncode = 1
        snapshot = sup.poll_once()
        self.assertTrue(snapshot["tenant-a"]["degraded"])
        self.assertFalse(snapshot["tenant-b"]["degraded"])
        self.assertEqual(len(self.spawned), 4)
        self.clock.now += 2.0
        snapshot = sup.poll_once()
        self.assertFalse(snapshot["tenant-a"]["degraded"])
        self.assertEqual(len(self.spawned), 5)
        restarted = self.spawned[-1]
        self.assertEqual(restarted[:2], ("tenant-a", "memory-worker"))
        self.assertNotEqual(restarted[2].pid, a_memory.pid)
        self.assertEqual(
            snapshot["tenant-b"]["roles"]["memory-worker"]["pid"],
            next(
                proc.pid
                for tenant, role, proc in self.spawned
                if tenant == "tenant-b" and role == "memory-worker"
            ),
        )
        sup.stop_all()
        for _, _, proc in self.spawned:
            self.assertTrue(proc.terminated or proc.returncode is not None)
        for ctx in (self.ctx_a, self.ctx_b):
            for role in ("memory-worker", "scheduler-worker"):
                self.assertFalse(os.path.exists(ctx.root + f"/runtime/{role}.json"))

    def test_default_spawn_propagates_main_exit_code(self) -> None:
        sup = self._supervisor()
        with mock.patch("subprocess.Popen") as popen:
            sup._default_spawn("memory-worker", self.ctx_a)
        command = popen.call_args[0][0]
        self.assertIn("raise SystemExit(main())", command[2])
        env = popen.call_args[1]["env"]
        self.assertNotIn("GATEWAY_TENANTS", env)
        self.assertEqual(env["GATEWAY_TENANT_ID"], "tenant-a")

    def test_backoff_grows_with_repeated_failures(self) -> None:
        sup = self._supervisor()
        sup.start_all()
        proc = next(
            p
            for tenant, role, p in self.spawned
            if tenant == "tenant-a" and role == "memory-worker"
        )
        proc.returncode = 1
        sup.poll_once()
        first = sup.status()["tenant-a"]["roles"]["memory-worker"]
        self.assertEqual(first["failures"], 1)
        self.clock.now += 1.1
        sup.poll_once()
        second_proc = self.spawned[-1][2]
        second_proc.returncode = 2
        sup.poll_once()
        second = sup.status()["tenant-a"]["roles"]["memory-worker"]
        self.assertEqual(second["failures"], 2)
        self.assertEqual(second["restarts"], 2)
        self.clock.now += 1.5
        sup.poll_once()
        self.assertTrue(sup.status()["tenant-a"]["degraded"])
        self.clock.now += 0.6
        sup.poll_once()
        self.assertEqual(
            sup.status()["tenant-a"]["roles"]["memory-worker"]["state"], "running"
        )
        sup.stop_all()


if __name__ == "__main__":
    unittest.main()
