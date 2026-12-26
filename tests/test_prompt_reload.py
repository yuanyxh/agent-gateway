"""Prompt override reload clears the in-process template cache."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.applications import Starlette
from starlette.testclient import TestClient

from agent_gateway.core import prompt_loader
from agent_gateway.services.rest import routes as server_rest


class PromptReloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"GATEWAY_HOME": str(self.root), "GATEWAY_LANG": "zh-Hans"},
        )
        self._env.start()
        prompt_loader.clear_cache()
        overrides = self.root / "prompts"
        overrides.mkdir(parents=True)
        self.override = overrides / "translate.md"

    def tearDown(self) -> None:
        prompt_loader.clear_cache()
        self._env.stop()
        self._tmp.cleanup()

    def _write_override(self, marker: str) -> None:
        self.override.write_text(
            "---\n"
            "name: translate\n"
            "group: translation\n"
            "placeholders: [source, target]\n"
            "json_keys: []\n"
            "---\n"
            f"{marker} {{source}} -> {{target}}\n",
            encoding="utf-8",
        )

    def test_reload_endpoint_evicts_cached_template(self) -> None:
        _ = prompt_loader.prompt("translate", source="en", target="zh")
        self._write_override("override-v2")
        cached = prompt_loader.prompt("translate", source="en", target="zh")
        self.assertTrue(cached.startswith("你是一个翻译引擎"))
        self.assertNotIn("override-v2", cached)
        from agent_gateway.core.principal import Principal
        from agent_gateway.core.scope import bind_principal

        local = Principal.local("local", "tester")
        client = TestClient(Starlette(routes=server_rest.REST_ROUTES))
        with bind_principal(local):
            response = client.post("/api/prompts/reload")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertGreaterEqual(response.json()["cleared"], 1)
        self.assertEqual(
            prompt_loader.prompt("translate", source="en", target="zh"),
            "override-v2 en -> zh\n",
        )

    def test_clear_cache_reports_count(self) -> None:
        prompt_loader.template("translate")
        self.assertEqual(prompt_loader.clear_cache(), 1)
        self.assertEqual(prompt_loader.clear_cache(), 0)


if __name__ == "__main__":
    unittest.main()
