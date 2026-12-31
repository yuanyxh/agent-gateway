import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest

from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_gateway.cli import env_builder, minod  # noqa: E402
from agent_gateway.core import config_loader, daemon, paths  # noqa: E402

SLASH_TMP = "/" + "tmp"


PYTHON = sys.executable


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class CheckTest(unittest.TestCase):
    def test_check_passes_with_valid_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "agent-gateway.yaml").write_text(
                f"server:\n"
                f"  mcp:\n"
                f"    port: {_free_port()}\n"
                f"  proxy:\n"
                f"    port: {_free_port()}\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GATEWAY_HOME": str(root)}):
                config_loader.reset_cache()
                with mock.patch("builtins.print"):
                    self.assertEqual(minod.check(), 0)
                config_loader.reset_cache()

    def test_check_passes_without_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GATEWAY_HOME": tmp, "GATEWAY_CACHE": f"{tmp}/cache"}
            with mock.patch.dict(os.environ, env):
                config_loader.reset_cache()
                with mock.patch("builtins.print"):
                    self.assertEqual(minod.check(), 0)
                config_loader.reset_cache()


class EnvBuilderTest(unittest.TestCase):
    _P8_ENV_KEYS = (
        "QDRANT_PATH",
        "FASTEMBED_CACHE_PATH",
        "EMBEDDER_MODEL",
        "EMBEDDER_IDLE_UNLOAD_SECONDS",
        "MCP_SYNONYMS",
        "MCP_TOOL_DEFAULTS",
        "MODEL_PROXY_PROVIDERS",
        "MODEL_PROXY_CLASSIFIER_ADAPTERS",
        "MODEL_PROXY_CLIENT_TEXT",
        "MODEL_PROXY_OUTPUT_FILTER",
        "MODEL_PROXY_CLASSIFIER_MODEL",
        "MODEL_PROXY_RESPONSE_NOTE",
        "MODEL_PROXY_STRICT_ROUTING",
        "MODEL_PROXY_CONTEXT_WARN",
        "MODEL_PROXY_TOOL_OUTPUT_DEDUP",
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._saved_env = {
            key: os.environ.get(key)
            for key in (self._P8_ENV_KEYS + ("GATEWAY_HOME", "GATEWAY_CONFIG"))
        }
        self._env = mock.patch.dict(
            os.environ,
            {
                "GATEWAY_HOME": str(self.root),
                "GATEWAY_CONFIG": str(self.root / "agent-gateway.yaml"),
            },
        )
        self._env.start()
        for key in self._P8_ENV_KEYS:
            os.environ.pop(key, None)
        config_loader.reset_cache()

    def tearDown(self) -> None:
        self._env.stop()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        config_loader.reset_cache()
        self._tmp.cleanup()

    def _write(self, text: str) -> None:
        (self.root / "agent-gateway.yaml").write_text(text, encoding="utf-8")
        config_loader.reset_cache()

    def test_mcp_environment_defaults(self) -> None:
        self._write("server:\n  mcp:\n    enabled: true\n")
        env = env_builder.mcp_environment(9123)
        self.assertEqual(env["MCP_PORT"], "9123")
        self.assertEqual(env["MEMORY_SERVER_URL"], "http://127.0.0.1:9123")
        self.assertEqual(env["QDRANT_PATH"], str(self.root / "data" / "qdrant"))
        # Derived from the active cache root, not a hardcoded path.
        self.assertEqual(
            Path(env["FASTEMBED_CACHE_PATH"]),
            Path(paths.gateway_cache()) / "fastembed",
        )
        self.assertNotIn("EMBEDDER_MODEL", env)

    def test_mcp_environment_tables(self) -> None:
        self._write(
            "memory:\n"
            f"  qdrantPath: {SLASH_TMP}/qd\n"
            "  embedder:\n"
            "    model: my-embed\n"
            "    idleUnloadSeconds: 600\n"
            "server:\n"
            "  mcp:\n"
            "    synonyms:\n"
            "      部署: deploy\n"
            "    toolDefaults:\n"
            "      recall:\n"
            "        limit: 3\n"
        )
        env = env_builder.mcp_environment(9001)
        self.assertEqual(env["QDRANT_PATH"], f"{SLASH_TMP}/qd")
        self.assertEqual(env["EMBEDDER_MODEL"], "my-embed")
        self.assertEqual(env["EMBEDDER_IDLE_UNLOAD_SECONDS"], "600")
        self.assertEqual(json.loads(env["MCP_SYNONYMS"]), {"部署": "deploy"})
        self.assertEqual(json.loads(env["MCP_TOOL_DEFAULTS"]), {"recall": {"limit": 3}})

    def test_proxy_environment_uses_snake_case_payloads(self) -> None:
        self._write(
            "server:\n"
            "  proxy:\n"
            "    enabled: true\n"
            "    providers:\n"
            "      - name: p1\n"
            "        url: 'http://x/v1'\n"
            "        apiFormat: anthropic\n"
            "        apiKey: k\n"
            "        models: [m1]\n"
            "    outputFilter:\n"
            "      maxBytes: 500\n"
            "      rules:\n"
            "        - command: npm\n"
            "          maxBytes: 100\n"
            "    classifierModel: custom-classifier-model\n"
        )
        env = env_builder.proxy_environment(8613)
        self.assertEqual(env["MODEL_PROXY_CLASSIFIER_MODEL"], "custom-classifier-model")
        providers = json.loads(env["MODEL_PROXY_PROVIDERS"])
        self.assertEqual(
            providers,
            [
                {
                    "name": "p1",
                    "url": "http://x/v1",
                    "api_format": "anthropic",
                    "api_key": "k",
                    "models": ["m1"],
                }
            ],
        )
        flt = json.loads(env["MODEL_PROXY_OUTPUT_FILTER"])
        self.assertEqual(flt["max_bytes"], 500)
        self.assertEqual(flt["rules"][0]["command"], "npm")

    def test_proxy_environment_omits_providers_when_unconfigured(self) -> None:
        self._write(
            "server:\n  proxy:\n    enabled: true\n    url: 'http://legacy/v1'\n"
        )
        env = env_builder.proxy_environment(8613)
        self.assertNotIn("MODEL_PROXY_URL", env)
        self.assertNotIn("MODEL_PROXY_PROVIDERS", env)

    def test_switches_are_always_injected(self) -> None:
        self._write("server:\n  proxy:\n    enabled: false\n")
        env = env_builder.proxy_environment(8613)
        self.assertIn("MODEL_PROXY_TOOL_OUTPUT_DEDUP", env)
        self.assertIn("MODEL_PROXY_RESPONSE_NOTE", env)
        self.assertIn("MODEL_PROXY_STRICT_ROUTING", env)
        self.assertGreater(int(env["MODEL_PROXY_CONTEXT_WARN"]), 0)

    def test_context_warn_honours_config_value(self) -> None:
        self._write(
            "server:\n  proxy:\n    enabled: false\n    contextWarnTokens: 123456\n"
        )
        env = env_builder.proxy_environment(8613)
        self.assertEqual(env["MODEL_PROXY_CONTEXT_WARN"], "123456")


class ServeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.port = _free_port()
        (self.root / "agent-gateway.yaml").write_text(
            "server:\n"
            "  proxy:\n"
            "    enabled: true\n"
            f"    port: {self.port}\n"
            "    providers:\n"
            "      - name: fake\n"
            "        url: 'http://127.0.0.1:1/v1'\n"
            "        apiFormat: openai\n"
            "        apiKey: ''\n"
            "        models: [fake]\n",
            encoding="utf-8",
        )
        self.env = dict(
            os.environ,
            GATEWAY_HOME=str(self.root),
            GATEWAY_CACHE=str(self.root / "cache"),
            PYTHONPATH=str(ROOT / "src"),
        )
        self.proc: subprocess.Popen[str] | None = None

    def tearDown(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=10)
            if self.proc.stdout is not None:
                self.proc.stdout.close()
        self._tmp.cleanup()

    def test_serve_records_state_and_cleans_up(self) -> None:
        proc = subprocess.Popen(
            [PYTHON, "-m", "agent_gateway.cli.minod", "--serve", "--service", "proxy"],
            env=self.env,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.proc = proc
        try:
            self.assertTrue(
                daemon.wait_until(
                    lambda: daemon.health_ok(f"http://127.0.0.1:{self.port}/health"),
                    60,
                ),
                "proxy did not become healthy",
            )
            state = json.loads((self.root / "runtime" / "proxy.json").read_text())
            self.assertEqual(state["port"], self.port)
            self.assertGreater(state["pid"], 0)
        finally:
            proc.terminate()
            proc.wait(timeout=30)
        self.assertFalse((self.root / "runtime" / "proxy.json").exists())


if __name__ == "__main__":
    unittest.main()
