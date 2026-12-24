"""Tests for the projection reconciliation CLI and dry-run/tenant isolation."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory.sync_store import SyncStore

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "reconcile_memory_projection.py"


def _load_cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location("reconcile_memory_projection", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _context(
    root: Path, tenant_id: str = "local", user_id: str = "u1"
) -> TenantContext:
    return TenantContext(tenant_id, user_id, str(root))


def _quarantine(store: SyncStore, source_id: str) -> int:
    job_id = store.enqueue_intent("hot", source_id, "upsert", 1, "digest")
    connection = sqlite3.connect(store.path)
    try:
        connection.execute(
            "UPDATE memory_projection_outbox SET state='quarantined', attempts=20 "
            "WHERE job_id=?",
            (job_id,),
        )
        connection.commit()
    finally:
        connection.close()
    return job_id


class ReconcileCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {
            "GATEWAY_HOME": str(self.home),
            "GATEWAY_CACHE": str(self.root / "cache"),
            "HOME": str(self.root / "userhome"),
            "PYTHONPATH": str(ROOT / "src"),
        }

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self._run_cli_env({}, *args)

    def _run_cli_env(
        self, extra: dict[str, str], *args: str
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.update(self.env)
        env.update(extra)
        env.pop("GATEWAY_CONFIG", None)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_help_lists_documented_flags(self) -> None:
        result = self._run_cli("--help")
        self.assertEqual(result.returncode, 0)
        for flag in (
            "--tenant-id",
            "--dry-run",
            "--apply",
            "--scan",
            "--limit",
            "--cursor",
            "--requeue-quarantine",
        ):
            self.assertIn(flag, result.stdout)

    def test_dry_run_reports_empty_queue_without_creating_db(self) -> None:
        result = self._run_cli("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        for key in ("truncated", "remaining", "next_cursor", "scan_id", "status"):
            self.assertIn(key, report)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["remaining"], 0)
        self.assertEqual(report["queue"]["total"], 0)
        self.assertFalse((self.home / "data" / "memory_sync.sqlite").exists())

    def test_dry_run_is_read_only_for_pending_and_quarantine(self) -> None:
        store = SyncStore(_context(self.home))
        pending = store.enqueue_intent("hot", "m1", "upsert", 1, "d")
        quarantined = _quarantine(store, "m2")
        result = self._run_cli("--dry-run", "--requeue-quarantine")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["remaining"], 1)
        self.assertEqual(report["quarantined"], 1)
        self.assertEqual(report["would_requeue"], 1)
        first = store.get_job(pending)
        second = store.get_job(quarantined)
        assert first is not None and second is not None
        self.assertEqual(first["state"], "pending")
        self.assertEqual(first["attempts"], 0)
        self.assertEqual(second["state"], "quarantined")
        self.assertEqual(second["attempts"], 20)

    def test_requeue_quarantine_cli_is_tenant_scoped(self) -> None:
        local = SyncStore(_context(self.home))
        local_job = _quarantine(local, "local-job")
        alpha_root = self.home / "tenants" / "alpha"
        alpha = SyncStore(_context(alpha_root, "alpha"))
        alpha_job = _quarantine(alpha, "alpha-job")
        result = self._run_cli_env(
            {
                "GATEWAY_TENANT_ID": "alpha",
                "GATEWAY_TENANT_ROOT": str(alpha_root),
                "GATEWAY_USER_ID": "u1",
            },
            "--tenant-id",
            "alpha",
            "--apply",
            "--requeue-quarantine",
            "--limit",
            "10",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["tenant_id"], "alpha")
        self.assertEqual(report["requeued"], 1)
        self.assertEqual(report["quarantined"], 0)
        alpha_row = alpha.get_job(alpha_job)
        local_row = local.get_job(local_job)
        assert alpha_row is not None and local_row is not None
        self.assertEqual(alpha_row["state"], "pending")
        self.assertEqual(alpha_row["attempts"], 0)
        self.assertEqual(local_row["state"], "quarantined")
        self.assertEqual(local_row["attempts"], 20)

    def test_requeue_respects_limit(self) -> None:
        store = SyncStore(_context(self.home))
        first = _quarantine(store, "m1")
        second = _quarantine(store, "m2")
        result = self._run_cli("--apply", "--requeue-quarantine", "--limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["requeued"], 1)
        self.assertEqual(report["remaining"], 1)
        states = [store.get_job(first), store.get_job(second)]
        self.assertEqual(
            sorted(str(row["state"]) for row in states if row is not None),
            ["pending", "quarantined"],
        )

    def test_invalid_tenant_returns_structured_error(self) -> None:
        result = self._run_cli("--tenant-id", "../escape", "--dry-run")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "error")
        self.assertIn("separators", report["error"])

    def test_apply_reconcile_reports_fields(self) -> None:
        result = self._run_cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        for key in ("truncated", "remaining", "next_cursor", "scan_id", "status"):
            self.assertIn(key, report)
        self.assertEqual(report["status"], "ok")
        self.assertFalse(report["dry_run"])
        self.assertTrue((self.home / "data" / "memory_sync.sqlite").exists())

    def test_run_apply_drains_with_provider(self) -> None:
        cli = _load_cli()
        with mock.patch.dict(os.environ, self.env):
            store = SyncStore(_context(self.home))
            job = store.enqueue_intent("hot", "m1", "upsert", 1, "d")
            payload = {
                "id": "m1",
                "memory": "fact",
                "metadata": {"status": "active"},
            }
            report = cli.run(
                dry_run=False,
                limit=10,
                payload_provider=lambda layer, source: (
                    payload if source == "m1" else None
                ),
            )
        self.assertEqual(report["succeeded"], 1)
        self.assertEqual(report["remaining"], 0)
        self.assertFalse(report["truncated"])
        self.assertEqual(report["status"], "ok")
        row = store.get_job(job)
        assert row is not None
        self.assertEqual(row["state"], "done")

    def test_run_scan_persists_cursor_and_resumes(self) -> None:
        cli = _load_cli()
        calls: list[tuple[str, str, int]] = []

        def provider(
            layer: str, cursor: str, limit: int
        ) -> tuple[list[dict[str, Any]], str | None]:
            calls.append((layer, cursor, limit))
            if layer == "hot" and not cursor:
                return [
                    {
                        "id": "m1",
                        "memory": "one",
                        "metadata": {"status": "active"},
                    }
                ], "m2"
            if layer == "hot" and cursor == "m2":
                return [
                    {
                        "id": "m2",
                        "memory": "two",
                        "metadata": {"status": "active"},
                    }
                ], None
            if layer == "cold" and not cursor:
                return [], None
            return [], None

        with mock.patch.dict(os.environ, self.env):
            first = cli.run(
                dry_run=False, scan=True, limit=1, primary_provider=provider
            )
            self.assertTrue(first["truncated"])
            self.assertTrue(first["next_cursor"])
            scan_id = first["scan_id"]
            second = cli.run(
                dry_run=False,
                scan=True,
                limit=1,
                cursor=first["next_cursor"],
                primary_provider=provider,
            )
            third = cli.run(
                dry_run=False,
                scan=True,
                limit=1,
                cursor=second["next_cursor"],
                primary_provider=provider,
            )
        self.assertEqual(second["scan_id"], scan_id)
        self.assertEqual(third["status"], "complete")
        self.assertFalse(third["truncated"])
        self.assertEqual(third["remaining"], 0)
        self.assertEqual(calls[0], ("hot", "", 1))
        self.assertEqual(calls[1][1], "m2")

    def test_run_scan_dry_run_does_not_modify_state(self) -> None:
        cli = _load_cli()

        def provider(
            layer: str, cursor: str, limit: int
        ) -> tuple[list[dict[str, Any]], str | None]:
            if layer == "hot" and not cursor:
                return [
                    {
                        "id": "m1",
                        "memory": "one",
                        "metadata": {"status": "active"},
                    }
                ], None
            return [], None

        with mock.patch.dict(os.environ, self.env):
            report = cli.run(
                dry_run=True, scan=True, limit=1, primary_provider=provider
            )
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["processed"], 1)
        self.assertIn("remaining", report)
        self.assertIn("next_cursor", report)
        self.assertFalse((self.home / "data" / "memory_sync.sqlite").exists())
        self.assertFalse((self.home / "memory_graph.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
