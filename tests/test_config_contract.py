import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.cli import runtime_contracts
from agent_gateway.core import (
    config,
    config_loader,
    config_schema,
    conventions,
    storage,
)
from agent_gateway.core.conventions import CONTRACT_VERSION

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"


class ConfigContractTest(unittest.TestCase):
    def _clean_env(self, tmp: str) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for env in list(config._YAML_FALLBACKS) + [
            "MEMORY_NEURON_EVAL_FREEZE",
            "GATEWAY_PROJECT_DIR",
            "GATEWAY_CACHE",
            "GATEWAY_CONFIG",
        ]:
            os.environ.pop(env, None)
        os.environ["GATEWAY_HOME"] = tmp
        os.environ["GATEWAY_CACHE"] = tmp
        os.environ["GATEWAY_CONFIG"] = str(Path(tmp) / "missing.yaml")
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def test_contract_file_matches_registry(self) -> None:
        payload = json.loads(
            (CONTRACTS_DIR / "config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload, config_schema.config_schema_contract())
        self.assertEqual(payload["package"], "agent-gateway")
        self.assertEqual(payload["contract_version"], CONTRACT_VERSION)
        self.assertEqual(payload["priority"], ["env", "yaml", "default"])
        self.assertEqual(payload["key_count"], len(payload["keys"]))
        self.assertGreaterEqual(payload["key_count"], 300)

    def test_entries_have_complete_metadata(self) -> None:
        for path, entry in config_schema.CONFIG_KEYS.items():
            with self.subTest(path=path):
                self.assertEqual(entry["path"], path)
                self.assertIn(
                    entry["type"],
                    ("string", "integer", "number", "boolean", "array", "object"),
                )
                self.assertIn(entry["owner"], config_schema.OWNERS)
                self.assertEqual(entry["shared"], entry["owner"] == "shared")
                self.assertEqual(
                    entry["writable_by"],
                    config_schema.OWNERS[entry["owner"]]["writable_by"],
                )
                if entry["env"] is not None:
                    self.assertIn(entry["env_serialization"], ("text", "csv", "json"))
                else:
                    self.assertIsNone(entry["env_serialization"])
                if entry["enum"] is not None:
                    self.assertIsInstance(entry["enum"], list)
                self.assertIsInstance(entry["constraints"], dict)

    def test_config_file_constants_have_single_source(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertFalse(hasattr(storage, "AGENT_GATEWAY_CONFIG_FILE"))
        self.assertTrue(
            any(
                item["name"] == conventions.CONFIG_FILE_NAME
                for item in storage.DATA_FILES
            )
        )
        payload = config_schema.config_schema_contract()
        self.assertEqual(payload["config_file"], conventions.CONFIG_FILE_NAME)
        self.assertEqual(payload["env_file"], conventions.CONFIG_FILE_ENV)
        config_file = runtime_contracts.runtime_contract()["paths"]["config_file"]
        self.assertEqual(config_file["env"], conventions.CONFIG_FILE_ENV)
        self.assertEqual(
            config_file["default"],
            f"<{conventions.GATEWAY_HOME_ENV}>/{conventions.CONFIG_FILE_NAME}",
        )
        hits: list[str] = []
        for path in sorted((root / "src" / "agent_gateway").rglob("*.py")):
            if path.name == "conventions.py":
                continue
            text = path.read_text(encoding="utf-8")
            for token in ("agent-gateway.yaml", "GATEWAY_CONFIG"):
                if token in text:
                    hits.append(f"{path.relative_to(root)}: {token}")
        self.assertEqual(hits, [])

    def test_proxy_client_objects_declare_replace_defaults(self) -> None:
        fields = config_schema.CONFIG_KEYS["server.proxy.clientText"]["constraints"][
            "fields"
        ]
        self.assertEqual(fields.get("replaceDefaults"), "boolean")
        self.assertNotIn("replace_defaults", fields)
        adapters = config_schema.CONFIG_KEYS["server.proxy.classifierAdapters"][
            "constraints"
        ]["items"]["fields"]
        self.assertEqual(adapters.get("apiFormat"), "string")
        self.assertNotIn("api_format", adapters)

    def test_scanner_finds_all_read_keys_and_reports_new_ones(self) -> None:
        discovered = config_schema.discover_config_keys()
        self.assertGreater(len(discovered), 250)
        self.assertEqual(config_schema.unregistered_config_keys(), [])
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.py"
            probe.write_text(
                "from agent_gateway.core import config\n"
                "def read():\n"
                "    return config.raw('probe.unregistered.key', 1)\n",
                encoding="utf-8",
            )
            self.assertIn(
                "probe.unregistered.key",
                config_schema.unregistered_config_keys(Path(tmp)),
            )
        sample = (
            "from agent_gateway.core import config, config_loader\n"
            "def f():\n"
            "    return config.yaml_value('x.y', 1), config_loader.value('z.w', 2)\n"
        )
        keys = config_schema.discover_source_keys(sample, "probe.py")
        self.assertIn("x.y", keys)
        self.assertIn("z.w", keys)

    def test_yaml_fallback_mapping_matches_schema(self) -> None:
        for env, (path, kind) in config._YAML_FALLBACKS.items():
            entry = config_schema.CONFIG_KEYS.get(path)
            self.assertIsNotNone(entry, path)
            assert entry is not None
            self.assertEqual(entry["env"], env, path)
            self.assertEqual(entry["env_serialization"], kind, path)
            self.assertTrue(entry["yaml_fallback"], path)
        eval_freeze = config_schema.CONFIG_KEYS["memory.neuron.evalFreeze"]
        self.assertEqual(eval_freeze["env"], "MEMORY_NEURON_EVAL_FREEZE")
        self.assertFalse(eval_freeze["yaml_fallback"])

    def test_all_search_keys_are_registered(self) -> None:
        keys = config_schema.CONFIG_KEYS
        for path in (
            "search",
            "search.order",
            "search.order.cjk",
            "search.order.latin",
            "search.engines",
            "search.providers",
            "search.runtime",
            "search.runtime.timeoutSeconds",
            "search.runtime.parallel",
            "search.runtime.concurrency",
        ):
            self.assertIn(path, keys)
        for engine in (
            "bing",
            "duckduckgo",
            "brave",
            "sogou",
            "so360",
            "baidu",
            "marginalia",
        ):
            for field in (
                "enabled",
                "endpoint",
                "home",
                "parser",
                "min_interval",
                "warmup",
            ):
                self.assertIn(f"search.engines.{engine}.{field}", keys)
        for path in ("search.order.cjk", "search.runtime.timeoutSeconds"):
            entry = keys[path]
            self.assertEqual(entry["owner"], "shared")
            env_name = entry["env"]
            self.assertIsInstance(env_name, str)
            assert isinstance(env_name, str)
            self.assertTrue(env_name.startswith("GATEWAY_SEARCH_"))

    def test_owner_boundaries_are_marked(self) -> None:
        keys = config_schema.CONFIG_KEYS
        for path in (
            "memory.neuron.maxDepth",
            "quality.enabled",
            "read.unsupportedHosts",
            "search.runtime.parallel",
        ):
            self.assertEqual(keys[path]["owner"], "shared", path)
            self.assertTrue(keys[path]["shared"], path)
            self.assertEqual(keys[path]["writable_by"], ["host", "gateway"])
        self.assertEqual(keys["server.mcp.bind"]["owner"], "host")
        self.assertEqual(keys["server.mcp.bind"]["writable_by"], ["host"])
        self.assertEqual(keys["retrieval.search.minScore"]["owner"], "gateway")
        self.assertEqual(keys["quality.rules.minProseChars"]["owner"], "gateway")
        self.assertEqual(keys["memory.anchors.score.degreeWeight"]["owner"], "gateway")

    def test_defaults_match_runtime_accessors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._clean_env(tmp)
            expected = {
                "memory.neuron.maxDepth": 3,
                "memory.neuron.beam": 5,
                "memory.neuron.activationFloor": 0.15,
                "memory.neuron.reviewConcurrency": 1,
                "memory.brain.pairMode": "v3",
                "memory.anchors.fuzzyFloor": 0.55,
                "memory.anchors.recall.maxFacts": 8,
                "memory.anchors.recall.maxAnchors": 3,
                "memory.anchors.autoMax": 200,
                "memory.protectImportance": None,
                "logging.maxSize": 10 * 1024 * 1024,
                "read.minChars": 200,
                "read.minLines": 5,
                "quality.rules.minProseChars": 400,
                "quality.rules.nonArticleCap": 45.0,
                "quality.cache.maxEntries": 20000,
                "summary.memoryDays": 3,
                "retrieval.search.wikiGap": 1.2,
                "search.runtime.timeoutSeconds": 25.0,
                "server.mcp.port": 9001,
                "server.proxy.port": 8613,
            }
            for path, value in expected.items():
                self.assertEqual(
                    config_schema.CONFIG_KEYS[path]["default"], value, path
                )
            self.assertEqual(config.memory_neuron_max_depth(), 3)
            self.assertEqual(config.memory_neuron_beam(), 5)
            self.assertEqual(config.memory_neuron_activation_floor(), 0.15)
            self.assertEqual(config.memory_brain_pair_mode(), "v3")
            self.assertEqual(config.memory_anchors_fuzzy_floor(), 0.55)
            self.assertEqual(config.memory_anchors_recall_max_facts(), 8)
            self.assertEqual(config.memory_anchors_recall_max_anchors(), 3)
            self.assertIsNone(config.memory_protect_importance())
            self.assertEqual(config.log_max_size(), 10 * 1024 * 1024)
            from agent_gateway.services.quality.config import load_quality_config

            quality = load_quality_config()
            self.assertEqual(quality.llm.timeout, 60.0)
            self.assertEqual(quality.rules.min_prose_chars, 400)
            self.assertEqual(quality.rules.non_article_cap, 45.0)
            self.assertEqual(quality.cache.max_entries, 20000)
            self.assertEqual(quality.observe.stats_retention_days, 30)
            for path, entry in config_schema.CONFIG_KEYS.items():
                with self.subTest(path=path):
                    self.assertEqual(
                        config.yaml_value(path, entry["default"]),
                        entry["default"],
                    )
                    if entry["env"]:
                        self.assertEqual(
                            config.get(entry["env"], entry["default"]),
                            entry["default"],
                        )

    def test_defaults_match_retrieval_and_search_sources(self) -> None:
        from agent_gateway.services.retrieval import tuning
        from agent_gateway.services.search import engine_config

        for key, value in tuning._DEFAULTS.items():
            entry = config_schema.CONFIG_KEYS["retrieval." + key]
            self.assertEqual(entry["default"], value, key)
        self.assertEqual(
            config_schema.CONFIG_KEYS["retrieval.associative.edgeExpandPerSeed"][
                "default"
            ],
            5,
        )
        runtime = engine_config.SearchRuntime()
        for field in ("timeoutSeconds", "parallel", "concurrency"):
            name = {
                "timeoutSeconds": "timeout_seconds",
                "parallel": "parallel",
                "concurrency": "concurrency",
            }[field]
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"search.runtime.{field}"]["default"],
                getattr(runtime, name),
            )
        for key, order in engine_config.DEFAULT_ORDER.items():
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"search.order.{key}"]["default"],
                list(order),
            )
        for name, spec in engine_config.DEFAULT_ENGINES.items():
            base = f"search.engines.{name}"
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"{base}.endpoint"]["default"],
                spec.endpoint,
            )
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"{base}.home"]["default"], spec.home
            )
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"{base}.parser"]["default"], spec.parser
            )
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"{base}.min_interval"]["default"],
                spec.min_interval,
            )
            self.assertEqual(
                config_schema.CONFIG_KEYS[f"{base}.warmup"]["default"], spec.warmup
            )

    def test_cli_reports_no_unregistered_keys(self) -> None:
        from agent_gateway.cli import minod

        self.assertEqual(minod.main(["--check-config-schema"]), 0)


if __name__ == "__main__":
    unittest.main()
