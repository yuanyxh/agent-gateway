"""Tenant-isolated project state paths and ownership.tenant validation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import project_config, project_paths
from agent_gateway.core.principal import ScopeError
from agent_gateway.core.project_registry import (
    ProjectPathDenied,
    register_project,
    resolve_project_path,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.graph import indexer_marker, project_scan


class ProjectTenantIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.ra = self.base / "tenant-a"
        self.rb = self.base / "tenant-b"
        self.ra.mkdir()
        self.rb.mkdir()
        self.project = self.base / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "app.py").write_text("def a():\n    pass\n")
        self.ctx_a = TenantContext("tenant-a", "user-a", str(self.ra))
        self.ctx_b = TenantContext("tenant-b", "user-b", str(self.rb))

    def _write_config(self, tenant: str) -> None:
        path = Path(project_config.project_config_path(str(self.project)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"version": 2, "ownership": {"tenant": tenant}}),
            encoding="utf-8",
        )

    def test_same_project_path_isolated_per_tenant_state(self) -> None:
        da = project_paths.project_state_dir(str(self.project), self.ctx_a)
        db_ = project_paths.project_state_dir(str(self.project), self.ctx_b)
        self.assertNotEqual(da, db_)
        self.assertTrue(str(da).startswith(os.path.realpath(str(self.ra))))
        self.assertTrue(str(db_).startswith(os.path.realpath(str(self.rb))))
        self.assertNotEqual(
            project_paths.graph_db_path(str(self.project), self.ctx_a),
            project_paths.graph_db_path(str(self.project), self.ctx_b),
        )

    def test_ownership_tenant_required_and_matched(self) -> None:
        register_project(self.ctx_a, "p1", str(self.project))
        register_project(self.ctx_b, "p1", str(self.project))
        with self.assertRaises(ProjectPathDenied) as missing:
            resolve_project_path(self.ctx_a, "p1")
        self.assertEqual(missing.exception.reason, "tenant_mismatch")
        self._write_config("tenant-a")
        with mock.patch.dict(os.environ, {"GATEWAY_PROJECT_DIR": ""}, clear=False):
            self.assertEqual(resolve_project_path(self.ctx_a, "p1").project_id, "p1")
            with self.assertRaises(ProjectPathDenied) as mismatch:
                resolve_project_path(self.ctx_b, "p1")
            self.assertEqual(mismatch.exception.reason, "tenant_mismatch")
        local = TenantContext("local", "user-a", str(self.ra))
        register_project(local, "p1", str(self.project))
        self.assertEqual(resolve_project_path(local, "p1").project_id, "p1")

    def test_relative_override_scoped_to_each_tenant_root(self) -> None:
        with mock.patch.dict(os.environ, {"GATEWAY_PROJECT_DIR": "state"}, clear=False):
            da = project_paths.project_state_dir(str(self.project), self.ctx_a)
            db_ = project_paths.project_state_dir(str(self.project), self.ctx_b)
            self.assertEqual(da, Path(os.path.realpath(str(self.ra))) / "state")
            self.assertEqual(db_, Path(os.path.realpath(str(self.rb))) / "state")

    def test_absolute_override_rejected(self) -> None:
        absolute = str(self.base / "custom")
        with mock.patch.dict(
            os.environ, {"GATEWAY_PROJECT_DIR": absolute}, clear=False
        ):
            with self.assertRaises(ScopeError) as caught:
                project_paths.graph_db_path(str(self.project), self.ctx_a)
            self.assertEqual(caught.exception.code, "project_path_denied")

    def test_graph_sync_uses_tenant_state_and_keeps_legacy_db(self) -> None:
        self._write_config("tenant-a")
        legacy_dir = self.project / ".agent-gateway"
        legacy_db = legacy_dir / "graph.sqlite"
        legacy_db.write_bytes(b"legacy-sentinel")
        with mock.patch.dict(os.environ, {"GATEWAY_PROJECT_DIR": ""}, clear=False):
            with bind_tenant_context(self.ctx_a):
                result = project_scan.sync(str(self.project), "engine-v1", "schema-v1")
                marker = indexer_marker._marker_path(str(self.project))
                lock = indexer_marker._lock_path(str(self.project))
                db_path = project_paths.graph_db_path(str(self.project), self.ctx_a)
        self.assertTrue(result.get("ok"))
        stats = result.get("stats")
        assert isinstance(stats, dict)
        self.assertEqual(stats["files"], 1)
        self.assertTrue(db_path.is_file(), f"result={result}")
        self.assertTrue(str(db_path).startswith(os.path.realpath(str(self.ra))))
        self.assertTrue(str(marker).startswith(os.path.realpath(str(self.ra))))
        self.assertTrue(str(lock).startswith(os.path.realpath(str(self.ra))))
        self.assertEqual(legacy_db.read_bytes(), b"legacy-sentinel")


if __name__ == "__main__":
    unittest.main()
