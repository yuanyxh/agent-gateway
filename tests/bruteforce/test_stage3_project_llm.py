"""Stage 3 project registry, path escape and LLM routing brute-force tests."""

from __future__ import annotations

import json
import os
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import config_loader, project_config
from agent_gateway.core.project_registry import (
    ProjectPathDenied,
    list_projects,
    register_project,
    resolve_project_path,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client
from agent_gateway.services.proxy import proxy_config, proxy_state


class Stage3BruteforceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.tenant_root = self.base / "tenant"
        self.tenant_root.mkdir()
        self.project = self.base / "project"
        (self.project / "sub").mkdir(parents=True)
        (self.project / "sub" / "a.py").write_text("x = 1\n", encoding="utf-8")
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.py").write_text("y = 2\n", encoding="utf-8")
        self.ctx = TenantContext("acme", "alice", str(self.tenant_root))
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def _write_ownership(self, tenant: str) -> None:
        config_dir = self.project / ".agent-gateway"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "config.json").write_text(
            json.dumps({"version": 2, "ownership": {"tenant": tenant}}),
            encoding="utf-8",
        )

    def test_path_fuzz_only_registered_real_paths_pass(self) -> None:
        self._write_ownership("acme")
        register_project(self.ctx, "proj", str(self.project))
        link = self.project / "escape"
        link.symlink_to(self.outside, target_is_directory=True)
        nested_link = self.project / "sub" / "deep"
        nested_link.symlink_to(self.outside, target_is_directory=True)
        rng = random.Random(20261225)
        components = ["sub", "a.py", "escape", "deep", "secret.py", ".", "missing"]
        for _ in range(120):
            target = self.project / "sub"
            parts = [rng.choice(components) for _ in range(rng.randint(1, 6))]
            candidate = os.path.normpath(os.path.join(str(target), *parts))
            if ".." in parts or rng.random() < 0.25:
                candidate = os.path.join(str(target), "..", *parts)
            normalized = os.path.abspath(candidate)
            real = os.path.realpath(normalized)
            inside = os.path.commonpath([real, os.path.realpath(self.project)]) == (
                os.path.realpath(self.project)
            )
            try:
                resolve_project_path(self.ctx, candidate)
            except ProjectPathDenied as exc:
                self.assertFalse(
                    inside, f"denied inside path {candidate}: {exc.reason}"
                )
            else:
                self.assertTrue(inside, f"allowed outside path {candidate}")
        for bad in (
            "",
            "\x00",
            "relative",
            str(self.outside),
            str(self.project / ".." / "outside"),
            str(link / "secret.py"),
            str(nested_link / "secret.py"),
        ):
            with self.assertRaises(ProjectPathDenied):
                resolve_project_path(self.ctx, bad)

    def test_registry_fuzz_and_concurrent_registration(self) -> None:
        for index in range(24):
            directory = self.base / f"p{index}"
            directory.mkdir()
            register_project(self.ctx, f"id-{index}", str(directory))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(
                pool.map(
                    lambda i: register_project(
                        self.ctx, f"race-{i}", str(self.base / f"p{i % 24}")
                    ),
                    range(24),
                )
            )
        ids = {entry.project_id for entry in list_projects(self.ctx)}
        self.assertEqual(len(ids), 48)
        payloads: list[object] = [
            [],
            {"projects": "bad"},
            {
                "projects": [
                    None,
                    1,
                    {"project_id": ""},
                    {"project_id": "x", "root": "rel"},
                ]
            },
            "string",
            42,
        ]
        for payload in payloads:
            path = self.tenant_root / "projects.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            home = self.base / f"home-{rng_stamp(payload)}"
            home.mkdir(exist_ok=True)
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                if payload in ("string", 42, {"projects": "bad"}):
                    with self.assertRaises(ProjectPathDenied):
                        list_projects(self.ctx)
                    self.assertFalse(path.exists())
                else:
                    entries = list_projects(self.ctx)
                    self.assertIsInstance(entries, tuple)

    def test_tenant_isolation_and_config_entries(self) -> None:
        self._write_ownership("acme")
        register_project(self.ctx, "proj", str(self.project))
        other = TenantContext("globex", "bob", str(self.base / "tenant-globex"))
        Path(other.root).mkdir()
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(other, str(self.project))
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(other, "proj")
        (self.tenant_root / "agent-gateway.yaml").write_text(
            f'projects:\n  - project_id: cfg\n    root: "{self.project}"\n'
            "ownership:\n  tenant: acme\n",
            encoding="utf-8",
        )
        config_loader.reset_cache()
        self.assertEqual(
            resolve_project_path(self.ctx, "cfg").root, os.path.realpath(self.project)
        )

    def test_project_config_secret_keys_and_invalid_scope(self) -> None:
        config_dir = self.project / ".agent-gateway"
        config_dir.mkdir()
        (config_dir / "config.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "ownership": {"tenant": "acme"},
                    "project": {"id": "p1", "name": "Proj"},
                    "memory": {"scope": "bad scope!!", "retrievalMode": "nope"},
                    "llm": {"providerProfile": "corp", "apiKey": "sk-leak"},
                    "graph": {"includes": ["src/**"], "languages": ["python"]},
                }
            ),
            encoding="utf-8",
        )
        rejected = project_config.load_project_config(str(self.project))
        self.assertEqual(rejected.llm_provider_profile, "")
        self.assertNotIn("sk-leak", json.dumps(rejected.__dict__, default=str))
        (config_dir / "config.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "ownership": {"tenant": "acme"},
                    "project": {"id": "p1", "name": "Proj"},
                    "memory": {
                        "scope": "personal:acme:alice",
                        "retrievalMode": "nope",
                    },
                    "llm": {"providerProfile": "corp"},
                    "graph": {"includes": ["src/**"], "languages": ["python"]},
                }
            ),
            encoding="utf-8",
        )
        loaded = project_config.load_project_config(str(self.project))
        self.assertEqual(loaded.llm_provider_profile, "corp")
        self.assertEqual(loaded.retrieval_mode, "personal")

    def test_llm_profile_fuzz_no_secret_or_endpoint_leak(self) -> None:
        (self.tenant_root / "agent-gateway.yaml").write_text(
            """
llm:
  baseURL: https://legacy.example/v1
  model: legacy
  apiKey: legacy-secret
  profiles:
    corp:
      baseURL: https://corp.example/v1
      model: corp-model
      apiFormat: anthropic
      apiKeyEnv: STAGE3_SECRET_ENV
    broken:
      baseURL: ""
      model: ""
      apiFormat: strange
      apiKey: ""
""",
            encoding="utf-8",
        )
        config_loader.reset_cache()
        with (
            mock.patch.dict(os.environ, {"STAGE3_SECRET_ENV": "env-secret"}),
            self.assertLogs("server", level="INFO") as logs,
        ):
            target = client.resolve_llm_target(self.ctx, "corp")
        self.assertEqual(target.endpoint, "https://corp.example/v1/messages")
        self.assertEqual(target.api_key, "env-secret")
        joined = "\n".join(logs.output)
        self.assertNotIn("env-secret", joined)
        self.assertNotIn("corp.example", joined)
        fallback = client.resolve_llm_target(self.ctx, "missing")
        self.assertEqual(fallback.model, "legacy")
        self.assertNotIn("env-secret", json.dumps(fallback.__dict__))

    def test_proxy_profile_routing_ignores_unregistered_root(self) -> None:
        providers = [
            {"name": "default", "url": "https://default.example", "models": ["m1"]},
            {
                "name": "corp",
                "url": "https://corp.example",
                "models": ["m2"],
                "profile": "corp",
            },
        ]
        cfg = cast(Any, SimpleNamespace(providers=providers, upstream_url=""))
        selected, model = proxy_config._resolve_provider("", cfg, "corp")
        self.assertEqual((selected["name"], model), ("corp", "m2"))
        request = SimpleNamespace(headers={"X-Gateway-Project-Root": str(self.project)})
        with self.assertRaises(ProjectPathDenied):
            proxy_state._request_profile(request, self.ctx)  # type: ignore[arg-type]
        register_project(self.ctx, "proj", str(self.project))
        with self.assertRaises(Exception) as missing_ownership:
            proxy_state._request_profile(request, self.ctx)  # type: ignore[arg-type]
        self.assertEqual(
            getattr(missing_ownership.exception, "code", ""), "project_path_denied"
        )
        self._write_ownership("acme")
        (self.project / ".agent-gateway" / "config.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "ownership": {"tenant": "acme"},
                    "llm": {"providerProfile": "corp"},
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(proxy_state._request_profile(request, self.ctx), "corp")  # type: ignore[arg-type]


def rng_stamp(payload: object) -> int:
    return abs(hash(json.dumps(payload, sort_keys=True, default=str))) % 100000


if __name__ == "__main__":
    unittest.main()
