import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_gateway.core import models as model_mod  # noqa: E402
from agent_gateway.core.embedder import resolve_embedder_dims  # noqa: E402
from agent_gateway.core.models import DEFAULT_MODEL_ID, index_name, model_tag  # noqa: E402
from agent_gateway.services.classifier.adapters import (  # noqa: E402
    AdapterConfigError,
    load_adapters,
    parse_adapter,
)
from agent_gateway.services.proxy.proxy_client import ClientText  # noqa: E402

ALT_MODEL_ID = sorted(
    model_id
    for model_id in set(model_mod._MODEL_TAGS) | set(model_mod._MODEL_MAX_TOKENS)
    if model_id != DEFAULT_MODEL_ID
)[0]
ALT_TAG = model_tag(ALT_MODEL_ID)
ALT_DIMS = resolve_embedder_dims(ALT_MODEL_ID)

P8_ENV_KEYS = (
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

PROBE = r"""
import json
from agent_gateway.core import config
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.synonyms import load_synonyms
from agent_gateway.core.tool_defaults import load_defaults
from agent_gateway.services.proxy import proxy_config as proxy_cfg_mod
from agent_gateway.services.proxy import usage_constants
from agent_gateway.services.classifier.adapters import load_adapters
from agent_gateway.services.proxy.proxy_client import load_client_text
from agent_gateway.cli import env_builder

ctx = TenantContext.default_local()
layout = StorageLayout.from_config(ctx)
cfg = proxy_cfg_mod.get_proxy_config(ctx)
client_text = usage_constants.client_text(ctx)
adapters_loaded = load_adapters(config.proxy_classifier_adapters_text())
text_loaded = load_client_text(config.proxy_client_text_text())
payload = {
    "accessors": {
        "qdrant_path": config.qdrant_path(),
        "fastembed_cache_path": config.fastembed_cache_path(),
        "embedder_model": config.embedder_model(),
        "embedder_idle_unload_seconds": config.embedder_idle_unload_seconds(),
        "mcp_synonyms_text": config.mcp_synonyms_text(),
        "mcp_tool_defaults_text": config.mcp_tool_defaults_text(),
        "proxy_providers_text": config.proxy_providers_text(),
        "proxy_classifier_adapters_text": config.proxy_classifier_adapters_text(),
        "proxy_client_text_text": config.proxy_client_text_text(),
        "proxy_output_filter_text": config.proxy_output_filter_text(),
        "proxy_classifier_model": config.proxy_classifier_model(),
        "proxy_response_annotation_enabled": config.proxy_response_annotation_enabled(),
        "proxy_strict_routing": config.proxy_strict_routing(),
        "proxy_context_warn_tokens": config.proxy_context_warn_tokens(),
        "proxy_tool_output_dedup": config.proxy_tool_output_dedup(),
    },
    "settings": {
        "QDRANT_PATH": layout.qdrant_path,
        "MEM0_QDRANT_PATH": layout.mem0_qdrant_path,
        "MODEL_TAG": layout.model_tag,
        "COLD_COLLECTION": layout.cold_collection,
    },
    "embedder": {
        "model": layout.embedder_model,
        "cache_dir": layout.fastembed_cache_dir,
        "idle": layout.embedder_idle_unload_seconds,
        "dims": int(layout.embedder_dims),
        "tag": layout.embedder_spec.tag,
        "identity": layout.embedder_spec.identity,
    },
    "synonyms": load_synonyms(),
    "tool_defaults": load_defaults(),
    "client_text": {
        "continuation_prefixes": list(client_text.continuation_prefixes),
        "summary_prefixes": list(client_text.summary_prefixes),
        "injected_tags": list(client_text.injected_tags),
    },
    "proxy_config": {
        "PROVIDERS_JSON": cfg.providers_json,
        "CLASSIFIER_ADAPTERS_JSON": cfg.classifier_adapters_json,
        "OUTPUT_FILTER_JSON": cfg.output_filter_json,
        "CLASSIFIER_MODEL": cfg.classifier_model,
        "TOOL_OUTPUT_DEDUP_ENABLED": cfg.tool_output_dedup_enabled,
        "RESPONSE_NOTE_ENABLED": cfg.response_note_enabled,
        "STRICT_ROUTING": cfg.strict_routing,
    },
    "env_builder": {
        "mcp": env_builder.mcp_environment(9123),
        "proxy": env_builder.proxy_environment(8613),
    },
    "client_loader": {
        "adapter_ids": [item.id for item in adapters_loaded],
        "text_replace_defaults": text_loaded.replace_defaults,
        "continuation_prefixes": list(text_loaded.continuation_prefixes),
        "summary_prefixes": list(text_loaded.summary_prefixes),
        "injected_tags": list(text_loaded.injected_tags),
    },
}
print("PROBE_JSON=" + json.dumps(payload, ensure_ascii=False))
"""

YAML = """
memory:
  qdrantPath: "{root}/custom/qdrant"
  embedder:
    cacheDir: "{root}/custom/cache"
    model: "{default_model}"
    idleUnloadSeconds: 600
server:
  mcp:
    synonyms:
      deploy: 部署
    toolDefaults:
      recall:
        limit: 3
  proxy:
    classifierModel: "cls-model"
    providers:
      - name: p1
        url: "http://provider/v1"
        apiFormat: anthropic
        apiKey: k1
        models: [m1]
    classifierAdapters:
      - id: custom
        name: Custom
        builtin: false
        enabled: false
        apiFormat: openai
        clients:
          - name: c1
            userAgentContains: ["UA"]
            headerPresent: ["X-Test"]
        request:
          bypassRewrites: false
          rewritePrompt: false
          localOnly: true
          disableThinking: false
          minMaxTokens: 128
          temperature: 0.4
          maxMessages: 3
          allowStream: true
          allowTools: true
        extract:
          messageRole: developer
          textBlockType: input_text
          transcriptStartTag: '<tx>'
          transcriptEndTag: '</tx>'
          skipKeys: [user, system]
        response:
          severityTag: risk
          categoryTag: kind
          thinkingTag: reason
          threshold: 60
          maxSeverity: 200
          categoryPattern: '[A-Za-z ]+'
          passStopReasons: [stop]
          refusalStopReason: content_filter
          defaultBlockCategory: Other
        rewriteInstruction: Classify only.
    clientText:
      continuationPrefixes: ["P"]
      summaryPrefixes: ["S"]
      injectedTags: ["T"]
    outputFilter:
      enabled: true
      maxBytes: 500
      formatCompress: false
      foldRepeatedLines: true
      bypassTools: ["read"]
      shellTools: ["bash"]
      rules:
        - command: npm
          maxBytes: 100
    toolOutputDedup: false
    responseAnnotationEnabled: false
    strictRouting: true
    contextWarnTokens: 12345
"""


class ProxyClientMappingTest(unittest.TestCase):
    def test_adapter_invalid_mapping_is_skipped_or_rejected(self) -> None:
        self.assertEqual(load_adapters("not json"), ())
        self.assertEqual(load_adapters('{"not": "a list"}'), ())
        self.assertEqual(load_adapters('[{"id": "Bad ID"}]'), ())
        with self.assertRaises(AdapterConfigError):
            parse_adapter({"id": "Bad ID", "api_format": "anthropic"})
        adapter = parse_adapter({"id": "custom", "api_format": "openai"})
        self.assertEqual(adapter.name, "custom")
        self.assertEqual(adapter.extract.skip_keys, ("user",))
        self.assertEqual(adapter.response.pass_stop_reasons, ("stop",))
        self.assertEqual(adapter.response.refusal_stop_reason, "content_filter")
        with self.assertRaises(AdapterConfigError):
            parse_adapter(
                {
                    "id": "empty-refusal",
                    "api_format": "anthropic",
                    "response": {"refusal_stop_reason": ""},
                }
            )
        with self.assertRaises(AdapterConfigError):
            parse_adapter(
                {
                    "id": "empty-matcher",
                    "api_format": "anthropic",
                    "clients": [{"name": "empty"}],
                }
            )

    def test_client_text_invalid_mapping_and_fields(self) -> None:
        text = ClientText.from_mapping("bad")
        self.assertTrue(text.injected_tags)
        partial = ClientText.from_mapping(
            {
                "replace_defaults": True,
                "continuation_prefixes": "not-a-list",
                "summary_prefixes": [1, "keep", ""],
                "injected_tags": None,
            }
        )
        self.assertEqual(partial.continuation_prefixes, ())
        self.assertEqual(partial.summary_prefixes, ("1", "keep"))
        self.assertEqual(partial.injected_tags, ())


class UnifiedConfigTest(unittest.TestCase):
    def _probe(
        self, yaml_text: str | None, extra_env: dict[str, str] | None = None
    ) -> tuple[dict[str, Any], Path, Path, Path]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cache = root / "cache"
            home.mkdir()
            cache.mkdir()
            config_path = root / "agent-gateway.yaml"
            if yaml_text is not None:
                config_path.write_text(
                    yaml_text.replace("{root}", str(root)).replace(
                        "{default_model}", DEFAULT_MODEL_ID
                    ),
                    encoding="utf-8",
                )
            env = dict(os.environ)
            for key in P8_ENV_KEYS:
                env.pop(key, None)
            env.update(
                {
                    "PYTHONPATH": str(ROOT / "src"),
                    "GATEWAY_HOME": str(home),
                    "GATEWAY_CACHE": str(cache),
                    "GATEWAY_CONFIG": str(config_path),
                }
            )
            if extra_env:
                env.update(extra_env)
            child = subprocess.run(
                [sys.executable, "-c", PROBE],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(ROOT),
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            line = next(
                item
                for item in reversed(child.stdout.splitlines())
                if item.startswith("PROBE_JSON=")
            )
            payload = json.loads(line[len("PROBE_JSON=") :])
            return payload, root, home, cache

    def test_defaults_without_p8_env_or_yaml(self) -> None:
        payload, root, home, cache = self._probe(None)
        acc = payload["accessors"]
        self.assertEqual(acc["qdrant_path"], str(home / "data" / "qdrant"))
        self.assertEqual(acc["fastembed_cache_path"], str(cache / "fastembed"))
        self.assertEqual(acc["embedder_model"], DEFAULT_MODEL_ID)
        self.assertEqual(acc["embedder_idle_unload_seconds"], 0)
        self.assertEqual(acc["mcp_synonyms_text"], "")
        self.assertEqual(acc["mcp_tool_defaults_text"], "")
        self.assertEqual(acc["proxy_providers_text"], "")
        self.assertEqual(acc["proxy_response_annotation_enabled"], True)
        self.assertEqual(acc["proxy_context_warn_tokens"], 300_000)
        self.assertEqual(acc["proxy_tool_output_dedup"], True)
        self.assertEqual(
            payload["settings"]["QDRANT_PATH"], str(home / "data" / "qdrant")
        )
        self.assertEqual(
            payload["settings"]["MEM0_QDRANT_PATH"],
            str(home / "data" / "qdrant" / "mem0"),
        )
        self.assertEqual(payload["settings"]["COLD_COLLECTION"], "knowledge_base")
        self.assertEqual(payload["embedder"]["cache_dir"], str(cache / "fastembed"))
        self.assertEqual(payload["embedder"]["idle"], 0)
        self.assertEqual(payload["embedder"]["model"], acc["embedder_model"])
        self.assertEqual(payload["synonyms"], {})
        self.assertEqual(payload["tool_defaults"]["recall"]["limit"], 6)
        proxy = payload["proxy_config"]
        self.assertEqual(proxy["PROVIDERS_JSON"], "")
        self.assertEqual(proxy["CLASSIFIER_MODEL"], "")
        self.assertTrue(proxy["TOOL_OUTPUT_DEDUP_ENABLED"])
        self.assertTrue(proxy["RESPONSE_NOTE_ENABLED"])
        self.assertFalse(proxy["STRICT_ROUTING"])
        mcp_env = payload["env_builder"]["mcp"]
        self.assertEqual(mcp_env["QDRANT_PATH"], str(home / "data" / "qdrant"))
        self.assertEqual(mcp_env["FASTEMBED_CACHE_PATH"], str(cache / "fastembed"))
        self.assertNotIn("EMBEDDER_MODEL", mcp_env)
        proxy_env = payload["env_builder"]["proxy"]
        self.assertEqual(proxy_env["MODEL_PROXY_TOOL_OUTPUT_DEDUP"], "1")
        self.assertEqual(proxy_env["MODEL_PROXY_RESPONSE_NOTE"], "1")
        self.assertEqual(proxy_env["MODEL_PROXY_STRICT_ROUTING"], "0")
        self.assertEqual(proxy_env["MODEL_PROXY_CONTEXT_WARN"], "300000")
        loader = payload["client_loader"]
        self.assertEqual(loader["adapter_ids"], [])
        self.assertFalse(loader["text_replace_defaults"])

    def test_yaml_only_values_flow_to_all_consumers(self) -> None:
        payload, root, _, _ = self._probe(YAML)
        acc = payload["accessors"]
        custom_qdrant = str(root / "custom" / "qdrant")
        custom_cache = str(root / "custom" / "cache")
        self.assertEqual(acc["qdrant_path"], custom_qdrant)
        self.assertEqual(acc["fastembed_cache_path"], custom_cache)
        self.assertEqual(acc["embedder_idle_unload_seconds"], 600)
        self.assertEqual(json.loads(acc["mcp_synonyms_text"]), {"deploy": "部署"})
        self.assertEqual(
            json.loads(acc["mcp_tool_defaults_text"]), {"recall": {"limit": 3}}
        )
        self.assertEqual(acc["proxy_classifier_model"], "cls-model")
        self.assertEqual(acc["proxy_context_warn_tokens"], 12345)
        self.assertFalse(acc["proxy_tool_output_dedup"])
        self.assertFalse(acc["proxy_response_annotation_enabled"])
        self.assertEqual(payload["settings"]["QDRANT_PATH"], custom_qdrant)
        self.assertEqual(
            payload["settings"]["MEM0_QDRANT_PATH"], str(Path(custom_qdrant) / "mem0")
        )
        self.assertEqual(payload["embedder"]["cache_dir"], custom_cache)
        self.assertEqual(payload["embedder"]["idle"], 600)
        self.assertEqual(payload["synonyms"], {"deploy": "部署"})
        self.assertEqual(payload["tool_defaults"]["recall"]["limit"], 3)
        proxy = payload["proxy_config"]
        self.assertEqual(
            json.loads(proxy["PROVIDERS_JSON"]),
            [
                {
                    "name": "p1",
                    "url": "http://provider/v1",
                    "api_format": "anthropic",
                    "api_key": "k1",
                    "models": ["m1"],
                }
            ],
        )
        self.assertEqual(
            json.loads(proxy["CLASSIFIER_ADAPTERS_JSON"]),
            [
                {
                    "id": "custom",
                    "name": "Custom",
                    "builtin": False,
                    "enabled": False,
                    "api_format": "openai",
                    "clients": [
                        {
                            "name": "c1",
                            "user_agent_contains": ["UA"],
                            "header_present": ["X-Test"],
                        }
                    ],
                    "request": {
                        "bypass_rewrites": False,
                        "rewrite_prompt": False,
                        "local_only": True,
                        "disable_thinking": False,
                        "min_max_tokens": 128,
                        "temperature": 0.4,
                        "max_messages": 3,
                        "allow_stream": True,
                        "allow_tools": True,
                    },
                    "extract": {
                        "message_role": "developer",
                        "text_block_type": "input_text",
                        "transcript_start_tag": "<tx>",
                        "transcript_end_tag": "</tx>",
                        "skip_keys": ["user", "system"],
                    },
                    "response": {
                        "severity_tag": "risk",
                        "category_tag": "kind",
                        "thinking_tag": "reason",
                        "threshold": 60,
                        "max_severity": 200,
                        "category_pattern": "[A-Za-z ]+",
                        "pass_stop_reasons": ["stop"],
                        "refusal_stop_reason": "content_filter",
                        "default_block_category": "Other",
                    },
                    "rewrite_instruction": "Classify only.",
                }
            ],
        )
        self.assertEqual(
            json.loads(proxy["OUTPUT_FILTER_JSON"]),
            {
                "enabled": True,
                "max_bytes": 500,
                "format_compress": False,
                "fold_repeated_lines": True,
                "bypass_tools": ["read"],
                "shell_tools": ["bash"],
                "rules": [
                    {
                        "command": "npm",
                        "subcommand": "",
                        "max_bytes": 100,
                        "drop_lines": [],
                        "keep_lines": [],
                    }
                ],
            },
        )
        self.assertFalse(proxy["TOOL_OUTPUT_DEDUP_ENABLED"])
        self.assertFalse(proxy["RESPONSE_NOTE_ENABLED"])
        self.assertEqual(proxy["CLASSIFIER_MODEL"], "cls-model")
        self.assertIn("P", payload["client_text"]["continuation_prefixes"])
        self.assertIn("S", payload["client_text"]["summary_prefixes"])
        self.assertIn("T", payload["client_text"]["injected_tags"])
        self.assertEqual(payload["client_loader"]["adapter_ids"], ["custom"])
        self.assertFalse(payload["client_loader"]["text_replace_defaults"])
        self.assertIn(
            "This session is being continued from a previous conversation",
            payload["client_loader"]["continuation_prefixes"],
        )
        mcp_env = payload["env_builder"]["mcp"]
        self.assertEqual(mcp_env["QDRANT_PATH"], custom_qdrant)
        self.assertEqual(mcp_env["FASTEMBED_CACHE_PATH"], custom_cache)
        self.assertEqual(mcp_env["EMBEDDER_IDLE_UNLOAD_SECONDS"], "600")
        self.assertEqual(json.loads(mcp_env["MCP_SYNONYMS"]), {"deploy": "部署"})
        self.assertEqual(
            json.loads(mcp_env["MCP_TOOL_DEFAULTS"]), {"recall": {"limit": 3}}
        )
        proxy_env = payload["env_builder"]["proxy"]
        self.assertEqual(
            json.loads(proxy_env["MODEL_PROXY_PROVIDERS"])[0]["api_format"], "anthropic"
        )
        self.assertEqual(proxy_env["MODEL_PROXY_CLASSIFIER_MODEL"], "cls-model")
        self.assertEqual(proxy_env["MODEL_PROXY_TOOL_OUTPUT_DEDUP"], "0")
        self.assertEqual(proxy_env["MODEL_PROXY_RESPONSE_NOTE"], "0")
        self.assertEqual(proxy_env["MODEL_PROXY_STRICT_ROUTING"], "1")
        self.assertEqual(proxy_env["MODEL_PROXY_CONTEXT_WARN"], "12345")

    def test_no_direct_p8_env_reads_in_source(self) -> None:
        hits: list[str] = []
        for path in sorted((ROOT / "src" / "agent_gateway").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                func = node.func
                attr = getattr(func, "attr", None)
                name = getattr(func, "id", None)
                receiver = getattr(func, "value", None)
                is_env_call = attr in ("get", "setdefault") and (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "environ"
                    or isinstance(receiver, ast.Name)
                    and receiver.id == "environ"
                )
                if name == "getenv":
                    is_env_call = True
                arg = node.args[0]
                if (
                    is_env_call
                    and isinstance(arg, ast.Constant)
                    and arg.value in P8_ENV_KEYS
                ):
                    hits.append(f"{rel}:{node.lineno}: {arg.value}")
        self.assertEqual(hits, [])

    def test_yaml_adapters_and_client_text_map_to_proxy(self) -> None:
        yaml_text = """
server:
  proxy:
    classifierAdapters:
      - id: c1
        name: C1
        apiFormat: anthropic
        clients:
          - name: c1
            userAgentContains: ["UA"]
    clientText:
      replaceDefaults: true
      continuationPrefixes: ["P"]
"""
        payload, _, _, _ = self._probe(yaml_text)
        loader = payload["client_loader"]
        self.assertEqual(loader["adapter_ids"], ["c1"])
        self.assertTrue(loader["text_replace_defaults"])
        self.assertEqual(loader["continuation_prefixes"], ["P"])
        self.assertEqual(loader["summary_prefixes"], [])
        self.assertEqual(loader["injected_tags"], [])
        adapters_payload = json.loads(
            payload["env_builder"]["proxy"]["MODEL_PROXY_CLASSIFIER_ADAPTERS"]
        )
        self.assertEqual(adapters_payload[0]["id"], "c1")
        self.assertEqual(
            adapters_payload[0]["clients"][0]["user_agent_contains"], ["UA"]
        )
        text_payload = json.loads(
            payload["env_builder"]["proxy"]["MODEL_PROXY_CLIENT_TEXT"]
        )
        self.assertTrue(text_payload["replace_defaults"])

    def test_explicit_env_overrides_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_qdrant = str(Path(tmp) / "env-qdrant")
            env_cache = str(Path(tmp) / "env-cache")
            env_extra = {
                "QDRANT_PATH": env_qdrant,
                "FASTEMBED_CACHE_PATH": env_cache,
                "EMBEDDER_MODEL": ALT_MODEL_ID,
                "EMBEDDER_IDLE_UNLOAD_SECONDS": "75",
                "MCP_SYNONYMS": json.dumps({"env": "环境"}, ensure_ascii=False),
                "MCP_TOOL_DEFAULTS": json.dumps({"recall": {"limit": 9}}),
                "MODEL_PROXY_PROVIDERS": json.dumps(
                    [
                        {
                            "name": "e1",
                            "url": "http://e/v1",
                            "api_format": "openai",
                            "api_key": "ek",
                            "models": ["em"],
                        }
                    ]
                ),
                "MODEL_PROXY_CLASSIFIER_ADAPTERS": json.dumps(
                    [
                        {
                            "id": "env-adapter",
                            "name": "Env",
                            "api_format": "openai",
                            "enabled": True,
                            "clients": [
                                {
                                    "name": "ec",
                                    "user_agent_contains": ["EUA"],
                                    "header_present": ["EH"],
                                }
                            ],
                        }
                    ]
                ),
                "MODEL_PROXY_CLIENT_TEXT": json.dumps(
                    {
                        "continuation_prefixes": ["C"],
                        "summary_prefixes": ["U"],
                        "injected_tags": ["I"],
                    }
                ),
                "MODEL_PROXY_OUTPUT_FILTER": json.dumps(
                    {
                        "enabled": False,
                        "max_bytes": 222,
                        "format_compress": False,
                        "fold_repeated_lines": True,
                        "bypass_tools": ["x"],
                        "shell_tools": ["y"],
                        "rules": [],
                    }
                ),
                "MODEL_PROXY_CLASSIFIER_MODEL": "env-cls",
                "MODEL_PROXY_RESPONSE_NOTE": "0",
                "MODEL_PROXY_STRICT_ROUTING": "1",
                "MODEL_PROXY_CONTEXT_WARN": "999",
                "MODEL_PROXY_TOOL_OUTPUT_DEDUP": "0",
            }
            payload, _, _, _ = self._probe(YAML, env_extra)
        acc = payload["accessors"]
        self.assertEqual(acc["qdrant_path"], env_qdrant)
        self.assertEqual(acc["fastembed_cache_path"], env_cache)
        self.assertEqual(acc["embedder_model"], ALT_MODEL_ID)
        self.assertEqual(acc["embedder_idle_unload_seconds"], 75)
        self.assertEqual(json.loads(acc["mcp_synonyms_text"]), {"env": "环境"})
        self.assertEqual(
            json.loads(acc["mcp_tool_defaults_text"]), {"recall": {"limit": 9}}
        )
        self.assertEqual(acc["proxy_classifier_model"], "env-cls")
        self.assertEqual(acc["proxy_context_warn_tokens"], 999)
        self.assertFalse(acc["proxy_tool_output_dedup"])
        self.assertFalse(acc["proxy_response_annotation_enabled"])
        self.assertEqual(payload["settings"]["QDRANT_PATH"], env_qdrant)
        self.assertEqual(payload["settings"]["MODEL_TAG"], ALT_TAG)
        self.assertEqual(
            payload["settings"]["COLD_COLLECTION"],
            index_name("knowledge_base", ALT_TAG),
        )
        self.assertEqual(
            payload["settings"]["MEM0_QDRANT_PATH"],
            str(Path(env_qdrant) / index_name("mem0", ALT_TAG)),
        )
        self.assertEqual(payload["embedder"]["cache_dir"], env_cache)
        self.assertEqual(payload["embedder"]["idle"], 75)
        self.assertEqual(payload["embedder"]["model"], ALT_MODEL_ID)
        self.assertEqual(payload["embedder"]["tag"], ALT_TAG)
        self.assertEqual(payload["embedder"]["dims"], ALT_DIMS)
        self.assertEqual(payload["embedder"]["identity"], f"{ALT_TAG}:{ALT_DIMS}")
        self.assertEqual(payload["synonyms"], {"env": "环境"})
        self.assertEqual(payload["tool_defaults"]["recall"]["limit"], 9)
        proxy = payload["proxy_config"]
        self.assertEqual(json.loads(proxy["PROVIDERS_JSON"])[0]["name"], "e1")
        self.assertEqual(proxy["CLASSIFIER_MODEL"], "env-cls")
        self.assertFalse(proxy["TOOL_OUTPUT_DEDUP_ENABLED"])
        self.assertFalse(proxy["RESPONSE_NOTE_ENABLED"])
        self.assertEqual(
            json.loads(proxy["CLASSIFIER_ADAPTERS_JSON"]),
            json.loads(env_extra["MODEL_PROXY_CLASSIFIER_ADAPTERS"]),
        )
        self.assertEqual(json.loads(proxy["OUTPUT_FILTER_JSON"])["max_bytes"], 222)
        mcp_env = payload["env_builder"]["mcp"]
        self.assertEqual(mcp_env["QDRANT_PATH"], env_qdrant)
        self.assertEqual(mcp_env["FASTEMBED_CACHE_PATH"], env_cache)
        self.assertEqual(mcp_env["EMBEDDER_MODEL"], ALT_MODEL_ID)
        self.assertEqual(mcp_env["EMBEDDER_IDLE_UNLOAD_SECONDS"], "75")
        self.assertEqual(json.loads(mcp_env["MCP_SYNONYMS"]), {"env": "环境"})
        proxy_env = payload["env_builder"]["proxy"]
        self.assertEqual(
            json.loads(proxy_env["MODEL_PROXY_PROVIDERS"])[0]["name"], "e1"
        )
        self.assertEqual(proxy_env["MODEL_PROXY_CLASSIFIER_MODEL"], "env-cls")
        self.assertEqual(proxy_env["MODEL_PROXY_CONTEXT_WARN"], "999")
        self.assertEqual(proxy_env["MODEL_PROXY_TOOL_OUTPUT_DEDUP"], "0")
        self.assertEqual(proxy_env["MODEL_PROXY_RESPONSE_NOTE"], "0")
        self.assertEqual(proxy_env["MODEL_PROXY_STRICT_ROUTING"], "1")


if __name__ == "__main__":
    unittest.main()
