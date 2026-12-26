"""Stage 4 soak and fault-injection checks across tenant isolation boundaries."""

from __future__ import annotations

import json
import os
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent_gateway.core import config_loader
from agent_gateway.core.project_registry import (
    ProjectPathDenied,
    list_projects,
    register_project,
    resolve_project_path,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client


class Stage4SoakTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.ctxs = {}
        for tenant, user in (("acme", "alice"), ("globex", "carol")):
            root = self.base / tenant
            root.mkdir()
            (root / "agent-gateway.yaml").write_text(
                f"llm:\n  baseURL: https://{tenant}.example/v1\n"
                f"  model: {tenant}-legacy\n  apiKey: key\n  defaultProfile: fast\n"
                "  profiles:\n    fast:\n"
                f"      baseURL: https://{tenant}.example/v1\n"
                f"      model: {tenant}-fast\n",
                encoding="utf-8",
            )
            self.ctxs[tenant] = TenantContext(tenant, user, str(root))
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def test_random_mixed_operations_keep_tenant_boundaries(self) -> None:
        rng = random.Random(20261225)
        projects = {}
        for tenant in self.ctxs:
            for index in range(6):
                path = self.base / f"{tenant}-p{index}"
                path.mkdir()
                state = path / ".agent-gateway"
                state.mkdir()
                (state / "config.json").write_text(
                    json.dumps({"version": 2, "ownership": {"tenant": tenant}}),
                    encoding="utf-8",
                )
                pid = f"{tenant}-{index}"
                register_project(self.ctxs[tenant], pid, str(path))
                projects[pid] = (tenant, path)
        outside = self.base / "outside"
        outside.mkdir()
        link = self.base / "acme-p0" / "link"
        link.symlink_to(outside, target_is_directory=True)
        for _ in range(240):
            action = rng.choice(("resolve", "deny", "llm", "count"))
            tenant = rng.choice(list(self.ctxs))
            if action == "resolve":
                pid = f"{tenant}-{rng.randrange(6)}"
                entry = resolve_project_path(self.ctxs[tenant], pid)
                self.assertEqual(entry.tenant_id, tenant)
            elif action == "deny":
                other = "globex" if tenant == "acme" else "acme"
                for candidate in (
                    f"{other}-0",
                    str(outside),
                    str(link),
                    str(projects[f"{other}-0"][1]),
                ):
                    with self.assertRaises(ProjectPathDenied):
                        resolve_project_path(self.ctxs[tenant], candidate)
            elif action == "llm":
                target = client.resolve_llm_target(self.ctxs[tenant], None)
                self.assertTrue(target.model.startswith(tenant))
            else:
                self.assertEqual(len(list_projects(self.ctxs[tenant])), 6)

    def test_random_fault_injection_never_leaks_or_crashes(self) -> None:
        rng = random.Random(20261226)
        project = self.base / "project"
        project.mkdir()
        register_project(self.ctxs["acme"], "proj", str(project))
        home = self.base / "home"
        home.mkdir()
        payloads: list[object] = [
            "{",
            "[]",
            "null",
            {"projects": None},
            {"projects": [{"project_id": "x", "root": "\x00"}]},
            {"projects": [{"project_id": "x", "root": "relative"}]},
            {"projects": [{"id": "proj", "path": str(project)}]},
        ]
        registry = Path(self.ctxs["acme"].root) / "projects.json"
        for _ in range(40):
            payload = rng.choice(payloads)
            registry.write_text(
                payload if isinstance(payload, str) else json.dumps(payload),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                try:
                    entries = list_projects(self.ctxs["acme"])
                except ProjectPathDenied:
                    self.assertFalse(registry.exists())
                else:
                    self.assertTrue(all(item.tenant_id == "acme" for item in entries))
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(
                pool.map(
                    lambda index: register_project(
                        self.ctxs["globex"], f"g-{index}", str(self.base / "globex")
                    ),
                    range(18),
                )
            )
        self.assertEqual(len(list_projects(self.ctxs["globex"])), 18)
        self.assertTrue(home.exists())


if __name__ == "__main__":
    unittest.main()
