import hashlib
import json
import unittest
from pathlib import Path

from agent_gateway.cli import contracts
from agent_gateway.cli.memory_contract import memory_contract
from agent_gateway.cli.mesh_contract import mesh_contract
from agent_gateway.cli.proxy_contract import proxy_contract
from agent_gateway.cli.quality_contract import quality_contract
from agent_gateway.cli.runtime_contracts import runtime_contract
from agent_gateway.cli.summarize_contract import summarize_contract
from agent_gateway.core import conventions, l10n, prompt_catalog
from agent_gateway.core import models as model_mod
from agent_gateway.core import storage
from agent_gateway.core.embedder import resolve_embedder_dims
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.models import (
    DEFAULT_MODEL_ID,
    LEGACY_TAG,
    index_name,
    model_tag,
)
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import (
    archive,
    consolidate,
    schedule_status,
    snapshot,
    store,
)
from agent_gateway.services.mesh import models as mesh_models
from agent_gateway.services.mesh import registry as mesh_registry
from agent_gateway.services.mesh.api import MESH_ROUTE_SPECS
from agent_gateway.services.proxy import proxy_provider, token_proxy
from agent_gateway.services.proxy.proxy_routes_spec import PROXY_ROUTE_SPECS
from agent_gateway.services.quality import config as quality_config
from agent_gateway.services.quality import engines as quality_engines
from agent_gateway.services.quality import types as quality_types
from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize import storage as sum_storage

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "contracts"
PROMPTS = ROOT / "src" / "agent_gateway" / "prompts"


def _embedder_layout() -> StorageLayout:
    return StorageLayout.from_config(TenantContext.default_local())


class MemoryContractTest(unittest.TestCase):
    def test_memory_contract_matches_runtime_constants(self) -> None:
        payload = memory_contract()
        self.assertEqual(payload["contract_version"], conventions.CONTRACT_VERSION)
        self.assertEqual(
            payload["lifecycle"]["statuses"],
            list(conventions.DOMAIN_STATUSES["memory_lifecycle"]),
        )
        self.assertEqual(
            payload["lifecycle"]["processed"]["bits"], {"summarized": 0, "retired": 1}
        )
        self.assertEqual(payload["lifecycle"]["processed"]["masks"]["consumed"], 3)
        self.assertEqual(
            payload["lifecycle"]["consolidate"]["summary_level_max"],
            int(consolidate.SUMMARY_LEVEL_MAX),
        )
        self.assertEqual(payload["lifecycle"]["consolidate"]["summary_level_max"], 3)
        self.assertEqual(
            payload["collections"]["hot"]["archive_collection_suffix"],
            archive.ARCHIVE_COLLECTION_SUFFIX,
        )
        self.assertEqual(
            payload["collections"]["identities"]["legacy"]["cold_collection"],
            index_name("knowledge_base", LEGACY_TAG),
        )
        self.assertEqual(
            payload["collections"]["identities"]["legacy"]["cold_collection"],
            "knowledge_base",
        )
        self.assertEqual(
            payload["collections"]["identities"]["legacy"]["hot_collection"], "mem0"
        )
        self.assertEqual(
            payload["collections"]["identities"]["legacy"]["archive_collection"],
            "mem0_archive",
        )
        self.assertEqual(
            payload["collections"]["identities"]["default"]["hot_root"],
            index_name("mem0", model_tag(DEFAULT_MODEL_ID)),
        )
        layout = _embedder_layout()
        self.assertEqual(
            payload["embedder"]["configured"]["dims"], int(layout.embedder_dims)
        )
        self.assertEqual(
            payload["embedder"]["configured"]["identity"], layout.embedder_spec.identity
        )
        catalog = {item["model"]: item for item in payload["embedder"]["known_models"]}
        self.assertIn(DEFAULT_MODEL_ID, catalog)
        default_entry = catalog[DEFAULT_MODEL_ID]
        self.assertEqual(default_entry["tag"], LEGACY_TAG)
        self.assertEqual(default_entry["dims"], 384)
        self.assertEqual(
            default_entry["max_tokens"],
            model_mod._MODEL_MAX_TOKENS[DEFAULT_MODEL_ID],
        )
        self.assertEqual(default_entry["identity"], f"{LEGACY_TAG}:384")
        self.assertEqual(default_entry["hot_root_name"], "mem0")
        alt_model_id = sorted(
            model_id
            for model_id in set(model_mod._MODEL_TAGS)
            | set(model_mod._MODEL_MAX_TOKENS)
            if model_id != DEFAULT_MODEL_ID
        )[0]
        self.assertIn(alt_model_id, catalog)
        alt = catalog[alt_model_id]
        alt_tag = model_mod._MODEL_TAGS[alt_model_id]
        alt_dims = resolve_embedder_dims(alt_model_id)
        self.assertEqual(alt["tag"], alt_tag)
        self.assertEqual(alt["dims"], alt_dims)
        self.assertEqual(alt["max_tokens"], model_mod._MODEL_MAX_TOKENS[alt_model_id])
        self.assertEqual(alt["hot_root_name"], index_name("mem0", alt_tag))
        self.assertEqual(
            payload["embedder"]["catalog"], payload["embedder"]["known_models"]
        )

    def test_retrieval_and_schedule_contract(self) -> None:
        payload = memory_contract()
        self.assertIn("floors_path_field", payload["retrieval"]["floors"])
        self.assertTrue(payload["retrieval"]["config_keys"])
        self.assertTrue(
            all(
                key.startswith("retrieval.")
                for key in payload["retrieval"]["config_keys"]
            )
        )
        self.assertEqual(
            payload["schedules"]["tasks"], list(schedule_status.TASK_NAMES)
        )
        self.assertEqual(
            payload["schedules"]["status_values"],
            list(conventions.DOMAIN_STATUSES["schedule_run_status"]),
        )
        self.assertEqual(payload["schedules"]["endpoint"], "/api/memory/schedules")

    def test_snapshot_section_and_cli_contract(self) -> None:
        payload = memory_contract()["snapshot"]
        self.assertEqual(payload["schema"], snapshot.SNAPSHOT_SCHEMA)
        self.assertEqual(payload["schema_version"], snapshot.SNAPSHOT_SCHEMA_VERSION)
        self.assertEqual(payload["manifest_name"], snapshot.MANIFEST_NAME)
        self.assertEqual(payload["archive_relative_dir"], storage.MEMORY_SNAPSHOT_DIR)
        self.assertEqual(payload["archive_relative_dir"], "snapshots/memory")
        self.assertEqual(payload["cli"]["entry"], "memorySnapshot")
        self.assertEqual(
            payload["cli"]["module"], "agent_gateway.services.memory.snapshot"
        )
        self.assertFalse(payload["cli"]["server_required"])
        self.assertTrue(payload["cli"]["export_without_server"]["supported"])
        self.assertEqual(
            payload["cli"]["export_without_server"]["failure_error_code"],
            conventions.ERROR_SNAPSHOT_LOCKED,
        )
        for command in ("export", "restore", "validate"):
            self.assertIn(command, payload["cli"]["commands"])
        required = set(payload["manifest_required_fields"])
        self.assertTrue(
            {
                "schema",
                "schema_version",
                "embedder",
                "collections",
                "point_count",
            }.issubset(required)
        )
        errors = payload["host_validation"]["errors"]
        for code in (
            errors_key
            for errors_key in (
                "snapshot_missing_dir",
                "snapshot_incomplete",
                "snapshot_embedder_mismatch",
                "snapshot_point_mismatch",
            )
        ):
            self.assertIn(code, errors)
        self.assertIn("schema_version", payload["manifest_fields"])
        self.assertIn("archive_relative_dir", payload)
        self.assertEqual(payload["cli"]["exit_codes"], snapshot.CLI_EXIT_CODES)

    def test_data_contract_extended_sections_and_files(self) -> None:
        payload = contracts.data_contract()
        self.assertEqual(payload["schema_version"], storage.MEMORY_SCHEMA_VERSION)
        self.assertEqual(payload["schema_version"], store.SCHEMA_VERSION)
        self.assertEqual(
            payload["migrations"][-1]["version"], storage.MEMORY_SCHEMA_VERSION
        )
        self.assertTrue(
            any(
                item["name"] == storage.MEMORY_SNAPSHOT_DIR for item in payload["files"]
            )
        )
        self.assertIn("cold", payload["qdrant"]["stores"])
        self.assertIn("hot", payload["qdrant"]["stores"])
        self.assertEqual(
            payload["qdrant"]["collection_identities"]["legacy"]["cold"],
            "knowledge_base",
        )
        self.assertEqual(payload["embedder"]["default"]["model"], DEFAULT_MODEL_ID)
        self.assertEqual(
            payload["embedder"]["default"]["identity"],
            _embedder_layout().embedder_spec.identity,
        )
        self.assertTrue(payload["embedder"]["known_models"])
        self.assertIn("identity_rule", payload["embedder"])
        self.assertIn("hot_path_rule", payload["embedder"])
        self.assertTrue(
            payload["snapshots"]["relative_dir"].endswith("snapshots/memory")
        )
        self.assertIn("host_validation_fields", payload["snapshots"])
        self.assertEqual(
            payload["snapshots"]["rebuild_entry"]["entry"], "memorySnapshot"
        )
        snapshot_contract = memory_contract()["snapshot"]
        self.assertEqual(
            snapshot_contract["archive_relative_dir"],
            payload["snapshots"]["relative_dir"],
        )

    def test_entries_contract_contains_memory_snapshot_module(self) -> None:
        entries = json.loads((CONTRACTS_DIR / "entries.json").read_text("utf-8"))
        self.assertEqual(
            entries["entries"]["memorySnapshot"],
            "agent_gateway.services.memory.snapshot",
        )
        self.assertNotIn("memory_snapshot", entries["entries"])
        for module in entries["entries"].values():
            self.assertNotIn(".py", module)


class ProxyContractTest(unittest.TestCase):
    def test_proxy_routes_match_specs_and_aiohttp_app(self) -> None:
        payload = proxy_contract()
        route_specs = [
            (
                spec["path"],
                ["*"] if spec["method"] == "*" else [spec["method"]],
                spec["handler"],
            )
            for spec in PROXY_ROUTE_SPECS
        ]
        self.assertEqual(
            [
                (item["path"], item["methods"], item["handler"])
                for item in payload["routes"]
            ],
            route_specs,
        )
        app = token_proxy.create_app()
        actual: dict[str, set[str]] = {}
        for route in app.router.routes():
            if route.resource is None:
                continue
            path = route.resource.canonical.replace("{path}", "{path:.*}")
            actual.setdefault(path, set()).update(
                ["*"] if route.method == "*" else [route.method]
            )
        for spec in PROXY_ROUTE_SPECS:
            expected_methods = {"*"} if spec["method"] == "*" else {spec["method"]}
            self.assertIn(spec["path"], actual)
            self.assertTrue(expected_methods.issubset(actual[spec["path"]]))

    def test_proxy_provider_and_errors_registered(self) -> None:
        payload = proxy_contract()
        self.assertEqual(
            payload["provider_schema"]["required_keys"],
            list(proxy_provider.REQUIRED_KEYS),
        )
        self.assertIn("proxy_not_configured", conventions.ERROR_NAMESPACES["proxy"])
        self.assertIn("upstream_error", conventions.ERROR_NAMESPACES["proxy"])
        self.assertEqual(
            payload["response"]["errors"]["registered_codes"],
            sorted(conventions.ERROR_NAMESPACES["proxy"]),
        )
        self.assertEqual(
            payload["response"]["headers"]["trace"]["name"], conventions.TRACE_ID_HEADER
        )
        self.assertEqual(
            payload["usage"]["tables"]["api_usage"], storage.TOKEN_USAGE_DB
        )
        self.assertEqual(payload["request"]["rewrites"]["disabled_prefixes"], ["/raw/"])
        for path in (
            "server.proxy.url",
            "server.proxy.providers",
            "server.proxy.clientAccel",
            "server.proxy.clientText",
            "server.proxy.outputFilter",
        ):
            self.assertIn(path, payload["provider_schema"]["config_keys"])


class QualityContractTest(unittest.TestCase):
    def test_quality_contract_matches_runtime(self) -> None:
        payload = quality_contract()
        self.assertEqual(
            payload["categories"]["contents"], list(quality_types.CONTENT_CATEGORIES)
        )
        self.assertEqual(
            payload["categories"]["forms"], list(quality_engines.CONTENT_FORMS)
        )
        self.assertEqual(
            payload["categories"]["gates"], list(quality_engines.GATE_NAMES)
        )
        self.assertEqual(
            payload["engines"]["default_pipeline"],
            list(quality_config.DEFAULT_PIPELINE),
        )
        self.assertEqual(
            payload["engines"]["registered"], sorted(quality_engines.ENGINE_REGISTRY)
        )
        self.assertEqual(
            payload["error_codes"], sorted(conventions.ERROR_NAMESPACES["quality"])
        )
        for code in payload["error_codes"]:
            self.assertIn(code, conventions.ERROR_NAMESPACES["quality"])
        self.assertEqual(
            payload["logs"]["status_values"],
            list(conventions.DOMAIN_STATUSES["quality_log"]),
        )
        self.assertIn("quality.rules.nonArticleCap", payload["config"]["keys"])
        self.assertEqual(payload["request"]["score"]["endpoint"], "/api/quality/score")
        self.assertEqual(
            payload["request"]["score_batch"]["limits"]["max_items"],
            quality_config.MAX_BATCH_ITEMS,
        )


class SummarizeContractTest(unittest.TestCase):
    def test_summarize_contract_matches_constants(self) -> None:
        payload = summarize_contract()
        self.assertEqual(
            payload["entry"]["module"], "agent_gateway.services.summarize.summarize"
        )
        self.assertEqual(
            payload["lock_and_idempotency"]["throttle"]["min_interval_seconds"],
            sum_constants.MIN_RUN_INTERVAL,
        )
        self.assertEqual(
            payload["ledgers"]["cold_sync"]["max_attempts"],
            sum_storage.MAX_COLD_SYNC_ATTEMPTS,
        )
        self.assertEqual(
            payload["ledgers"]["keyword_failure"]["max_attempts"],
            sum_storage.MAX_KW_FAIL_ATTEMPTS,
        )
        self.assertEqual(
            payload["outputs"]["stdout"]["refine_stats_prefix"], "REFINE_STATS="
        )
        code_map = payload["outputs"]["error_log"]["code_map"]
        self.assertEqual(
            set(code_map.values()), set(conventions.ERROR_NAMESPACES["summarize"])
        )
        for code in conventions.ERROR_NAMESPACES["summarize"]:
            self.assertIn(
                code, payload["outputs"]["error_log"]["conventions_error_codes"]
            )
        self.assertTrue(
            all(path.startswith("summary.") for path in payload["config"]["keys"])
        )
        self.assertEqual(
            payload["config"]["llm_fields"]["temperature"],
            sum_constants.aggregate_llm_temperature(),
        )
        self.assertIn("cold_sync_pending", payload["ledgers"]["cold_sync"]["tables"])
        self.assertIn(
            "kw_fail_dead_letter", payload["ledgers"]["keyword_failure"]["tables"]
        )
        self.assertEqual(payload["paths"]["cold_sync_db"], storage.COLD_SYNC_DB_FILE)


class MeshContractTest(unittest.TestCase):
    def test_mesh_contract_matches_models_and_registry(self) -> None:
        payload = mesh_contract()
        schema = mesh_models.ServiceCard.model_json_schema()
        self.assertEqual(
            set(payload["service_card"]["fields"]), set(schema["properties"].keys())
        )
        for field in ("metadata", "heartbeat_at", "ttl_seconds"):
            self.assertIn(field, payload["service_card"]["fields"])
            self.assertTrue(payload["service_card"]["fields"][field]["optional"])
        message_schema = mesh_models.MeshMessage.model_json_schema()
        self.assertEqual(
            set(payload["message"]["fields"]), set(message_schema["properties"].keys())
        )
        self.assertEqual(
            payload["message"]["payload_max_bytes"], mesh_models.MAX_PAYLOAD_BYTES
        )
        self.assertEqual(
            payload["registry"]["max_services"], mesh_registry.MAX_SERVICES
        )
        self.assertIn("workspace", payload["enums"]["service_kinds"])
        self.assertIn("agent", payload["enums"]["service_kinds"])
        self.assertIn("directory", payload["enums"]["transports"])
        self.assertEqual(
            payload["enums"]["host_used"],
            {
                "kind": ["workspace"],
                "transport": ["directory"],
                "capability": ["agent"],
                "message_kinds": ["notify", "task", "reply", "control"],
                "gateway_capability": ["mesh"],
            },
        )
        self.assertEqual(
            payload["routes"],
            [
                {
                    "path": spec["path"],
                    "methods": list(spec["methods"]),
                    "handler": spec["handler"],
                    "guarded": True,
                }
                for spec in MESH_ROUTE_SPECS
            ],
        )
        self.assertEqual(
            payload["errors"]["codes"], sorted(conventions.ERROR_NAMESPACES["mesh"])
        )
        self.assertEqual(
            payload["inbox"]["filename"], "{sent_at_unix_ms}-{message_id}.json"
        )
        self.assertIn("layout", payload["inbox"])
        self.assertTrue(payload["auth"]["loopback_hosts"])
        self.assertEqual(payload["gateway_card"]["name"], "agent-gateway")

    def test_mesh_conventions_enums_match(self) -> None:
        payload = mesh_contract()
        self.assertEqual(
            payload["enums"]["service_statuses"],
            list(conventions.DOMAIN_STATUSES["mesh_service"]),
        )
        self.assertEqual(
            payload["enums"]["message_kinds"],
            list(conventions.DOMAIN_STATUSES["mesh_message_kind"]),
        )


class PromptAndRuntimeContractTest(unittest.TestCase):
    def test_prompts_contract_has_real_sha256_and_loader_llm_locales(self) -> None:
        payload = contracts.prompts_contract()
        self.assertTrue(payload["prompts"])
        self.assertTrue(payload["files"])
        for entry in payload["prompts"]:
            for lang, digest in entry["file_sha256"].items():
                raw = (PROMPTS / lang / f"{entry['key']}.md").read_bytes()
                self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        for item in payload["files"]:
            raw = (PROMPTS / item["language"] / f"{item['key']}.md").read_bytes()
            self.assertEqual(item["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(set(payload["groups"]), set(prompt_catalog.PROMPT_GROUPS))
        self.assertEqual(
            payload["group_metadata"],
            [dict(spec) for spec in prompt_catalog.PROMPT_GROUP_SPECS],
        )
        self.assertEqual(
            [item["id"] for item in payload["group_metadata"]],
            list(prompt_catalog.PROMPT_GROUPS),
        )
        self.assertEqual(
            [item["order"] for item in payload["group_metadata"]],
            sorted(item["order"] for item in payload["group_metadata"]),
        )
        self.assertEqual(payload["baseline_language"], prompt_catalog.BASELINE_LANG)
        self.assertTrue(payload["loader"]["override_root"]["language_independent"])
        self.assertIn(
            "$GATEWAY_HOME/prompts/", payload["loader"]["override_root"]["host_example"]
        )
        self.assertEqual(
            payload["loader"]["cache"]["reload_endpoint"]["path"],
            "/api/prompts/reload",
        )
        self.assertEqual(
            payload["llm"]["system_prompt_folding"]["system_prompts_delimiter"],
            llm_client.SYSTEM_PROMPTS_DELIMITER,
        )
        self.assertEqual(
            payload["llm"]["system_prompt_folding"]["content_delimiter"],
            llm_client.CONTENT_DELIMITER,
        )
        self.assertEqual(
            payload["locales"]["available_languages"], list(l10n.AVAILABLE_LANGUAGES)
        )
        self.assertEqual(payload["locales"]["baseline_language"], l10n.BASELINE_LANG)

    def test_runtime_and_conventions_p8_fields(self) -> None:
        runtime = runtime_contract()
        mcp = runtime["services"]["gatewayEdge"]
        self.assertEqual(
            mcp["health_response_expected"],
            {"status": "ok", "service": "demo-mcp"},
        )
        self.assertEqual(
            mcp["ready_signals"]["values"],
            ["Application startup complete", "Uvicorn running on"],
        )
        self.assertEqual(
            runtime["health"]["endpoints"]["gatewayEdge"]["expected_service"],
            "demo-mcp",
        )
        self.assertEqual(
            runtime["fixed_identifiers"]["mesh_gateway_name"], "agent-gateway"
        )
        self.assertEqual(
            set(conventions.DOMAIN_STATUSES["read_attempt"]),
            {"ok", "thin", "shell", "empty", "paywall", "failed", "truncated"},
        )
        self.assertIn(
            conventions.ERROR_SNAPSHOT_INCOMPLETE,
            conventions.ERROR_NAMESPACES["memory"],
        )
        self.assertIn(
            conventions.ERROR_SNAPSHOT_INCOMPLETE,
            conventions.ERROR_NAMESPACES["memory"],
        )


class ConfigSchemaMetaTest(unittest.TestCase):
    def test_notes_exclude_tags_and_p8_keys(self) -> None:
        from agent_gateway.core import config_schema

        keys = config_schema.CONFIG_KEYS
        exclude = keys["notes.excludeTags"]
        self.assertEqual(exclude["type"], "array")
        self.assertEqual(exclude["default"], [])
        self.assertIn("array<string>", exclude["constraints"]["accepts"])
        self.assertIn("csv_string", exclude["constraints"]["accepts"])
        shared = [
            "memory.qdrantPath",
            "memory.embedder.cacheDir",
            "memory.embedder.model",
            "memory.embedder.idleUnloadSeconds",
            "server.mcp.synonyms",
            "server.mcp.toolDefaults",
            "server.proxy.url",
            "server.proxy.providers",
            "server.proxy.clientAccel",
            "server.proxy.clientText",
            "server.proxy.outputFilter",
            "server.proxy.classifierModel",
            "server.proxy.responseAnnotationEnabled",
            "server.proxy.contextWarnTokens",
            "server.proxy.toolOutputDedup",
        ]
        for path in shared:
            self.assertEqual(keys[path]["owner"], "shared", path)
        self.assertEqual(
            keys["memory.qdrantPath"]["default"], "<GATEWAY_HOME>/data/qdrant"
        )
        self.assertEqual(
            keys["memory.embedder.cacheDir"]["default"], "<GATEWAY_CACHE>/fastembed"
        )
        self.assertEqual(
            keys["memory.embedder.model"]["default"],
            DEFAULT_MODEL_ID,
        )
        self.assertEqual(keys["memory.embedder.idleUnloadSeconds"]["default"], 0)
        for path in shared:
            self.assertEqual(keys[path]["yaml_fallback"], True, path)


if __name__ == "__main__":
    unittest.main()
