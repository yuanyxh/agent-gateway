"""Tenant-isolated project state directory resolution."""

from __future__ import annotations


import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import config_loader, project_paths
from agent_gateway.core.principal import ScopeError
from agent_gateway.core.tenant import TenantContext

SLASH_TMP = "/" + "tmp"


class ProjectPathsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.tenant_root = self.root / "tenant-root"
        self.tenant_root.mkdir()
        self.real_tenant_root = Path(os.path.realpath(str(self.tenant_root)))
        self.project = self.root / "project"
        self.project.mkdir()
        self.ctx = TenantContext("tenant-a", "user-a", str(self.tenant_root))
        config_loader.reset_cache()

    def tearDown(self) -> None:
        config_loader.reset_cache()
        self._tmp.cleanup()

    def _digest(self) -> str:
        return hashlib.sha256(
            os.path.realpath(str(self.project)).encode("utf-8")
        ).hexdigest()[:16]

    def test_defaults_under_tenant_root_projects_hash(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GATEWAY_PROJECT_DIR", None)
            self.assertEqual(
                project_paths.project_state_dir(str(self.project), self.ctx),
                self.real_tenant_root / "projects" / self._digest(),
            )
            self.assertEqual(
                project_paths.graph_db_path(str(self.project), self.ctx),
                self.real_tenant_root / "projects" / self._digest() / "graph.sqlite",
            )

    def test_env_relative_override_resolves_under_tenant_root(self) -> None:
        env = {"GATEWAY_PROJECT_DIR": "state"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                project_paths.project_state_dir(str(self.project), self.ctx),
                self.real_tenant_root / "state",
            )

    def test_absolute_or_escaping_override_rejected(self) -> None:
        for raw in (str(self.root / "custom"), "../outside", f"{SLASH_TMP}/absolute"):
            with mock.patch.dict(os.environ, {"GATEWAY_PROJECT_DIR": raw}, clear=False):
                with self.assertRaises(ScopeError) as caught:
                    project_paths.project_state_dir(str(self.project), self.ctx)
                self.assertEqual(caught.exception.code, "project_path_denied")

    def test_declaration_config_stays_in_project_root(self) -> None:
        self.assertEqual(
            project_paths.project_config_path(str(self.project)),
            self.project / ".agent-gateway" / "config.json",
        )


if __name__ == "__main__":
    unittest.main()
