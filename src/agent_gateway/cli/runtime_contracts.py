"""Graph indexer protocol and process runtime state contracts."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.observability import event_fields
from agent_gateway.core.conventions import (
    CONFIG_FILE_ENV,
    CONFIG_FILE_NAME,
    CONTRACT_VERSION,
    DEFAULT_GATEWAY_CACHE,
    DEFAULT_GATEWAY_HOME,
    GATEWAY_CACHE_ENV,
    GATEWAY_HOME_ENV,
    HEALTH_STATUSES,
    HEALTH_STATUS_OK,
    INDEXER_TRACE_PATTERN,
    MCP_SERVICE_NAME,
    MESH_GATEWAY_NAME,
    ERROR_NAMESPACES,
    TRACE_ID_HEADER,
)
from agent_gateway.core.daemon import (
    SERVICE_GATEWAY_EDGE,
    SERVICE_MEMORY_WORKER,
    SERVICE_PROXY,
    SERVICE_SCHEDULER_WORKER,
)
from agent_gateway.core.project_paths import (
    DEFAULT_STATE_DIR,
    GRAPH_DB,
    PROJECT_CONFIG,
)
from agent_gateway.core.storage import RUNTIME_DIR
from agent_gateway.services.graph.constants import (
    ENGINE_VERSION,
    EXTENSIONS,
    SCHEMA_VERSION,
)
from agent_gateway.services.graph.indexer_marker import LOCK_NAME, MARKER_NAME

GRAPH_ERROR_CODES = sorted(ERROR_NAMESPACES["graph"])
PROJECT_CONFIG_FILE = PROJECT_CONFIG
GRAPH_LOG_FILE = "graph.log"


def graph_protocol_contract() -> dict[str, Any]:
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "transport": {
            "kind": "jsonl-stdio",
            "encoding": "utf-8",
            "request_unit": "one JSON object per input line",
            "response_unit": "one JSON object per output line",
            "stdout": "protocol responses only",
            "stderr": "diagnostics/logs",
            "blank_lines": "ignored",
            "trace_id": {
                "field": "trace_id",
                "pattern": INDEXER_TRACE_PATTERN,
                "location": "log line only",
            },
            "log": {
                "file": GRAPH_LOG_FILE,
                "format": "jsonl",
                "fields": list(event_fields("graph_indexer")),
            },
        },
        "engine": {
            "version": ENGINE_VERSION,
            "schema_version": SCHEMA_VERSION,
            "languages": sorted(set(EXTENSIONS.values())),
            "extensions": dict(EXTENSIONS),
            "max_file_bytes": 1024 * 1024,
            "skip_dirs": {
                "hidden_dirs": "any name starting with '.' is skipped",
                "state_dir": DEFAULT_STATE_DIR,
                "note": "legacy host directory skip removed; only .agent-gateway remains",
            },
        },
        "ops": {
            "ping": {
                "request": {
                    "fields": {"op": "ping"},
                },
                "response": {
                    "fields": [
                        "ok",
                        "op",
                        "engine_version",
                        "schema_version",
                        "languages",
                        "pid",
                    ]
                },
            },
            "index_file": {
                "request": {
                    "fields": {
                        "op": "index_file",
                        "root": "string required",
                        "path": "string required relative or absolute inside root",
                        "lang": "string optional explicit parser language",
                        "content_hash": "string optional sha1 hex",
                        "force": "boolean optional; false skips unchanged hash",
                    }
                },
                "response": {
                    "variants": {
                        "indexed": [
                            "ok",
                            "path",
                            "lang",
                            "symbols",
                            "edges",
                            "unresolved",
                        ],
                        "unchanged": ["ok", "path", "unchanged"],
                        "skipped": ["ok", "path", "skipped", "reason"],
                        "skipped_large": [
                            "ok",
                            "path",
                            "skipped",
                            "reason",
                        ],
                    },
                    "symbol_fields": [
                        "name",
                        "kind",
                        "signature",
                        "start_line",
                        "end_line",
                    ],
                },
            },
            "index_batch": {
                "request": {
                    "fields": {
                        "op": "index_batch",
                        "root": "string required",
                        "files": "array<{path,lang?,content_hash?}> required non-empty",
                    }
                },
                "response": {
                    "fields": ["ok", "op", "results"],
                    "item_fields": [
                        "ok",
                        "path",
                        "lang",
                        "symbols",
                        "edges",
                        "unresolved",
                        "skipped",
                        "reason",
                        "error",
                    ],
                },
            },
            "prepare": {
                "request": {
                    "fields": {
                        "op": "prepare",
                        "root": "string required",
                        "paths": "array<string> required",
                    }
                },
                "response": {"fields": ["ok", "op", "count"]},
            },
            "remove_file": {
                "request": {
                    "fields": {
                        "op": "remove_file",
                        "root": "string required",
                        "path": "string required",
                    }
                },
                "response": {"fields": ["ok", "op", "path"]},
            },
            "sync": {
                "request": {"fields": {"op": "sync", "root": "string required"}},
                "response": {
                    "variants": {
                        "rebuilt": [
                            "ok",
                            "op",
                            "stats",
                            "db_path",
                            "elapsed_ms",
                            "failed_files",
                            "partial_parse_files",
                        ],
                        "unchanged": ["ok", "op", "stats", "db_path"],
                    }
                },
            },
            "status": {
                "request": {"fields": {"op": "status", "root": "string required"}},
                "response": {
                    "fields": [
                        "ok",
                        "op",
                        "up_to_date",
                        "db_path",
                        "stats",
                        "meta",
                    ],
                    "missing_db_stats_fields": [
                        "nodes",
                        "edges",
                        "stale",
                        "files",
                        "symbols",
                        "unresolved",
                    ],
                },
            },
        },
        "error_response": {
            "fields": ["ok", "error", "reason", "op", "path"],
            "ok_value": False,
            "error_field": "error is human-readable detail",
            "reason_field": "reason is a registered code in conventions graph namespace",
        },
        "reason_codes": GRAPH_ERROR_CODES,
        "conventions_errors": {"namespace": "graph", "codes": GRAPH_ERROR_CODES},
        "project_config": {
            "file": PROJECT_CONFIG_FILE,
            "location": "<project_root>/.agent-gateway/config.json",
            "role": "declarative read-only project config; state lives under tenant root",
            "encoding": "utf-8",
            "versions": [1, 2],
            "current_version": 2,
            "missing_or_invalid": "missing file returns default silently; invalid content returns default and logs project_config_invalid",
            "hot_reload": "cache key (path, mtime_ns, ctime_ns, size, inode); written files invalidate cache",
            "secret_keys": "token|secret|password|authorization|apiKey|api_key|accessKey|access_key|privateKey|private_key|credential (case-insensitive) rejected; logged as project_config_secret_rejected",
            "v1_compat": "top-level includes/excludes/languages map to graph.*; graph object presence wins over top-level",
            "fields": {
                "version": {"type": "integer", "default": 2},
                "project": {
                    "type": "object",
                    "fields": {"id": "string", "name": "string"},
                },
                "ownership": {
                    "type": "object",
                    "fields": {
                        "tenant": "string",
                        "organization": "string",
                        "department": "string",
                        "owner": "string",
                    },
                },
                "memory": {
                    "type": "object",
                    "fields": {
                        "scope": {"type": "string", "default": "personal"},
                        "retrievalMode": {
                            "type": "string",
                            "enum": ["personal", "authorized", "global"],
                            "default": "personal",
                        },
                    },
                },
                "llm": {
                    "type": "object",
                    "fields": {"providerProfile": "string"},
                },
                "graph": {
                    "type": "object",
                    "fields": {
                        "includes": {
                            "type": "array<string>",
                            "default": [],
                            "syntax": "gitwildmatch",
                            "semantics": "whitelist; empty = include all",
                        },
                        "excludes": {
                            "type": "array<string>",
                            "default": [],
                            "syntax": "gitwildmatch",
                            "semantics": "blacklist; empty = exclude none",
                        },
                        "languages": {
                            "type": "array<string>",
                            "default": [],
                            "fallback_config_key": "graph.languages",
                            "semantics": "case-insensitive language whitelist; empty = all",
                        },
                    },
                },
            },
            "legacy_top_level_fields": ["includes", "excludes", "languages"],
            "unknown_fields": "top-level unknown into ProjectConfig.unknown, nested section unknown into section_unknown; preserved on write",
        },
        "state_dir": {
            "default": DEFAULT_STATE_DIR,
            "tenant_default": "<tenant_root>/projects/<sha256(realpath(project_root))[:16]>",
            "config_key": "graph.stateDir",
            "env_overrides": ["GATEWAY_PROJECT_DIR"],
            "resolution_order": [
                "GATEWAY_PROJECT_DIR",
                "graph.stateDir",
                "tenant_default",
            ],
            "default_semantics": "'.agent-gateway' is a legacy sentinel; the effective default is tenant_default",
            "relative_path": "resolved under tenant_root; escaping paths rejected",
            "absolute_path": "rejected with project_path_denied",
            "files": {
                "graph_db": GRAPH_DB,
                "graph_log": GRAPH_LOG_FILE,
                "indexer_marker": MARKER_NAME,
                "indexer_lock": LOCK_NAME,
                "refresh_lock": "refresh.lock",
            },
            "indexer_marker": {
                "format": {
                    "indexers": [
                        {"pid": "integer", "started_at": "string", "root": "string"}
                    ]
                },
                "atomic_write": "temp file + os.replace",
                "advisory": True,
            },
        },
        "database": {
            "file": GRAPH_DB,
            "meta_keys": [
                "engine_version",
                "schema_version",
                "root",
                "git_head",
                "built_at",
                "updated_at",
                "full_build_elapsed_ms",
            ],
            "stats_fields": [
                "nodes",
                "edges",
                "stale",
                "files",
                "symbols",
                "unresolved",
                "unresolved_external",
                "unresolved_no_binding",
                "unresolved_ambiguous",
            ],
            "diagnostics_fields": [
                "engine_version",
                "schema_version",
                "last_full_elapsed_ms",
                "failed_files",
                "partial_parse_files",
                "unresolved_top",
            ],
            "unresolved_reasons": ["no_binding", "ambiguous", "external"],
        },
        "cli": {
            "graph_index": "agent-gateway graph index --root <path> [--json]",
            "graph_status": "agent-gateway graph status --root <path> [--json]",
            "exit_code": "0 when ok true, 1 otherwise",
        },
    }


def _service_runtime(name: str, entry: str) -> dict[str, Any]:
    suffix = f"{RUNTIME_DIR}/{name}.json"
    return {
        "name": name,
        "module": entry,
        "bootstrap": (
            f'python -c "import sys; from {entry} import main; sys.exit(main())"'
        ),
        "state_file": suffix,
        "state_path_under_home": suffix,
    }


def runtime_contract() -> dict[str, Any]:
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "tenant": {
            "default_tenant_id": "local",
            "id_env": "GATEWAY_TENANT_ID",
            "root_env": "GATEWAY_TENANT_ROOT",
            "user_env": "GATEWAY_USER_ID",
        },
        "paths": {
            "gateway_home": {
                "env": GATEWAY_HOME_ENV,
                "default": DEFAULT_GATEWAY_HOME,
            },
            "gateway_cache": {
                "env": GATEWAY_CACHE_ENV,
                "default": DEFAULT_GATEWAY_CACHE,
            },
            "config_file": {
                "env": CONFIG_FILE_ENV,
                "default": f"<{GATEWAY_HOME_ENV}>/{CONFIG_FILE_NAME}",
            },
            "runtime_dir": f"<GATEWAY_HOME>/{RUNTIME_DIR}",
        },
        "services": {
            "gatewayEdge": {
                "name": SERVICE_GATEWAY_EDGE,
                "module": "agent_gateway.services.edge.server",
                "bootstrap": (
                    'python -c "import sys; from '
                    'agent_gateway.services.edge.server import main; sys.exit(main())"'
                ),
                "state_file": f"{RUNTIME_DIR}/{SERVICE_GATEWAY_EDGE}.json",
                "state_path_under_home": (f"{RUNTIME_DIR}/{SERVICE_GATEWAY_EDGE}.json"),
                "port": {
                    "config_key": "server.mcp.port",
                    "launcher_base_port": 9001,
                    "env": "MCP_PORT",
                    "module_default": 9001,
                },
                "bind": {
                    "config_key": "server.mcp.bind",
                    "default": "127.0.0.1",
                },
                "health_path": "/health",
                "health_url_template": "http://127.0.0.1:{port}/health",
                "health_methods": ["GET"],
                "health_response_fields": {
                    "status": "ok",
                    "service": "string",
                    "ready": "boolean",
                    "components": "object",
                    "memory_network": "object|{error:string}",
                    "quality": "object|{error:string}",
                },
                "health_response_expected": {
                    "status": HEALTH_STATUS_OK,
                    "service": MCP_SERVICE_NAME,
                },
                "ready_signals": {
                    "values": [
                        "Application startup complete",
                        "Uvicorn running on",
                    ],
                    "match": "stderr line contains any value",
                    "contract_note": "uvicorn standard log output; host startup detection convention, not emitted by gateway code",
                },
                "stop_timeout_seconds": 5.0,
            },
            "memoryWorker": {
                "name": SERVICE_MEMORY_WORKER,
                "module": "agent_gateway.services.memory.worker",
                "bootstrap": (
                    'python -c "import sys; from '
                    'agent_gateway.services.memory.worker import main; sys.exit(main())"'
                ),
                "state_file": f"{RUNTIME_DIR}/{SERVICE_MEMORY_WORKER}.json",
                "state_path_under_home": (
                    f"{RUNTIME_DIR}/{SERVICE_MEMORY_WORKER}.json"
                ),
                "transport": "uds",
                "socket": {
                    "path_template": "<tenant_root>/run/memory-worker.sock",
                    "relative_path": f"run/{SERVICE_MEMORY_WORKER}.sock",
                    "lock_path": f"run/{SERVICE_MEMORY_WORKER}.lock",
                    "dir_permissions": "0700",
                    "socket_permissions": "0600",
                },
                "health_method": "health",
                "status_method": "status",
                "ready_signals": {
                    "values": ["memory_worker_ready"],
                    "match": "stderr line contains any value",
                },
                "stop_timeout_seconds": 5.0,
            },
            "schedulerWorker": {
                "name": SERVICE_SCHEDULER_WORKER,
                "module": "agent_gateway.services.scheduler.worker",
                "bootstrap": (
                    'python -c "import sys; from '
                    'agent_gateway.services.scheduler.worker import main; sys.exit(main())"'
                ),
                "state_file": f"{RUNTIME_DIR}/{SERVICE_SCHEDULER_WORKER}.json",
                "state_path_under_home": (
                    f"{RUNTIME_DIR}/{SERVICE_SCHEDULER_WORKER}.json"
                ),
                "transport": "uds",
                "socket": {
                    "path_template": "<tenant_root>/run/scheduler-worker.sock",
                    "relative_path": f"run/{SERVICE_SCHEDULER_WORKER}.sock",
                    "lock_path": f"run/{SERVICE_SCHEDULER_WORKER}.lock",
                    "dir_permissions": "0700",
                    "socket_permissions": "0600",
                },
                "health_method": "health",
                "status_method": "status",
                "ready_signals": {
                    "values": ["scheduler_worker_ready"],
                    "match": "stderr line contains any value",
                },
                "stop_timeout_seconds": 5.0,
            },
            SERVICE_PROXY: {
                **_service_runtime(
                    SERVICE_PROXY,
                    "agent_gateway.services.proxy.token_proxy",
                ),
                "port": {
                    "config_key": "server.proxy.port",
                    "launcher_base_port": 8613,
                    "env": "MODEL_PROXY_PORT",
                    "module_default": 8080,
                },
                "bind": {"default": "127.0.0.1"},
                "health_path": "/health",
                "health_url_template": "http://127.0.0.1:{port}/health",
                "health_methods": ["*"],
                "health_response_fields": {"status": "ok"},
                "health_response_expected": {"status": HEALTH_STATUS_OK},
            },
        },
        "runtime_state": {
            "dir": RUNTIME_DIR,
            "path_template": f"<GATEWAY_HOME>/{RUNTIME_DIR}/{{service}}.json",
            "files": {
                SERVICE_GATEWAY_EDGE: f"{RUNTIME_DIR}/{SERVICE_GATEWAY_EDGE}.json",
                SERVICE_MEMORY_WORKER: f"{RUNTIME_DIR}/{SERVICE_MEMORY_WORKER}.json",
                SERVICE_SCHEDULER_WORKER: (
                    f"{RUNTIME_DIR}/{SERVICE_SCHEDULER_WORKER}.json"
                ),
                SERVICE_PROXY: f"{RUNTIME_DIR}/{SERVICE_PROXY}.json",
            },
            "service_names": [
                SERVICE_GATEWAY_EDGE,
                SERVICE_MEMORY_WORKER,
                SERVICE_SCHEDULER_WORKER,
                SERVICE_PROXY,
            ],
            "fields": {
                "service": {
                    "type": "string",
                    "required": True,
                    "values": [
                        SERVICE_GATEWAY_EDGE,
                        SERVICE_MEMORY_WORKER,
                        SERVICE_SCHEDULER_WORKER,
                        SERVICE_PROXY,
                    ],
                },
                "port": {"type": "integer", "required": False, "min": 1},
                "pid": {"type": "integer", "required": True, "min": 1},
                "startedAt": {
                    "type": "number",
                    "required": True,
                    "unit": "unix_epoch_seconds",
                },
            },
            "extra_fields": "allowed via write_state(..., **extra)",
            "write": {
                "encoding": "utf-8",
                "json_ensure_ascii": False,
                "temp_suffix": ".tmp",
                "atomic_replace": "os.replace",
            },
            "read": {
                "missing_or_invalid": "returns None",
                "non_object": "returns None",
            },
            "clear": "unlink(missing_ok=True) on service shutdown",
        },
        "ports": {
            "resolution_order": [
                "explicit positive integer config key",
                "recorded runtime state with live pid and healthy /health",
                "first available port at or above launcher base port",
            ],
            "state_check": {
                "pid_alive": "os.kill(pid, 0) success or PermissionError",
                "health_timeout_seconds": 0.5,
                "health_url_template": "http://127.0.0.1:{port}/health",
            },
        },
        "fixed_identifiers": {
            "mcp_service": MCP_SERVICE_NAME,
            "gateway_edge_service": SERVICE_GATEWAY_EDGE,
            "role_services": {
                "gatewayEdge": SERVICE_GATEWAY_EDGE,
                "memoryWorker": SERVICE_MEMORY_WORKER,
                "schedulerWorker": SERVICE_SCHEDULER_WORKER,
                "proxy": SERVICE_PROXY,
            },
            "mesh_gateway_name": MESH_GATEWAY_NAME,
            "mesh_gateway_capabilities": ["mesh"],
            "mesh_gateway_health_response": {"ok": True, "gateway": "gateway_id"},
            "proxy_health_has_no_service_field": True,
        },
        "health": {
            "status_enum": list(HEALTH_STATUSES),
            "status_ok": HEALTH_STATUS_OK,
            "conventions_ref": "health",
            "probe": {
                "url_template": "http://127.0.0.1:{port}/health",
                "success": "HTTP 2xx",
                "default_timeout_seconds": 1.5,
                "transport_error": "unhealthy",
            },
            "endpoints": {
                "gatewayEdge": {
                    "path": "/health",
                    "methods": ["GET"],
                    "fields": [
                        "status",
                        "service",
                        "ready",
                        "components",
                        "memory_network",
                        "quality",
                    ],
                    "expected_service": MCP_SERVICE_NAME,
                    "degraded_fields": [
                        "memory_network.error",
                        "quality.error",
                    ],
                },
                "proxy": {
                    "path": "/health",
                    "methods": ["*"],
                    "fields": ["status"],
                },
                "mesh": {
                    "path": "/mesh/health",
                    "methods": ["GET"],
                    "fields": ["ok", "gateway"],
                    "expected_ok": True,
                    "expected_gateway_name": MESH_GATEWAY_NAME,
                    "guarded": True,
                },
            },
        },
        "polling": {
            "launcher_health_timeout_seconds": 90.0,
            "wait_interval_seconds": 0.2,
            "state_fields_polled": ["port", "pid"],
            "health_url_template": "http://127.0.0.1:{port}/health",
            "service_exit": "launcher shuts down remaining services and clears state files",
            "signal_handlers": ["SIGTERM", "SIGINT", "SIGHUP"],
            "trace_header": TRACE_ID_HEADER,
        },
    }
