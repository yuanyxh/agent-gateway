"""Export cross-repository contracts from the implementation.

Consumers (the macOS host, the Node server) read these files instead of scanning
source code, which cannot work once the repositories are separate.
"""

from __future__ import annotations

import ast
import json
import tempfile
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import (
    CONTRACT_VERSION as CONTRACT_VERSION,
    conventions_contract,
)
from agent_gateway.core.config_schema import config_schema_contract
from agent_gateway.core.observability import observability_contract
from agent_gateway.cli.api_contract import api_contract
from agent_gateway.cli.tools_contract import tools_contract
from agent_gateway.cli.runtime_contracts import (
    graph_protocol_contract,
    runtime_contract,
)
from agent_gateway.cli.memory_contract import memory_contract
from agent_gateway.cli.proxy_contract import proxy_contract
from agent_gateway.cli.quality_contract import quality_contract
from agent_gateway.cli.summarize_contract import summarize_contract
from agent_gateway.cli.mesh_contract import mesh_contract
from agent_gateway.cli.storage_contract import storage_contract

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]

#: Contract name/file pairs in fixed manifest order.
CONTRACT_FILES: tuple[tuple[str, str], ...] = (
    ("env", "env.json"),
    ("entries", "entries.json"),
    ("graph", "graph.json"),
    ("data", "data.json"),
    ("prompts", "prompts.json"),
    ("conventions", "conventions.json"),
    ("config", "config.json"),
    ("api", "api.json"),
    ("tools", "tools.json"),
    ("graph-protocol", "graph-protocol.json"),
    ("runtime", "runtime.json"),
    ("memory", "memory.json"),
    ("proxy", "proxy.json"),
    ("quality", "quality.json"),
    ("summarize", "summarize.json"),
    ("mesh", "mesh.json"),
    ("observability", "observability.json"),
    ("storage", "storage.json"),
    ("maintenance", "maintenance.json"),
)

_ENV_CALLS = {
    "get",
    "setdefault",
    "_json_env",
    "flag",
    "_env_nonempty",
    "_env_or_json_text",
    "_env_int_or_none",
}

#: Modules the host launches by name. Keys are the host-facing stable names
#: (`GatewayEntry` in the macOS host); renaming one is a contract change.
ENTRIES: dict[str, str] = {
    "gatewayEdge": "agent_gateway.services.edge.server",
    "memoryWorker": "agent_gateway.services.memory.worker",
    "schedulerWorker": "agent_gateway.services.scheduler.worker",
    "tokenProxy": "agent_gateway.services.proxy.token_proxy",
    "summarize": "agent_gateway.services.summarize.summarize",
    "graphIndexer": "agent_gateway.services.graph.indexer",
    "memorySnapshot": "agent_gateway.services.memory.snapshot",
}


def _env_names(source: str) -> set[str]:
    names: set[str] = set()

    def add(value: object) -> None:
        if (
            isinstance(value, str)
            and value.isupper()
            and value.replace("_", "").isalnum()
        ):
            names.add(value)

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            attr = getattr(func, "attr", None) or getattr(func, "id", None)
            if attr in _ENV_CALLS and isinstance(node.args[0], ast.Constant):
                add(node.args[0].value)
        elif isinstance(node, ast.Assign):
            # `NAME_ENV_KEY = "X"` and `env["X"] = ...` are contracts too; the host injects them.
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.endswith(
                    ("_ENV_KEY", "_ENV")
                ):
                    add(getattr(node.value, "value", None))
                elif (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "env"
                ):
                    add(getattr(target.slice, "value", None))
                elif (
                    isinstance(target, ast.Name)
                    and target.id in ("env", "environment")
                    and isinstance(node.value, ast.Dict)
                ):
                    for key in node.value.keys:
                        add(getattr(key, "value", None))
    return names


def collect_env_names() -> list[str]:
    names: set[str] = set()
    for path in PACKAGE_ROOT.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        try:
            names |= _env_names(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
    return sorted(names)


def _module_path(module: str) -> Path:
    relative = module.removeprefix("agent_gateway.").replace(".", "/")
    return PACKAGE_ROOT / (relative + ".py")


def check_entries() -> list[str]:
    """Every entry must exist and expose a **sync** top-level `main`.

    An `async def main` yields an un-awaited coroutine when the host calls `main()`,
    and the process exits immediately — the failure is invisible from this side.
    """
    problems: list[str] = []
    for name, module in ENTRIES.items():
        path = _module_path(module)
        if not path.is_file():
            problems.append(f"{name}: missing module {module} ({path})")
            continue
        functions = {
            node.name: isinstance(node, ast.AsyncFunctionDef)
            for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if "main" not in functions:
            problems.append(f"{name}: {module} has no top-level main()")
        elif functions["main"]:
            problems.append(f"{name}: {module}.main must be sync (use asyncio.run)")
    return problems


def graph_contract() -> dict[str, Any]:
    from agent_gateway.core.project_paths import DEFAULT_STATE_DIR
    from agent_gateway.services.graph.constants import (
        ENGINE_VERSION,
        EXTENSIONS,
        SCHEMA_VERSION,
    )

    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "state_dir": DEFAULT_STATE_DIR,
        "languages": sorted(set(EXTENSIONS.values())),
        "extensions": dict(EXTENSIONS),
    }


def data_contract() -> dict[str, Any]:
    from agent_gateway.core.models import (
        DEFAULT_MODEL_ID,
        LEGACY_TAG,
        index_name,
        model_tag,
    )
    from agent_gateway.core.storage import (
        DATA_CONTRACT_SCHEMA_VERSION,
        DATA_FILES,
        MEMORY_SCHEMA_MIGRATIONS,
        MEMORY_SCHEMA_VERSION,
        MEMORY_SNAPSHOT_DIR,
        RETRIEVAL_THRESHOLDS_FILE,
        TOKEN_USAGE_DB,
        TOOL_OUTPUT_DB,
    )
    from agent_gateway.services.memory import snapshot as snapshot_mod
    from agent_gateway.services.memory import store as memory_store
    from agent_gateway.cli.memory_contract import (
        _embedder_section,
        _snapshot_section,
    )

    default_tag = model_tag(DEFAULT_MODEL_ID)
    snapshot_section = _snapshot_section()
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "schema_version": MEMORY_SCHEMA_VERSION,
        "data_contract_schema_version": DATA_CONTRACT_SCHEMA_VERSION,
        "files": [dict(item) for item in DATA_FILES],
        "migrations": [dict(item) for item in MEMORY_SCHEMA_MIGRATIONS],
        "migration_runtime": {
            "memory_schema_version": memory_store.SCHEMA_VERSION,
            "backup_method": "VACUUM INTO",
            "backup_versions": [
                "pre-v4",
                *[
                    str(item["backup"])
                    for item in MEMORY_SCHEMA_MIGRATIONS
                    if item.get("backup") and str(item["backup"]) != "pre-v4"
                ],
            ],
            "sqlite_user_version": MEMORY_SCHEMA_VERSION,
        },
        "qdrant": {
            "stores": {
                "cold": {
                    "id": "cold",
                    "root_env": "QDRANT_PATH",
                    "root_config_key": "memory.qdrantPath",
                    "root_default": "<GATEWAY_HOME>/data/qdrant",
                    "remote_root_env": "QDRANT_URL",
                    "remote_root_config_key": "memory.qdrantUrl",
                    "client": "QdrantClient(path=QDRANT_PATH)",
                    "remote_client": "QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)",
                    "collections": [
                        {
                            "id": "knowledge_base",
                            "naming": "index_name('knowledge_base', tag)",
                            "remote_naming": (
                                "index_name('knowledge_base', tag) + '_' + namespace"
                            ),
                            "legacy_tag_name": "knowledge_base",
                            "tagged_template": "knowledge_base_<tag>",
                            "remote_template": (
                                "knowledge_base_<tag>_t_<slug>_<sha256[:8]>"
                            ),
                            "default_name": "knowledge_base",
                            "patterns": [
                                "knowledge_base",
                                "knowledge_base_<tag>",
                                "knowledge_base_<tag>_t_<slug>_<sha256[:8]>",
                            ],
                        }
                    ],
                },
                "hot": {
                    "id": "hot",
                    "root_env": "MEM0_QDRANT_PATH (derived)",
                    "root_derivation": "<QDRANT_PATH>/<index_name('mem0', tag)>",
                    "legacy_root": "<QDRANT_PATH>/mem0",
                    "tagged_root_template": "<QDRANT_PATH>/mem0_<tag>",
                    "remote_root_env": "QDRANT_URL",
                    "remote_root_config_key": "memory.qdrantUrl",
                    "client": "QdrantClient(path=MEM0_QDRANT_PATH)",
                    "remote_client": "QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)",
                    "collections": [
                        {
                            "id": "mem0",
                            "name": "mem0",
                            "naming": "mem0 (fixed hot collection)",
                            "remote_naming": (
                                "index_name('mem0', tag) + '_' + namespace"
                            ),
                            "remote_template": "mem0_<tag>_t_<slug>_<sha256[:8]>",
                            "patterns": [
                                "mem0",
                                "mem0_<tag>_t_<slug>_<sha256[:8]>",
                            ],
                        },
                        {
                            "id": "mem0_archive",
                            "name_template": "<hot>_archive",
                            "suffix": "_archive",
                            "default_name": "mem0_archive",
                            "naming": "archive_collection_name(hot) = hot.collection_name + '_archive'",
                            "same_root_as_hot": True,
                            "patterns": [
                                "mem0_archive",
                                "mem0_<tag>_t_<slug>_<sha256[:8]>_archive",
                            ],
                        },
                    ],
                },
            },
            "shared_service": {
                "modes": ["local", "remote"],
                "enabled_by": {
                    "url_config_key": "memory.qdrantUrl",
                    "api_key_config_key": "memory.qdrantApiKey",
                    "url_env": "QDRANT_URL",
                    "api_key_env": "QDRANT_API_KEY",
                },
                "namespace_rule": (
                    "t_<slug(tenant_id)[:24]>_<sha256(tenant_id + NUL + root)[:8]>"
                ),
                "cold_collection_pattern": (
                    "index_name('knowledge_base', tag) + '_' + namespace"
                ),
                "hot_collection_pattern": ("index_name('mem0', tag) + '_' + namespace"),
                "archive_collection_pattern": "<hot>_archive",
                "snapshot_scope": "current tenant cold/hot collections only",
                "restore_validation": "reject collections outside current tenant",
                "local_lock_applies": False,
            },
            "collection_identities": {
                "legacy": {
                    "tag": LEGACY_TAG,
                    "cold": index_name("knowledge_base", LEGACY_TAG),
                    "hot_root": index_name("mem0", LEGACY_TAG),
                    "hot": "mem0",
                    "archive": "mem0_archive",
                },
                "tagged_template": {
                    "tag": "<tag>",
                    "cold": "knowledge_base_<tag>",
                    "hot_root": "mem0_<tag>",
                    "hot": "mem0",
                    "archive": "mem0_archive",
                },
                "default": {
                    "tag": default_tag,
                    "cold": index_name("knowledge_base", default_tag),
                    "hot_root": index_name("mem0", default_tag),
                    "hot": "mem0",
                    "archive": "mem0_archive",
                },
            },
            "observed_patterns": [
                "knowledge_base*",
                "mem0*",
                "mem0_archive",
                "knowledge_base_*_t_*",
                "mem0_*_t_*",
            ],
            "local_lock": {
                "file": "<qdrant_root>/.lock",
                "exclusive_per_root": True,
                "nested_hot_root": "<QDrant root>/<mem0 root> is a separate lock",
            },
        },
        "embedder": _embedder_section(),
        "snapshots": {
            "relative_dir": MEMORY_SNAPSHOT_DIR,
            "under": "GATEWAY_HOME",
            "manifest_path": f"{MEMORY_SNAPSHOT_DIR}/{snapshot_mod.MANIFEST_NAME}",
            "shards_path": f"{MEMORY_SNAPSHOT_DIR}/{snapshot_mod.SHARDS_DIR}",
            "schema": snapshot_mod.SNAPSHOT_SCHEMA,
            "schema_version": snapshot_mod.SNAPSHOT_SCHEMA_VERSION,
            "required_manifest_fields": snapshot_section["manifest_required_fields"],
            "collections_field_requirements": [
                "store",
                "name",
                "vector_config",
                "point_count",
                "expected_point_count",
                "shards",
            ],
            "host_validation_fields": snapshot_section["host_validation"]["fields"],
            "host_validation_errors": snapshot_section["host_validation"]["errors"],
            "rebuild_entry": snapshot_section["host_validation"]["rebuild_entry"],
            "error_codes": sorted(
                code
                for code in snapshot_section["error_codes"]
                if code.startswith("snapshot_")
            ),
            "archive": True,
            "offline_cli": snapshot_section["cli"],
            "server_endpoints": {
                "export": "/api/memory/snapshot/export",
                "restore": "/api/memory/snapshot/restore",
            },
        },
        "conventions": {
            "file": "conventions.json",
            "time_format": "UTC RFC3339 milliseconds",
            "error_namespace_memory": "memory",
            "snapshot_error_codes": sorted(
                code
                for code in snapshot_section["error_codes"]
                if code.startswith("snapshot_")
            ),
        },
        "referenced_files": {
            "memory_graph": "memory_graph.sqlite",
            "retrieval_thresholds": RETRIEVAL_THRESHOLDS_FILE,
            "token_usage": TOKEN_USAGE_DB,
            "tool_output": TOOL_OUTPUT_DB,
        },
    }


def prompts_contract() -> dict[str, Any]:
    from agent_gateway.core import prompt_catalog, prompt_loader
    from agent_gateway.core.conventions import (
        TRACE_ID_HEADER,
    )
    from agent_gateway.core import llm_contract
    from agent_gateway.core.l10n import (
        AVAILABLE_LANGUAGES,
        BASELINE_LANG as LOCALE_BASELINE,
    )
    from agent_gateway.llm import client as llm_client

    payload: dict[str, Any] = prompt_catalog.prompts_contract()
    entries = payload["prompts"]
    files = [
        {"key": entry["key"], "language": lang, "sha256": digest}
        for entry in entries
        for lang, digest in sorted((entry.get("file_sha256") or {}).items())
    ]
    groups = list(prompt_catalog.PROMPT_GROUPS)
    return {
        "package": payload["package"],
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "baseline_language": prompt_catalog.BASELINE_LANG,
        "groups": groups,
        "group_metadata": payload["group_metadata"],
        "prompts": entries,
        "files": files,
        "loader": {
            "builtin_root": "agent_gateway/prompts/<lang>/<feature>.md",
            "builtin_languages": sorted(
                path.name
                for path in prompt_catalog.PROMPTS_ROOT.iterdir()
                if path.is_dir()
            ),
            "override_dir": "<GATEWAY_HOME>/prompts",
            "host_override_dir": "$GATEWAY_HOME/prompts/ (host config root)",
            "override_root": {
                "resolution": "data_dir()/prompts = GATEWAY_HOME/prompts",
                "host_example": "$GATEWAY_HOME/prompts/ (host config root)",
                "standalone_default": "~/.config/agent-gateway/prompts",
                "language_independent": True,
                "file_pattern": "<feature>.md",
            },
            "priority": [
                "override:<override_root>/<feature>.md (language-independent)",
                "builtin:<current_lang>/<feature>.md",
                "builtin:zh-Hans/<feature>.md (fallback)",
            ],
            "feature_name_pattern": prompt_loader._FEATURE_RE.pattern,
            "fallback_language": prompt_loader.FALLBACK_LANG,
            "language_source": "GATEWAY_LANG -> l10n.resolved_language -> zh-Hans",
            "front_matter": {
                "required": ["name", "group", "placeholders", "json_keys"],
                "group_values": groups,
                "name_must_equal_feature": True,
                "placeholders_must_match_body": True,
                "json_keys": "output keys checked by missing_json_keys",
            },
            "rendering": "one-shot placeholder replacement; unknown braces kept verbatim",
            "invalid_override": "log error and fall back to builtin candidate",
            "missing_all": "PromptLoadError",
            "cache": {
                "scope": "process-local dict keyed by feature",
                "reload_endpoint": {
                    "path": "/api/prompts/reload",
                    "method": "POST",
                    "response": {
                        "ok": "boolean",
                        "cleared": "integer",
                    },
                    "effect": "clear_cache() drops cached templates",
                },
            },
            "conventions_ref": "conventions.json response_envelopes",
        },
        "llm": {
            "module": "agent_gateway.llm.client",
            "api_formats": [llm_client.API_OPENAI, llm_client.API_ANTHROPIC],
            "anthropic_version": llm_client.ANTHROPIC_VERSION,
            "default_target": {
                "endpoint": "http://127.0.0.1:<proxy_port>/raw/v1/chat/completions",
                "model": "<SUMMARY_MODEL>",
                "api_format": llm_client.API_OPENAI,
                "routing": "local model proxy exact model/alias match; unknown model rejected",
            },
            "headers": {
                "openai": {
                    "content-type": "application/json",
                    "internal_route": llm_contract.INTERNAL_ROUTE_HEADER,
                    "internal_route_value": llm_contract.INTERNAL_ROUTE_STRICT,
                    "internal_token": llm_contract.INTERNAL_TOKEN_HEADER,
                },
                "anthropic": {
                    "anthropic-version": llm_client.ANTHROPIC_VERSION,
                    "content-type": "application/json",
                },
            },
            "system_prompt_folding": {
                "system_prompts_delimiter": llm_contract.SYSTEM_PROMPTS_DELIMITER,
                "content_delimiter": llm_contract.CONTENT_DELIMITER,
                "format": llm_contract.SYSTEM_PROMPT_FOLD_FORMAT,
                "system_empty": "content only",
                "messages": [{"role": "user", "content": "composed prompt"}],
            },
            "request": {
                "messages_role": "user",
                "fields": [
                    "model",
                    "messages",
                    "temperature",
                    "max_tokens",
                    "thinking",
                    "reasoning_effort",
                    "extra_body",
                ],
                "disable_thinking": {
                    "thinking": {"type": "disabled"},
                    "reasoning_effort": "none (openai only)",
                },
            },
            "response": {
                "anthropic": "content[0].text; stop_reason=length -> truncated",
                "openai": "choices[0].message.content; finish_reason=length -> truncated",
            },
            "timeouts": {
                "default_seconds": llm_client.DEFAULT_SYNC_TIMEOUT,
                "connect_seconds": llm_client.DEFAULT_CONNECT_TIMEOUT,
            },
            "retry": {
                "max_attempts": llm_contract.MAX_RETRY_ATTEMPTS,
                "base_delay_seconds": llm_contract.DEFAULT_RETRY_DELAY,
                "scope": "background callers only",
                "retryable_kinds": sorted(llm_contract.RETRYABLE_KINDS),
            },
            "failure_kinds": list(llm_contract.LLM_FAILURE_KINDS),
            "status_classification": {
                "auth": list(llm_contract.HTTP_STATUS_AUTH),
                "quota": list(llm_contract.HTTP_STATUS_QUOTA),
                "rate_limit": list(llm_contract.HTTP_STATUS_RATE_LIMIT),
                "server": {
                    "min": llm_contract.HTTP_STATUS_SERVER_MIN,
                    "max": llm_contract.HTTP_STATUS_SERVER_MAX,
                },
                "default": llm_contract.HTTP_STATUS_DEFAULT_KIND,
            },
            "logs": {
                "events": [
                    "llm_call_ok",
                    "llm_call_retry",
                    "llm_call_failed",
                    "llm_not_configured",
                ],
                "fields": [
                    "timestamp",
                    "msg",
                    "label",
                    "kind",
                    "status",
                    "error",
                    "attempt",
                    "attempts",
                    "duration_ms",
                    "delay_ms",
                    "retryable",
                ],
            },
            "conventions_ref": "conventions.json",
        },
        "locales": {
            "dir": "agent_gateway/locales/<lang>.json",
            "format": "flat {key: text} JSON object",
            "available_languages": list(AVAILABLE_LANGUAGES),
            "baseline_language": LOCALE_BASELINE,
            "normalization": [
                "exact",
                "zh-* family -> zh-Hans",
                "en",
                "baseline",
            ],
            "placeholder_grammar": "{name}, {name:d}, {name:.Nf}",
        },
        "conventions": {
            "file": "conventions.json",
            "trace_header": TRACE_ID_HEADER,
            "response_envelopes": True,
            "time_format": "UTC RFC3339 milliseconds",
        },
    }


def manifest() -> dict[str, Any]:
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "contracts": [
            {"name": name, "file": filename, "contract_version": CONTRACT_VERSION}
            for name, filename in CONTRACT_FILES
        ],
    }


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def export(dest: Path | None = None) -> Path:
    """Write the cross-repo contract JSON files into `dest`."""
    problems = check_entries()
    if problems:
        raise SystemExit("entry contract broken:\n" + "\n".join(problems))
    from agent_gateway.cli.maintenance_contract import build as maintenance_build

    target = dest or (Path.cwd() / "contracts")
    target.mkdir(parents=True, exist_ok=True)
    payloads = {
        "env": {
            "package": "agent-gateway",
            "contract_version": CONTRACT_VERSION,
            "env": collect_env_names(),
        },
        "entries": {
            "package": "agent-gateway",
            "contract_version": CONTRACT_VERSION,
            "entries": ENTRIES,
        },
        "graph": graph_contract(),
        "data": data_contract(),
        "prompts": prompts_contract(),
        "conventions": conventions_contract(),
        "config": config_schema_contract(),
        "api": api_contract(),
        "tools": tools_contract(),
        "graph-protocol": graph_protocol_contract(),
        "runtime": runtime_contract(),
        "memory": memory_contract(),
        "proxy": proxy_contract(),
        "quality": quality_contract(),
        "summarize": summarize_contract(),
        "mesh": mesh_contract(),
        "observability": observability_contract(),
        "storage": storage_contract(),
        "maintenance": maintenance_build(),
    }
    for name, filename in CONTRACT_FILES:
        _write_json(target / filename, payloads[name])
    _write_json(target / "manifest.json", manifest())
    return target


def check_contracts(contracts_dir: Path | None = None) -> list[str]:
    """Compare committed contracts byte-for-byte with a fresh export.

    Returns a list of human-readable differences; empty means in sync.
    Never writes to `contracts_dir`.
    """
    committed = (
        Path(contracts_dir) if contracts_dir is not None else REPO_ROOT / "contracts"
    )
    expected_names = [filename for _, filename in CONTRACT_FILES] + ["manifest.json"]
    with tempfile.TemporaryDirectory() as tmp:
        fresh = export(Path(tmp))
        differences: list[str] = []
        for filename in expected_names:
            expected_path = fresh / filename
            actual_path = committed / filename
            if not actual_path.is_file():
                differences.append(f"missing: {filename}")
            elif actual_path.read_bytes() != expected_path.read_bytes():
                differences.append(f"differs: {filename}")
        if committed.is_dir():
            for path in sorted(committed.iterdir()):
                if path.is_file() and path.name not in expected_names:
                    differences.append(f"unexpected: {path.name}")
        else:
            differences.append(f"missing directory: {committed}")
        return differences
