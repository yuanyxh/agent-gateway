"""Stage 3 project registry, path whitelist and refresh boundary tests."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import config_loader
from agent_gateway.core.project_registry import (
    ProjectEntry,
    ProjectPathDenied,
    register_project,
    resolve_project_path,
    write_projects,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.graph import indexer_marker, refresh, tools


class ProjectRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.tenant_root = self.base / "tenant-acme"
        self.tenant_root.mkdir()
        self.project = self.base / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "app.py").write_text("def a(): pass\n")
        (self.project / ".agent-gateway").mkdir(parents=True)
        (self.project / ".agent-gateway" / "config.json").write_text(
            '{"version": 2, "ownership": {"tenant": "acme"}}', encoding="utf-8"
        )
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.py").write_text("def s(): pass\n")
        self.ctx = TenantContext("acme", "alice", str(self.tenant_root))
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)
        self.addCleanup(self._tmp.cleanup)

    def test_registered_project_resolves_by_id_and_path(self) -> None:
        entry = register_project(self.ctx, "proj-1", str(self.project))
        by_id = resolve_project_path(self.ctx, "proj-1")
        self.assertEqual(by_id, entry)
        by_path = resolve_project_path(self.ctx, str(self.project / "src" / "app.py"))
        self.assertEqual(by_path.project_id, "proj-1")
        self.assertEqual(by_path.tenant_id, "acme")

    def test_unregistered_escape_and_symlink_rejected(self) -> None:
        register_project(self.ctx, "proj-1", str(self.project))
        with self.assertRaises(ProjectPathDenied) as unregistered:
            resolve_project_path(self.ctx, str(self.outside))
        self.assertEqual(unregistered.exception.code, "project_path_denied")
        escape = str(self.project / ".." / "outside")
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(self.ctx, escape)
        link = self.project / "link"
        link.symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ProjectPathDenied) as symlink_denied:
            resolve_project_path(self.ctx, str(link))
        self.assertEqual(symlink_denied.exception.reason, "path_escape")
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(self.ctx, "relative/path")

    def test_cross_tenant_entries_are_invisible(self) -> None:
        write_projects(
            [
                ProjectEntry(
                    project_id="other",
                    root=os.path.realpath(self.project),
                    tenant_id="globex",
                )
            ],
            self.ctx,
        )
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(self.ctx, "other")
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(self.ctx, str(self.project))

    def test_corrupt_registry_moves_to_trash_and_denies(self) -> None:
        home = self.base / "home"
        home.mkdir()
        registry = self.tenant_root / "projects.json"
        registry.write_text("{not json", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(ProjectPathDenied) as denied:
                resolve_project_path(self.ctx, str(self.project))
        self.assertEqual(denied.exception.reason, "registry_corrupt")
        self.assertFalse(registry.exists())
        trash = list((home / ".Trash").glob("projects.json.*.corrupt-*"))
        self.assertEqual(len(trash), 1)
        self.assertEqual(trash[0].read_text(encoding="utf-8"), "{not json")

    def test_config_projects_list_is_accepted(self) -> None:
        (self.tenant_root / "agent-gateway.yaml").write_text(
            f'projects:\n  - project_id: cfg-proj\n    root: "{self.project}"\n',
            encoding="utf-8",
        )
        config_loader.reset_cache()
        entry = resolve_project_path(self.ctx, "cfg-proj")
        self.assertEqual(entry.project_id, "cfg-proj")

    def test_graph_tools_enforce_whitelist_with_context(self) -> None:
        denied = tools.tool_project_lookup(str(self.project), "a", context=self.ctx)
        self.assertEqual(denied["error_code"], "project_path_denied")
        denied_impact = tools.tool_project_impact(
            str(self.project), "a", context=self.ctx
        )
        self.assertEqual(denied_impact["error_code"], "project_path_denied")
        register_project(self.ctx, "proj-1", str(self.project))
        allowed = tools.tool_project_lookup(
            "", "a", context=self.ctx, project_id="proj-1"
        )
        self.assertNotEqual(allowed.get("error_code"), "project_path_denied")

    def test_memory_service_denies_unregistered_project(self) -> None:
        from agent_gateway.services.memory import service as memory_service

        svc = memory_service.MemoryService(self.ctx, cast(Any, SimpleNamespace()))
        lookup = asyncio.run(
            svc.tool_project_lookup({"path": str(self.project), "query": "a"})
        )
        self.assertEqual(lookup["error_code"], "project_path_denied")
        impact = asyncio.run(
            svc.tool_project_impact({"path": str(self.project), "target": "a"})
        )
        self.assertEqual(impact["error_code"], "project_path_denied")

    def test_refresh_only_schedules_registered_project(self) -> None:
        with mock.patch.object(indexer_marker, "has_active", return_value=False):
            self.assertFalse(
                refresh.schedule_project_graph_refresh(
                    str(self.project), delay=60, context=self.ctx
                )
            )
            register_project(self.ctx, "proj-1", str(self.project))
            self.assertTrue(
                refresh.schedule_project_graph_refresh(
                    str(self.project), delay=60, context=self.ctx
                )
            )
            self.assertFalse(
                refresh.schedule_project_graph_refresh(
                    str(self.project), delay=60, context=self.ctx
                )
            )
        with refresh._TIMERS_LOCK:
            timers = list(refresh._TIMERS.values())
            keys = list(refresh._TIMERS)
            refresh._TIMERS.clear()
        self.assertEqual(len(keys), 1)
        self.assertIn("acme:proj-1:", keys[0])
        for timer in timers:
            timer.cancel()

    def test_cli_projects_register_and_list(self) -> None:
        from agent_gateway.cli import minod

        home = self.base / "cli-home"
        home.mkdir()
        env = {
            "GATEWAY_HOME": str(home),
            "GATEWAY_USER_ID": "alice",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                minod.main(
                    [
                        "projects",
                        "register",
                        "--project-id",
                        "cli-proj",
                        "--root",
                        str(self.project),
                    ]
                ),
                0,
            )
            self.assertEqual(minod.main(["projects", "list", "--json"]), 0)
            local = TenantContext("local", "alice", str(home))
            entry = resolve_project_path(local, "cli-proj")
        self.assertEqual(entry.project_id, "cli-proj")
        self.assertEqual(entry.root, os.path.realpath(self.project))
        persisted = json.loads((home / "projects.json").read_text(encoding="utf-8"))
        self.assertNotIn("scope_id", persisted["projects"][0])
        self.assertTrue((home / "projects.json").is_file())


if __name__ == "__main__":
    unittest.main()
