"""MemoryRuntime lifecycle, lock cleanup and tenant registry checks."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory.runtime import (
    MemoryRuntime,
    StorageLockedError,
    cleanup_qdrant_locks,
)
from agent_gateway.services.runtime.registry import RuntimeRegistry


class MemoryRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tenant"
        self.root.mkdir()
        self.context = TenantContext("t1", "u1", str(self.root))
        self.layout = StorageLayout.from_config(self.context)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_start_stop_and_reopen_cold(self) -> None:
        runtime = MemoryRuntime(self.layout, self.context)
        runtime.start()
        try:
            self.assertTrue(runtime.started)
            self.assertTrue(runtime.cold_ready)
            self.assertIsNotNone(runtime.get_qdrant())
            with runtime.activate():
                from agent_gateway.core.runtime_state import get_qdrant
                from agent_gateway.core.tenant import current_tenant_context

                self.assertIs(get_qdrant(), runtime.get_qdrant())
                self.assertEqual(current_tenant_context(), self.context)
            self.assertTrue(runtime.reopen_cold())
            self.assertIsNotNone(runtime.get_qdrant())
        finally:
            runtime.stop()
        self.assertFalse(runtime.started)
        self.assertIsNone(runtime.get_qdrant())
        self.assertIsNone(runtime.get_hot_memory())

    def test_stale_lock_archived_and_live_lock_rejected(self) -> None:
        qdrant_dir = Path(self.layout.qdrant_path)
        qdrant_dir.mkdir(parents=True, exist_ok=True)
        lock = qdrant_dir / ".lock"
        lock.write_text("stale-owner", encoding="utf-8")
        cleaned = cleanup_qdrant_locks([self.layout.qdrant_path])
        self.assertEqual(len(cleaned), 1)
        self.assertFalse(lock.exists())
        self.assertEqual(
            Path(cleaned[0]["backup"]).read_text(encoding="utf-8"), "stale-owner"
        )
        lock.write_text("live", encoding="utf-8")
        import portalocker

        handle = open(lock, "r+", encoding="utf-8")
        portalocker.lock(handle, portalocker.LockFlags.EXCLUSIVE)
        try:
            with self.assertRaises(StorageLockedError):
                cleanup_qdrant_locks([self.layout.qdrant_path])
        finally:
            portalocker.unlock(handle)
            handle.close()
        self.assertEqual(lock.read_text(encoding="utf-8"), "live")

    def test_registry_isolates_tenants_and_rejects_root_mismatch(self) -> None:
        other_root = Path(self._tmp.name) / "other"
        other_root.mkdir()
        contexts = [self.context, TenantContext("t2", "u2", str(other_root))]
        registry = RuntimeRegistry("memory-worker", lambda ctx: {"root": ctx.root})
        first = registry.get(contexts[0])
        second = registry.get(contexts[1])
        self.assertNotEqual(first["root"], second["root"])
        self.assertIs(registry.get(contexts[0]), first)
        mismatch = TenantContext("t1", "u1", str(other_root))
        with self.assertRaises(ValueError):
            registry.get(mismatch)
        self.assertTrue(registry.close(contexts[0]))
        self.assertFalse(registry.owns(contexts[0]))
        registry.close_all()
        self.assertEqual(registry.contexts(), [])


class MemoryImportHygieneTest(unittest.TestCase):
    def test_import_has_no_disk_side_effects(self) -> None:
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cache = Path(tmp) / "cache"
            env = {
                **os.environ,
                "GATEWAY_HOME": str(home),
                "GATEWAY_CACHE": str(cache),
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import agent_gateway.services.memory.worker as w; print(callable(w.main))",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("True", proc.stdout)
            self.assertFalse(home.exists())
            self.assertFalse(cache.exists())


if __name__ == "__main__":
    unittest.main()
