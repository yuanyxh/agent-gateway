"""Global protocol constants and validation helpers shared across repos."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import StrEnum
from uuid import uuid4

PACKAGE_NAME = "agent-gateway"
CONTRACT_VERSION = 1
ENCODING = "utf-8"
FIELD_STYLE = "snake_case"
JSON_ENSURE_ASCII = False
CONTRACT_JSON_INDENT = 2
CONTRACT_JSON_TRAILING_NEWLINE = True

TIMESTAMP_FORMAT = "YYYY-MM-DDTHH:MM:SS.sssZ"
TIMESTAMP_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"
RFC3339_PARSE_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)
TIMESTAMP_EXAMPLE = "2026-12-21T09:00:00.000Z"

TRACE_ID_PREFIX = "rt_"
TRACE_ID_PATTERN = r"^rt_[0-9]{8}_[0-9]{6}_[0-9a-f]{6}$"
TRACE_ID_HEADER = "X-Trace-Id"
GRAPH_TOOL_TRACE_PATTERN = r"^(?:gl|gi)_[0-9]{8}_[0-9a-f]{8}$"
INDEXER_TRACE_PATTERN = r"^[0-9a-f]{16}$"
EPISODE_ID_PATTERN = r"^ep_[0-9]{8}_[0-9a-f]{8}$"
MESSAGE_ID_PATTERN = r"^[0-9a-f]{32}$"
SERVICE_ID_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
URL_ID_PATTERN = r"^[0-9a-f]{16}$"
GATEWAY_ID_PREFIX = "gw-"
MCP_SERVICE_NAME = "mino-brain"
MCP_ALWAYS_LOAD_META: dict[str, bool] = {"anthropic/alwaysLoad": True}
MCP_ALWAYS_LOAD_TOOLS: frozenset[str] = frozenset(
    {
        "project_lookup",
        "recall",
        "remember",
        "project_impact",
        "remember_batch",
        "websearch_engine",
        "tool_resource",
        "read_url",
        "service_send",
        "service_inbox",
        "service_list",
    }
)
MESH_GATEWAY_NAME = "agent-gateway"
DEFAULT_EDGE_PORT = 9001
DEFAULT_PROXY_PORT = 8613

ERROR_INVALID_REQUEST = "invalid_request"
ERROR_INTERNAL = "internal_error"
ERROR_LLM_UNAVAILABLE = "llm_unavailable"
ERROR_DISABLED = "disabled"
ERROR_EMPTY_TEXT = "empty_text"
ERROR_EMPTY_ITEMS = "empty_items"
ERROR_UNKNOWN_PROFILE = "unknown_profile"
ERROR_TOO_MANY_ITEMS = "too_many_items"
ERROR_TOO_MANY_CHARS = "too_many_chars"
ERROR_LLM_TIMEOUT = "llm_timeout"
ERROR_INVALID_RESPONSE = "invalid_response"
ERROR_TRUNCATED_RESPONSE = "truncated_response"
ERROR_DEADLINE_EXCEEDED = "deadline_exceeded"
ERROR_CIRCUIT_OPEN = "circuit_open"
ERROR_NO_ENGINE = "no_engine"
ERROR_CAPABILITY_UNSUPPORTED = "capability_unsupported"
ERROR_BUDGET_EXCEEDED = "budget_exceeded"

ERROR_INVALID_CARD = "invalid_card"
ERROR_INVALID_MESSAGE = "invalid_message"
ERROR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERROR_TARGET_UNKNOWN = "target_unknown"
ERROR_TARGET_OFFLINE = "target_offline"
ERROR_PEER_UNREACHABLE = "peer_unreachable"
ERROR_DELIVERY_FAILED = "delivery_failed"
ERROR_REGISTRY_FULL = "registry_full"
ERROR_UNAUTHORIZED = "unauthorized"
ERROR_INVALID_TOKEN = "invalid_token"
ERROR_SCOPE_INVALID = "scope_invalid"
ERROR_SCOPE_FORBIDDEN = "scope_forbidden"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_CROSS_SCOPE_DENIED = "cross_scope_denied"
ERROR_PROMOTION_DENIED = "promotion_denied"
ERROR_PROJECT_PATH_DENIED = "project_path_denied"
ERROR_PROJECT_CONFIG_INVALID = "project_config_invalid"
ERROR_INVALID_ORIGIN = "invalid_origin"
ERROR_INVALID_HOST = "invalid_host"
ERROR_MESH_DISABLED = "mesh_disabled"

ERROR_INVALID_URL = "invalid_url"
ERROR_UNSUPPORTED_FORMAT = "unsupported_format"
ERROR_UNSUPPORTED_SITE = "unsupported_site"
ERROR_PAYWALL = "paywall"
ERROR_HTTP_ERROR = "http_error"
ERROR_HTTP_401 = "http_401"
ERROR_HTTP_403 = "http_403"
ERROR_HTTP_404 = "http_404"
ERROR_HTTP_410 = "http_410"
ERROR_HTTP_429 = "http_429"
ERROR_NETWORK_SSL = "network_ssl"
ERROR_NETWORK_ERROR = "network_error"
ERROR_FETCH_FAILED = "fetch_failed"
ERROR_RENDERER_UNAVAILABLE = "renderer_unavailable"
ERROR_RENDER_TIMEOUT = "render_timeout"
ERROR_RENDER_FAILED = "render_failed"
ERROR_ALL_TIERS_FAILED = "all_tiers_failed"
ERROR_EMPTY_CONTENT = "empty_content"
ERROR_LOGIN_SHELL = "login_shell"
ERROR_BLOCKED = "blocked"
ERROR_UNKNOWN = "unknown"

ERROR_BAD_REQUEST = "bad_request"
ERROR_ROOT_NOT_FOUND = "root_not_found"
ERROR_PATH_OUTSIDE_ROOT = "path_outside_root"
ERROR_UNSUPPORTED_LANGUAGE = "unsupported_language"
ERROR_FILE_NOT_FOUND = "file_not_found"
ERROR_CONTENT_HASH_MISMATCH = "content_hash_mismatch"
ERROR_PARSE_FAILED = "parse_failed"
ERROR_UNKNOWN_OP = "unknown_op"
ERROR_SKIPPED_LARGE = "skipped_large"
ERROR_ANCHOR_NOT_FOUND = "anchor_not_found"
ERROR_CONTRACT_VERSION_MISMATCH = "contract_version_mismatch"

ERROR_SNAPSHOT_LOCKED = "snapshot_locked"
ERROR_SNAPSHOT_TIMEOUT = "snapshot_timeout"
ERROR_SNAPSHOT_MISSING_DIR = "snapshot_missing_dir"
ERROR_SNAPSHOT_INVALID_MANIFEST = "snapshot_invalid_manifest"
ERROR_SNAPSHOT_EMBEDDER_MISMATCH = "snapshot_embedder_mismatch"
ERROR_SNAPSHOT_POINT_MISMATCH = "snapshot_point_mismatch"
ERROR_SNAPSHOT_QUOTA_EXCEEDED = "snapshot_quota_exceeded"
ERROR_SNAPSHOT_INVALID_STATE = "snapshot_invalid_state"
ERROR_SNAPSHOT_INCOMPLETE = "snapshot_incomplete"

ERROR_PROXY_NOT_CONFIGURED = "proxy_not_configured"
ERROR_UPSTREAM_ERROR = "upstream_error"
ERROR_MODEL_NOT_ROUTED = "model_not_routed"

ERROR_IPC_TIMEOUT = "ipc_timeout"
ERROR_IPC_CANCELLED = "ipc_cancelled"
ERROR_IPC_PAYLOAD_TOO_LARGE = "ipc_payload_too_large"
ERROR_IPC_OVERLOADED = "overloaded"
ERROR_IPC_WORKER_UNAVAILABLE = "worker_unavailable"
ERROR_IPC_TENANT_INVALID = "tenant_invalid"
ERROR_IPC_PROTOCOL_ERROR = "ipc_protocol_error"

IPC_ERROR_CODES: tuple[str, ...] = (
    ERROR_IPC_TIMEOUT,
    ERROR_IPC_CANCELLED,
    ERROR_IPC_PAYLOAD_TOO_LARGE,
    ERROR_IPC_OVERLOADED,
    ERROR_IPC_WORKER_UNAVAILABLE,
    ERROR_IPC_TENANT_INVALID,
    ERROR_IPC_PROTOCOL_ERROR,
)

_IPC_STATUS = {
    ERROR_IPC_TIMEOUT: 504,
    ERROR_IPC_CANCELLED: 499,
    ERROR_IPC_PAYLOAD_TOO_LARGE: 413,
    ERROR_IPC_OVERLOADED: 503,
    ERROR_IPC_WORKER_UNAVAILABLE: 503,
    ERROR_IPC_TENANT_INVALID: 400,
    ERROR_IPC_PROTOCOL_ERROR: 400,
}

_ERROR_HTTP_200 = 200
_MESH_STATUS = {
    ERROR_INVALID_CARD: 400,
    ERROR_INVALID_MESSAGE: 400,
    ERROR_PAYLOAD_TOO_LARGE: 413,
    ERROR_UNAUTHORIZED: 401,
    ERROR_TARGET_UNKNOWN: 404,
    ERROR_TARGET_OFFLINE: 409,
    ERROR_REGISTRY_FULL: 409,
    ERROR_PEER_UNREACHABLE: 502,
    ERROR_DELIVERY_FAILED: 500,
    ERROR_INVALID_ORIGIN: 403,
    ERROR_INVALID_HOST: 421,
    ERROR_MESH_DISABLED: None,
}

#: Namespaced error-code registry; values are stable across repositories.
ERROR_NAMESPACES: dict[str, dict[str, dict[str, int | None]]] = {
    "rest": {
        ERROR_RATE_LIMITED: {"http_status": 429},
        ERROR_INVALID_REQUEST: {"http_status": _ERROR_HTTP_200},
        ERROR_INTERNAL: {"http_status": _ERROR_HTTP_200},
        ERROR_LLM_UNAVAILABLE: {"http_status": _ERROR_HTTP_200},
        ERROR_CONTRACT_VERSION_MISMATCH: {"http_status": 400},
    },
    "auth": {
        ERROR_UNAUTHORIZED: {"http_status": 401},
        ERROR_INVALID_TOKEN: {"http_status": 401},
    },
    "scope": {
        ERROR_SCOPE_INVALID: {"http_status": 400},
        ERROR_SCOPE_FORBIDDEN: {"http_status": 403},
        ERROR_CROSS_SCOPE_DENIED: {"http_status": 403},
        ERROR_PROMOTION_DENIED: {"http_status": 403},
    },
    "project": {
        ERROR_PROJECT_PATH_DENIED: {"http_status": 403},
        ERROR_PROJECT_CONFIG_INVALID: {"http_status": 400},
    },
    "mesh": {code: {"http_status": status} for code, status in _MESH_STATUS.items()},
    "ipc": {code: {"http_status": _IPC_STATUS[code]} for code in IPC_ERROR_CODES},
    "quality": {
        code: {"http_status": _ERROR_HTTP_200}
        for code in (
            ERROR_DISABLED,
            ERROR_EMPTY_TEXT,
            ERROR_EMPTY_ITEMS,
            ERROR_UNKNOWN_PROFILE,
            ERROR_TOO_MANY_ITEMS,
            ERROR_TOO_MANY_CHARS,
            ERROR_LLM_UNAVAILABLE,
            ERROR_LLM_TIMEOUT,
            ERROR_INVALID_RESPONSE,
            ERROR_TRUNCATED_RESPONSE,
            ERROR_DEADLINE_EXCEEDED,
            ERROR_CIRCUIT_OPEN,
            ERROR_NO_ENGINE,
            ERROR_INTERNAL,
        )
    },
    "read": {
        code: {"http_status": _ERROR_HTTP_200}
        for code in (
            ERROR_INVALID_URL,
            ERROR_UNSUPPORTED_FORMAT,
            ERROR_UNSUPPORTED_SITE,
            ERROR_PAYWALL,
            ERROR_HTTP_ERROR,
            ERROR_HTTP_401,
            ERROR_HTTP_403,
            ERROR_HTTP_404,
            ERROR_HTTP_410,
            ERROR_HTTP_429,
            ERROR_NETWORK_SSL,
            ERROR_NETWORK_ERROR,
            ERROR_FETCH_FAILED,
            ERROR_RENDERER_UNAVAILABLE,
            ERROR_RENDER_TIMEOUT,
            ERROR_RENDER_FAILED,
            ERROR_ALL_TIERS_FAILED,
            ERROR_EMPTY_CONTENT,
            ERROR_LOGIN_SHELL,
            ERROR_BLOCKED,
            ERROR_UNKNOWN,
        )
    },
    "graph": {
        code: {"http_status": None}
        for code in (
            ERROR_BAD_REQUEST,
            ERROR_ROOT_NOT_FOUND,
            ERROR_PATH_OUTSIDE_ROOT,
            ERROR_UNSUPPORTED_LANGUAGE,
            ERROR_FILE_NOT_FOUND,
            ERROR_CONTENT_HASH_MISMATCH,
            ERROR_PARSE_FAILED,
            ERROR_UNKNOWN_OP,
            ERROR_SKIPPED_LARGE,
            ERROR_INTERNAL,
        )
    },
    "memory": {
        ERROR_ANCHOR_NOT_FOUND: {"http_status": None},
        ERROR_SNAPSHOT_LOCKED: {"http_status": 409},
        ERROR_SNAPSHOT_TIMEOUT: {"http_status": 504},
        ERROR_SNAPSHOT_MISSING_DIR: {"http_status": 404},
        ERROR_SNAPSHOT_INVALID_MANIFEST: {"http_status": 400},
        ERROR_SNAPSHOT_EMBEDDER_MISMATCH: {"http_status": 409},
        ERROR_SNAPSHOT_POINT_MISMATCH: {"http_status": 409},
        ERROR_SNAPSHOT_QUOTA_EXCEEDED: {"http_status": 413},
        ERROR_SNAPSHOT_INVALID_STATE: {"http_status": 409},
        ERROR_SNAPSHOT_INCOMPLETE: {"http_status": 409},
    },
    "proxy": {
        ERROR_PROXY_NOT_CONFIGURED: {"http_status": 503},
        ERROR_UPSTREAM_ERROR: {"http_status": 502},
        ERROR_MODEL_NOT_ROUTED: {"http_status": 400},
    },
    "summarize": {
        code: {"http_status": None}
        for code in (
            "config",
            "fetch_memory",
            "write",
            "cold_sync",
            "cold_sync_dead_letter",
            "aggregate_json",
            "prompt_json_parse",
            "prompt_json_miss",
            "rules_json",
            "rules_llm",
            "refine_fallback",
            "refine_gen",
            "refine_judge",
            "refine_judge_json",
            "refine_keyword",
            "refine_keyword_dead_letter",
            "git_add",
            "git_commit",
            "git_timeout",
            "git_error",
            "unknown",
        )
    },
    "protocol": {
        ERROR_CONTRACT_VERSION_MISMATCH: {"http_status": 400},
    },
    "storage": {
        ERROR_CAPABILITY_UNSUPPORTED: {"http_status": 400},
        ERROR_BUDGET_EXCEEDED: {"http_status": 400},
        ERROR_INVALID_REQUEST: {"http_status": 400},
        ERROR_SCOPE_INVALID: {"http_status": 400},
    },
    "maintenance": {
        "lock_busy": {"http_status": 409},
        "cursor_invalid": {"http_status": 400},
        "phase_failed": {"http_status": 500},
        ERROR_BUDGET_EXCEEDED: {"http_status": 400},
        "state_corrupt": {"http_status": 500},
    },
}

MESH_ERROR_HTTP_STATUS: dict[str, int | None] = {
    code: ERROR_NAMESPACES["mesh"][code]["http_status"] for code in _MESH_STATUS
}


class HealthStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"


HEALTH_STATUSES = tuple(item.value for item in HealthStatus)
HEALTH_STATUS_OK = HealthStatus.OK.value
HEALTH_STATUS_DEGRADED = HealthStatus.DEGRADED.value
HEALTH_STATUS_FIELD = "status"
HEALTH_ERROR_FIELD = "error"
HEALTH_SERVICE_FIELD = "service"
HEALTH_GATEWAY_FIELD = "gateway"

TOOL_STATUS_OK = "ok"
TOOL_STATUS_NO_MATCH = "no_match"
TOOL_STATUS_ERROR = "error"

CONFIG_PRIORITY = ("env", "yaml", "default")
CONFIG_FILE_ENV = "GATEWAY_CONFIG"
CONFIG_FILE_NAME = "agent-gateway.yaml"
GATEWAY_HOME_ENV = "GATEWAY_HOME"
GATEWAY_CACHE_ENV = "GATEWAY_CACHE"
DEFAULT_GATEWAY_HOME = "~/.config/agent-gateway"
DEFAULT_GATEWAY_CACHE = "~/.cache/agent-gateway"

PAGINATION_MIN_LIMIT = 1
PAGINATION_MIN_OFFSET = 0
TRUNCATED_BY_VALUES = ("chars", "limit", "scan", "has_more")
TRUNCATION_FIELD = "truncated"
TRUNCATION_REASON_FIELD = "truncated_by"

TraceIdPattern = re.compile(TRACE_ID_PATTERN)
Rfc3339ParsePattern = re.compile(RFC3339_PARSE_PATTERN)


class ContractVersionError(ValueError):
    def __init__(self, value: object, expected: int = CONTRACT_VERSION):
        self.code = ERROR_CONTRACT_VERSION_MISMATCH
        self.value = value
        self.expected = expected
        super().__init__(
            f"contract_version mismatch: got {value!r}, expected {expected}"
        )


def error_http_status(code: str, namespace: str | None = None) -> int | None:
    if namespace is not None:
        spec = ERROR_NAMESPACES.get(namespace, {}).get(code)
        if spec is None:
            raise KeyError(f"unknown error code {code!r} in namespace {namespace!r}")
        return spec["http_status"]
    statuses = {
        spec["http_status"]
        for codes in ERROR_NAMESPACES.values()
        for key, spec in codes.items()
        if key == code and spec["http_status"] is not None
    }
    if len(statuses) == 1:
        return statuses.pop()
    if len(statuses) > 1:
        raise ValueError(f"ambiguous error code {code!r}; pass namespace")
    known = any(code in codes for codes in ERROR_NAMESPACES.values())
    if not known:
        raise KeyError(f"unknown error code {code!r}")
    return None


def is_registered_error(code: str, namespace: str | None = None) -> bool:
    if namespace is not None:
        return code in ERROR_NAMESPACES.get(namespace, {})
    return any(code in codes for codes in ERROR_NAMESPACES.values())


def success_envelope(**fields: object) -> dict[str, object]:
    payload: dict[str, object] = {"ok": True}
    payload.update(fields)
    return payload


def error_envelope(
    code: str, *, detail: str = "", **fields: object
) -> dict[str, object]:
    if not isinstance(code, str) or not code:
        raise ValueError("error code must be a non-empty string")
    payload: dict[str, object] = {"ok": False, "error_code": code}
    if detail:
        payload["detail"] = detail
    payload.update(fields)
    return payload


def check_contract_version(value: object, expected: int = CONTRACT_VERSION) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value != expected:
        raise ContractVersionError(value, expected)
    return expected


def format_utc_timestamp(moment: datetime | None = None) -> str:
    current = moment or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    return f"{current:%Y-%m-%dT%H:%M:%S}.{current.microsecond // 1000:03d}Z"


def parse_utc_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty string")
    text = value.strip()
    if not Rfc3339ParsePattern.match(text):
        raise ValueError(f"timestamp must be RFC3339 with timezone: {value!r}")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc)


def new_trace_id(moment: datetime | None = None) -> str:
    now = moment or datetime.now()
    return f"{TRACE_ID_PREFIX}{now:%Y%m%d_%H%M%S}_{uuid4().hex[:6]}"


def is_valid_trace_id(value: object) -> bool:
    return isinstance(value, str) and bool(TraceIdPattern.match(value))


def validate_trace_id(value: object) -> str:
    if not is_valid_trace_id(value):
        raise ValueError(f"invalid trace_id: {value!r}")
    return str(value)


def validate_pagination(
    limit: int,
    offset: int = 0,
    *,
    max_limit: int | None = None,
) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ValueError("offset must be an integer")
    if limit < PAGINATION_MIN_LIMIT:
        raise ValueError(f"limit must be >= {PAGINATION_MIN_LIMIT}")
    if max_limit is not None and limit > max_limit:
        raise ValueError(f"limit must be <= {max_limit}")
    if offset < PAGINATION_MIN_OFFSET:
        raise ValueError(f"offset must be >= {PAGINATION_MIN_OFFSET}")
    return limit, offset


def validate_truncation(truncated: bool, truncated_by: str | None = None) -> bool:
    if not isinstance(truncated, bool):
        raise ValueError("truncated must be a boolean")
    if truncated_by is not None:
        if truncated_by not in TRUNCATED_BY_VALUES:
            raise ValueError(f"invalid truncated_by: {truncated_by!r}")
        if not truncated:
            raise ValueError("truncated_by requires truncated=true")
    return truncated


DOMAIN_STATUSES: dict[str, list[str]] = {
    "memory_lifecycle": ["active", "superseded", "archived", "deleted"],
    "mesh_service": ["offline", "starting", "ready", "pending", "busy", "blocked"],
    "mesh_message_kind": ["notify", "task", "reply", "control"],
    "quality_log": ["cached", "error", "short_circuit", "degraded", "ok"],
    "retrieval_verdict": ["ok", "weak_match", "no_match", "empty"],
    "search_engine": [
        "ok",
        "failed",
        "parse_failed",
        "cooldown",
        "skipped_budget",
        "unknown_engine",
    ],
    "graph_tool": ["ok", "no_match", "error"],
    "read_attempt": ["ok", "thin", "shell", "empty", "paywall", "failed", "truncated"],
    "snapshot_status": ["incomplete", "complete", "failed"],
    "snapshot_restore_status": ["validated", "restored"],
    "schedule_run_status": [
        "idle",
        "running",
        "ok",
        "timeout",
        "error",
        "skipped",
        "disabled",
    ],
    "replay_stopped": [
        "done",
        "budget",
        "time",
        "disabled",
        "no_llm",
        "daily_budget",
    ],
    "summarize_refine_status": [
        "ok",
        "kw_fail",
        "kw_empty",
        "kw_dead_letter",
        "gen_fail",
        "too_short",
        "too_low_quality",
        "dup_skip",
        "new",
        "merge",
        "topic_merged",
        "topic_blocked",
        "fallback_merge",
        "fallback_dropped",
    ],
}


HEALTH_QUALITY_FIELDS = [
    "enabled",
    "profiles",
    "llm_configured",
    "cache_enabled",
    "store_ok",
    "store_error",
    "circuit_open",
]


def conventions_contract() -> dict[str, object]:
    from agent_gateway.core.observability import (
        CONVENTIONS_LOGGING_EVENTS,
        TABLE_FIELDS,
        event_fields,
    )

    return {
        "package": PACKAGE_NAME,
        "contract_version": CONTRACT_VERSION,
        "naming": {
            "package": PACKAGE_NAME,
            "field_style": FIELD_STYLE,
            "encoding": ENCODING,
            "json": {
                "ensure_ascii": JSON_ENSURE_ASCII,
                "tool_output": "json.dumps(obj, ensure_ascii=False)",
                "contract_file": {
                    "indent": CONTRACT_JSON_INDENT,
                    "ensure_ascii": JSON_ENSURE_ASCII,
                    "trailing_newline": CONTRACT_JSON_TRAILING_NEWLINE,
                },
            },
        },
        "version_negotiation": {
            "contract_version": CONTRACT_VERSION,
            "mismatch": {
                "reject": True,
                "error_code": ERROR_CONTRACT_VERSION_MISMATCH,
            },
        },
        "time": {
            "standard": "RFC3339",
            "timezone": "UTC",
            "precision": "milliseconds",
            "output_format": TIMESTAMP_FORMAT,
            "pattern": TIMESTAMP_PATTERN,
            "parse_pattern": RFC3339_PARSE_PATTERN,
            "example": TIMESTAMP_EXAMPLE,
        },
        "ids": {
            "trace_id": {
                "prefix": TRACE_ID_PREFIX,
                "pattern": TRACE_ID_PATTERN,
                "header": TRACE_ID_HEADER,
                "generation": "rt_{YYYYMMDD}_{HHMMSS}_{uuid4_hex_6}",
            },
            "graph_tool_trace_id": {"pattern": GRAPH_TOOL_TRACE_PATTERN},
            "graph_indexer_trace_id": {"pattern": INDEXER_TRACE_PATTERN},
            "episode_id": {"pattern": EPISODE_ID_PATTERN},
            "message_id": {"pattern": MESSAGE_ID_PATTERN, "generation": "uuid4 hex"},
            "service_id": {
                "pattern": SERVICE_ID_PATTERN,
                "default_gateway_prefix": GATEWAY_ID_PREFIX,
            },
            "url_id": {"pattern": URL_ID_PATTERN, "generation": "sha1 prefix 16"},
        },
        "errors": {
            "namespaces": {
                namespace: {
                    code: {"http_status": spec["http_status"]}
                    for code, spec in sorted(codes.items())
                }
                for namespace, codes in ERROR_NAMESPACES.items()
            },
            "http_status_semantics": (
                "status emitted when the code is carried in an HTTP response; "
                "null means non-HTTP payload or stdio"
            ),
        },
        "response_envelopes": {
            "success": {
                "shape": {"ok": True},
                "extra_fields": "caller-specific",
            },
            "error": {
                "shape": {"ok": False, "error_code": "<code>"},
                "optional_fields": ["detail"],
                "extra_fields": "caller-specific",
            },
            "legacy_error": {
                "shape": {"error": "<message>"},
                "note": "used by memory REST, proxy and some MCP tool replies",
            },
        },
        "pagination": {
            "fields": {
                "limit": "integer >= 1",
                "offset": "integer >= 0",
                "count": "returned rows",
                "total": "matched rows before window",
                "returned": "rows after char budget",
                "has_more": "boolean",
                "next_offset": "integer",
                "next_cursor": "string decimal offset",
                "remaining": "integer rows after next cursor",
            },
            "truncation": {
                "field": TRUNCATION_FIELD,
                "reason_field": TRUNCATION_REASON_FIELD,
                "values": list(TRUNCATED_BY_VALUES),
            },
            "validation": {
                "min_limit": PAGINATION_MIN_LIMIT,
                "min_offset": PAGINATION_MIN_OFFSET,
            },
        },
        "config": {
            "priority": list(CONFIG_PRIORITY),
            "file": {
                "override_env": CONFIG_FILE_ENV,
                "default": f"<{GATEWAY_HOME_ENV}>/{CONFIG_FILE_NAME}",
            },
            "roots": {
                GATEWAY_HOME_ENV: {
                    "env": GATEWAY_HOME_ENV,
                    "default": DEFAULT_GATEWAY_HOME,
                },
                GATEWAY_CACHE_ENV: {
                    "env": GATEWAY_CACHE_ENV,
                    "default": DEFAULT_GATEWAY_CACHE,
                },
            },
            "empty_semantics": {
                "env_present": "wins as-is, including empty string",
                "yaml_null_or_empty_string": "falls back to default",
                "yaml_empty_list_or_dict": "falls back to default in config.get",
                "loader_value_missing_or_null": "returns default",
                "missing_or_invalid_file": "empty mapping; all keys use defaults",
                "cache": "keyed by path, mtime_ns and size",
            },
        },
        "persistence": {
            "atomic_write": {
                "method": "temp file in target directory + os.replace",
                "fsync": [
                    "services/mesh/registry.py::FileRegistry._write",
                    "services/mesh/transport.py::DirectoryTransport._write",
                ],
            },
            "locks": [
                {
                    "name": "summarize_single_instance",
                    "file": "<GATEWAY_HOME>/summarize.lock",
                    "mechanism": "advisory_file_lock",
                    "mode": "exclusive|non_blocking",
                },
                {
                    "name": "graph_indexer_marker",
                    "file": "<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/indexer.lock",
                    "mechanism": "advisory_file_lock",
                    "mode": "exclusive",
                },
                {
                    "name": "graph_refresh",
                    "file": "<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/refresh.lock",
                    "mechanism": "advisory_file_lock",
                    "mode": "exclusive|non_blocking",
                },
                {
                    "name": "qdrant_stale_lock_cleanup",
                    "file": "<qdrant-root>/.lock",
                    "mechanism": "portalocker",
                    "mode": "EXCLUSIVE|NON_BLOCKING",
                },
            ],
            "sqlite": [
                {
                    "service": "memory",
                    "file": "memory_graph.sqlite",
                    "journal_mode": "WAL",
                    "busy_timeout_ms": 5000,
                    "upgrade_backup": "VACUUM INTO",
                },
                {
                    "service": "graph",
                    "file": "<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/graph.sqlite",
                    "journal_mode": "WAL",
                    "busy_timeout_ms": 5000,
                },
                {
                    "service": "quality",
                    "file": "quality.sqlite",
                    "journal_mode": "WAL",
                    "busy_timeout_ms": 1000,
                },
                {
                    "service": "proxy",
                    "files": ["token_usage.sqlite", "tool_output.sqlite"],
                    "journal_mode": "default",
                    "busy_timeout_ms": 5000,
                },
            ],
            "recoverable_delete": (
                "mesh deregister/stale cards and stale qdrant locks move via "
                "os.replace into .trash or .stale-* backups"
            ),
        },
        "logging": {
            "text_format": (
                "tenant_id=<id> user_id=<id> scope_id=<id> agent_id=<id> "
                "%(asctime)s [%(levelname)s] %(message)s"
            ),
            "jsonl": "one JSON object per line with ensure_ascii=false",
            "fields": {
                name: (
                    list(TABLE_FIELDS["gateway_log"])
                    if name == "gateway_log"
                    else list(event_fields(name))
                )
                for name in CONVENTIONS_LOGGING_EVENTS
            },
        },
        "health": {
            "statuses": list(HEALTH_STATUSES),
            "status_field": HEALTH_STATUS_FIELD,
            "error_field": HEALTH_ERROR_FIELD,
            "endpoints": {
                "mcp": {
                    "path": "/health",
                    "method": "GET",
                    "http_status": 200,
                    "fields": [
                        HEALTH_STATUS_FIELD,
                        HEALTH_SERVICE_FIELD,
                        "memory_network",
                        "quality",
                    ],
                    "status": HEALTH_STATUS_OK,
                },
                "proxy": {
                    "path": "/health",
                    "route": "ANY",
                    "http_status": 200,
                    "fields": [HEALTH_STATUS_FIELD],
                    "status": HEALTH_STATUS_OK,
                },
                "mesh": {
                    "path": "/mesh/health",
                    "method": "GET",
                    "http_status": 200,
                    "fields": ["ok", HEALTH_GATEWAY_FIELD],
                },
            },
            "quality_fields": list(HEALTH_QUALITY_FIELDS),
        },
        "security": {
            "loopback_hosts": ["127.0.0.1", "::1"],
            "default_bind": {
                "mcp_config_key": "server.mcp.bind",
                "default": "127.0.0.1",
                "proxy_host": "127.0.0.1",
            },
            "non_loopback_requires_token": {
                "config_key": "server.mesh.token",
                "startup_fails": True,
            },
            "auth": {
                "scheme": "Bearer",
                "header": "Authorization",
                "comparison": "hmac.compare_digest",
                "middleware": "remote_token_middleware",
                "rejections": {
                    ERROR_INVALID_ORIGIN: 403,
                    ERROR_INVALID_HOST: 421,
                    ERROR_UNAUTHORIZED: 401,
                },
            },
            "mesh_local_only_routes": ["/mesh/register", "/mesh/deregister"],
            "mesh_transport": "peer HTTP calls carry Bearer peer.token",
            "proxy": {
                "bind_host": "127.0.0.1",
                "auth": "none; local-only entry, upstream credentials in config",
            },
        },
        "domain_statuses": {key: list(value) for key, value in DOMAIN_STATUSES.items()},
    }
