"""Single source of truth for cross-channel observability events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DOMAIN_STATUSES,
    PACKAGE_NAME,
    TIMESTAMP_FORMAT,
    TIMESTAMP_PATTERN,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
    TRACE_ID_PREFIX,
)
from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.llm_contract import (
    LLM_FAILURE_KINDS as LLM_FAILURE_KINDS,
    RETRYABLE_KINDS,
    SWIFT_LLM_FAILURE_KINDS as SWIFT_LLM_FAILURE_KINDS,
)

LLM_RETRYABLE_KINDS: tuple[str, ...] = RETRYABLE_KINDS


@dataclass(frozen=True)
class ChannelSpec:
    name: str
    path: str
    format: str
    events: Sequence[str]
    rotation: str
    privacy_tier: str


@dataclass(frozen=True)
class EventSpec:
    name: str
    channel: str
    format: str
    marker: str
    required_fields: Sequence[str]
    optional_fields: Sequence[str] = ()
    controlled_fields: Sequence[str] = ()

    @property
    def internal_trace(self) -> bool:
        return bool(self.controlled_fields)

    @property
    def contract_required_fields(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys([*self.required_fields, *IDENTITY_FIELDS]))

    @property
    def all_fields(self) -> tuple[str, ...]:
        merged = [
            *self.contract_required_fields,
            *self.optional_fields,
            *self.controlled_fields,
        ]
        return tuple(dict.fromkeys(merged))


@dataclass(frozen=True)
class PrivacyPolicy:
    forbidden_fields: tuple[str, ...]
    controlled_trace_fields: Mapping[str, Mapping[str, tuple[str, ...]]]

    @property
    def all_controlled_fields(self) -> frozenset[str]:
        return frozenset(
            field
            for events in self.controlled_trace_fields.values()
            for fields in events.values()
            for field in fields
        )


@dataclass(frozen=True)
class TraceSpec:
    header: str
    prefix: str
    pattern: str
    generation: str
    timestamp_format: str
    timestamp_pattern: str
    contextvar_module: str
    contextvar_name: str
    retrieval_module: str
    middleware: str


class Event(StrEnum):
    TOOL_CALL = "tool_call"
    ANCHOR_SUMMARY_REFRESH = "anchor_summary_refresh"
    ANCHORS_RELEVANCE = "anchors_relevance"
    FACT_EMBEDDING_BACKFILL = "fact_embedding_backfill"
    SCHEDULE_RUN = "schedule_run"
    SNAPSHOT = "snapshot"
    MEMORY_CONSISTENCY = "memory_consistency"
    LLM_CALL_OK = "llm_call_ok"
    LLM_CALL_RETRY = "llm_call_retry"
    LLM_CALL_FAILED = "llm_call_failed"
    LLM_NOT_CONFIGURED = "llm_not_configured"
    CLASSIFIER_CHECK_SKIP = "classifier_check_skip"
    CLASSIFIER_CLIENT_NOT_ALLOWED = "classifier_client_not_allowed"
    CLASSIFIER_THINKING_DISABLED = "classifier_thinking_disabled"
    CLASSIFIER_VERDICT_FINAL = "classifier_verdict_final"
    CLASSIFIER_VERDICT_REPAIRED = "classifier_verdict_repaired"
    CLASSIFIER_VERDICT_UNREPAIRABLE = "classifier_verdict_unrepairable"
    CLASSIFIER_RESPONSE_RETRY = "classifier_response_retry"
    CLASSIFIER_LOCAL_DECIDED = "classifier_local_decided"
    CLASSIFIER_LOCAL_ESCALATED = "classifier_local_escalated"
    CLASSIFIER_LOCAL_SHORT_CIRCUIT = "classifier_local_short_circuit"
    CLASSIFIER_LOCAL_REWRITE = "classifier_local_rewrite"
    CLASSIFIER_POLICY_LOADED = "classifier_policy_loaded"
    CLASSIFIER_POLICY_INVALID = "classifier_policy_invalid"
    CLASSIFIER_LOCAL_ERROR = "classifier_local_error"
    CLASSIFIER_LOCAL_CONFLICT = "classifier_local_conflict"
    CLASSIFIER_ADAPTERS_JSON_INVALID = "classifier_adapters_json_invalid"
    CLASSIFIER_ADAPTERS_NOT_LIST = "classifier_adapters_not_list"
    CLASSIFIER_ADAPTER_CONFIG_INVALID = "classifier_adapter_config_invalid"
    CLIENT_CONFIG_MISSING = "client_config_missing"
    CLIENT_TEXT_JSON_INVALID = "client_text_json_invalid"
    CLIENT_TEXT_MISS = "client_text_miss"
    CLIENT_TEXT_NOT_OBJECT = "client_text_not_object"
    FIRST_BODY_LOG_FAILED = "first_body_log_failed"
    FIRST_REQUEST_BODY = "first_request_body"
    FORMAT_MISMATCH = "format_mismatch"
    GATEWAY_SLOW_REQUEST = "gateway_slow_request"
    MODELS_SCHEMA_FALLBACK = "models_schema_fallback"
    NOTE_STRIP = "note_strip"
    OUTPUT_FILTER = "output_filter"
    PROFILE_MODEL_OVERRIDE = "profile_model_override"
    PROVIDER_API_FORMAT_INVALID = "provider_api_format_invalid"
    PROVIDER_CONFIG_MISSING = "provider_config_missing"
    PROVIDERS_JSON_INVALID = "providers_json_invalid"
    PROXY_ERROR = "proxy_error"
    PROXY_HTTP_ERROR_BODY = "proxy_http_error_body"
    PROXY_REQUEST = "proxy_request"
    PROXY_RETRY = "proxy_retry"
    REQUEST_CONVERTED = "request_converted"
    ROUTE_FALLBACK = "route_fallback"
    RULE_INJECT_NO_TARGET = "rule_inject_no_target"
    STARTUP = "startup"
    STARTUP_FAILED = "startup_failed"
    STREAM_INTERRUPTED = "stream_interrupted"
    STREAM_MULTIPLE_MESSAGE_START = "stream_multiple_message_start"
    SYSTEM_PROMPT_CONTAINS_END_MARK = "system_prompt_contains_end_mark"
    SYSTEM_PROMPT_READ_FAILED = "system_prompt_read_failed"
    TOOL_OUTPUT_DEDUP = "tool_output_dedup"
    TOOL_OUTPUT_RECORD_FAILED = "tool_output_record_failed"
    UPSTREAM_BALANCE_EXHAUSTED = "upstream_balance_exhausted"
    USAGE_RECORD_FAILED = "usage_record_failed"
    USAGE_RECORDED = "usage_recorded"
    USAGE_RESOLVER_NEW_MODEL = "usage_resolver_new_model"
    USAGE_RESOLVER_REFRESHED = "usage_resolver_refreshed"
    WRITE_EOF_FAILED = "write_eof_failed"
    QUALITY_SCORE = "quality_score"
    QUALITY_BATCH = "quality_batch"
    QUALITY_WARNING = "quality_warning"
    GRAPH_INDEXER = "graph_indexer"
    GRAPH_PARTIAL_PARSE = "graph_partial_parse"
    SKIPPED_LARGE = "skipped_large"
    SKIPPED_DIR = "skipped_dir"
    INDEX_FAILED = "index_failed"
    GRAPH_MARKER_ERROR = "graph_marker_error"
    GRAPH_PARSER_UNAVAILABLE = "graph_parser_unavailable"
    GRAPH_INTERNAL_ERROR = "graph_internal_error"
    ERROR_LOG = "error_log"
    RETRIEVAL_TRACE = "retrieval_trace"
    PROJECT_CONFIG_INVALID = "project_config_invalid"
    PROJECT_CONFIG_SECRET_REJECTED = "project_config_secret_rejected"
    PROJECT_CONFIG_LOADED = "project_config_loaded"
    PROJECT_PATH_DENIED = "project_path_denied"
    AUTH_DENIED = "auth_denied"
    INVALID_TOKEN = "invalid_token"
    JWKS_REFRESH = "jwks_refresh"
    JWKS_FETCH_FAILED = "jwks_fetch_failed"
    JWKS_STALE = "jwks_stale"
    SCOPE_RESOLVED = "scope_resolved"
    SCOPE_INVALID = "scope_invalid"
    TENANT_RESOLUTION_FAILED = "tenant_resolution_failed"
    CROSS_SCOPE_DENIED = "cross_scope_denied"
    MIGRATION_STARTED = "migration_started"
    MIGRATION_PROGRESS = "migration_progress"
    MIGRATION_COMPLETED = "migration_completed"
    MIGRATION_BACKUP_FAILED = "migration_backup_failed"
    LEGACY_SCOPE_BACKFILL = "legacy_scope_backfill"
    ENTITY_MERGE_BLOCKED_CROSS_SCOPE = "entity_merge_blocked_cross_scope"
    PROMOTION_STARTED = "promotion_started"
    PROMOTION_COMPLETED = "promotion_completed"
    PROMOTION_DENIED = "promotion_denied"
    CONSOLIDATE_TRUNCATED = "consolidate_truncated"
    NETWORK_BUILD_TRUNCATED = "network_build_truncated"
    PROXY_AUTH_DENIED = "proxy_auth_denied"
    USAGE_SCOPE_MISSING = "usage_scope_missing"
    SCOPE_REBUILD = "scope_rebuild"
    AGENT_ID_UNVERIFIED = "agent_id_unverified"
    STORAGE_ADMIN_AUDIT = "storage.admin.audit"
    STORAGE_PORT_CALL = "storage.port.call"
    STORAGE_PORT_REJECT = "storage.port.reject"
    STORAGE_PORT_BUDGET_EXCEEDED = "storage.port.budget_exceeded"
    MAINTENANCE_PHASE_START = "maintenance.phase.start"
    MAINTENANCE_PHASE_FINISH = "maintenance.phase.finish"
    MAINTENANCE_PHASE_SKIP = "maintenance.phase.skip"
    MAINTENANCE_PHASE_FAIL = "maintenance.phase.fail"


FORBIDDEN_FIELDS: tuple[str, ...] = (
    "content",
    "query",
    "semantic_query",
    "facts_text",
    "facts",
    "evidence",
    "prompt",
    "system_prompt",
    "api_key",
    "authorization",
    "body_debug",
    "body",
    "request_body",
    "response_body",
    "sample",
    "returned",
    "lead",
    "related",
)

TABLE_FIELDS: dict[str, tuple[str, ...]] = {
    "gateway_log": (
        "timestamp",
        "method",
        "path",
        "content_length",
        "status_code",
        "error_type",
        "error_message",
        "upstream",
        "latency_ms",
        "trace_id",
    ),
}

SUMMARIZE_ERROR_CODES: tuple[str, ...] = (
    "AGGREGATE_JSON",
    "COLD_SYNC",
    "COLD_SYNC_DEAD_LETTER",
    "CONFIG",
    "FETCH_MEMORY",
    "GIT_ADD",
    "GIT_COMMIT",
    "GIT_ERROR",
    "GIT_TIMEOUT",
    "PROMPT_JSON_MISS",
    "PROMPT_JSON_PARSE",
    "REFINE_FALLBACK",
    "REFINE_GEN",
    "REFINE_JUDGE",
    "REFINE_JUDGE_JSON",
    "REFINE_KEYWORD",
    "REFINE_KEYWORD_DEAD_LETTER",
    "RULES_JSON",
    "RULES_LLM",
    "UNKNOWN",
    "WRITE",
)

LEGACY_LOGGING_EVENTS: tuple[str, ...] = (
    "tool_call",
    "quality_score",
    "quality_batch",
    "graph_indexer",
    "graph_partial_parse",
    "gateway_log",
    "error_log",
    "retrieval_trace",
    "snapshot",
    "schedule_run",
)

SURFACES_REFS: dict[str, dict[str, str]] = {
    "gateway_log": {
        "contract": "proxy.json",
        "path": "response.logging",
        "table": "gateway_log",
        "fields_ref": "response.logging.fields",
    },
    "api_usage": {
        "contract": "proxy.json",
        "path": "usage.tables.api_usage",
        "table": "api_usage",
    },
    "tool_output_log": {
        "contract": "proxy.json",
        "path": "usage.tables.tool_output",
        "table": "tool_output_log",
    },
    "quality_events": {
        "contract": "quality.json",
        "path": "logs.events",
        "table": "quality_events",
    },
    "schedule_status": {
        "contract": "memory.json",
        "path": "schedules",
        "fields_ref": "schedules.log_fields",
    },
    "conventions_logging": {"contract": "conventions.json", "path": "logging.fields"},
}


def _build_specs() -> tuple[EventSpec, ...]:
    specs: list[EventSpec] = []
    specs.append(
        EventSpec(
            name="tool_call",
            channel="server",
            format="kv",
            marker="",
            required_fields=["name", "ok", "elapsed_ms", "trace_id"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="anchor_summary_refresh",
            channel="server",
            format="kv_prefixed",
            marker="[anchor_summary] refresh",
            required_fields=[
                "anchor_id",
                "lang",
                "trigger",
                "result",
                "mode",
                "facts_total",
                "delta_added",
                "delta_changed",
                "delta_removed",
                "chunks",
                "llm_calls",
                "latency_ms",
                "error_code",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="anchors_relevance",
            channel="server",
            format="marker_json",
            marker="[anchors] relevance",
            required_fields=[
                "engine",
                "degraded",
                "facts_total",
                "pool_size",
                "kept",
                "filtered",
                "vector_ready",
                "vector_missing",
                "vector_embedded",
                "rerank_scored",
                "latency_ms",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="fact_embedding_backfill",
            channel="server",
            format="marker_json",
            marker="[anchors] fact embedding backfill",
            required_fields=[
                "total",
                "existing",
                "skipped",
                "pending",
                "embedded",
                "failed",
                "dry_run",
                "identity",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="schedule_run",
            channel="server",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "trace_id",
                "task",
                "status",
                "started_at",
                "ended_at",
                "elapsed_ms",
                "error",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="snapshot",
            channel="server",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "operation",
                "trace_id",
                "status",
                "elapsed_ms",
                "error_code",
            ],
            optional_fields=[
                "collections",
                "point_count",
                "payload_count",
                "shard_count",
            ],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="memory_consistency",
            channel="server",
            format="marker_json",
            marker="[memory] consistency",
            required_fields=[
                "memory_id",
                "layer",
                "candidates",
                "entity_candidates",
                "vector_candidates",
                "batches",
                "judged",
                "superseded_hot",
                "superseded_cold",
                "contradictions",
                "skipped_protected",
                "skipped_low_confidence",
                "skipped_scope",
                "rejected_ids",
                "failed",
                "truncated",
                "remaining",
                "llm_errors",
                "latency_ms",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_call_ok",
            channel="llm_client",
            format="json",
            marker="",
            required_fields=[
                "timestamp",
                "msg",
                "label",
                "attempt",
                "attempts",
                "duration_ms",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_call_retry",
            channel="llm_client",
            format="json",
            marker="",
            required_fields=[
                "timestamp",
                "msg",
                "label",
                "kind",
                "attempt",
                "attempts",
                "duration_ms",
                "error",
                "delay_ms",
                "retryable",
            ],
            optional_fields=["status"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_call_failed",
            channel="llm_client",
            format="json",
            marker="",
            required_fields=[
                "timestamp",
                "msg",
                "label",
                "kind",
                "attempt",
                "attempts",
                "duration_ms",
                "error",
                "retryable",
            ],
            optional_fields=["status"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_not_configured",
            channel="llm_client",
            format="json",
            marker="",
            required_fields=["timestamp", "msg", "label", "kind"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_call_ok",
            channel="swift_debug_llm",
            format="debug_prefixed_json",
            marker="[llm]",
            required_fields=[
                "timestamp",
                "msg",
                "label",
                "attempt",
                "attempts",
                "duration_ms",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_call_retry",
            channel="swift_debug_llm",
            format="debug_prefixed_json",
            marker="[llm]",
            required_fields=[
                "timestamp",
                "msg",
                "label",
                "kind",
                "attempt",
                "attempts",
                "duration_ms",
                "error",
                "delay_ms",
                "retryable",
            ],
            optional_fields=["status"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="llm_call_failed",
            channel="swift_debug_llm",
            format="debug_prefixed_json",
            marker="[llm]",
            required_fields=[
                "timestamp",
                "msg",
                "label",
                "kind",
                "attempt",
                "attempts",
                "duration_ms",
                "error",
                "retryable",
            ],
            optional_fields=["status"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_check_skip",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["client", "messages", "model", "msg", "stream", "tools"],
            optional_fields=["adapter"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_client_not_allowed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "user_agent"],
            optional_fields=["adapter"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_thinking_disabled",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["client", "messages", "model", "msg"],
            optional_fields=["adapter"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_verdict_final",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "decision",
                "severity",
                "threshold",
                "repaired",
                "fallback",
                "stop_reason",
            ],
            optional_fields=["adapter", "category", "reason", "trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_verdict_repaired",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "old_stop_reason", "reason", "severity"],
            optional_fields=["adapter"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_verdict_unrepairable",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "reason"],
            optional_fields=[
                "adapter",
                "stop_reason",
                "text_len",
                "has_thinking",
                "severity_values",
                "has_category",
                "block_count",
                "content_types",
            ],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_response_retry",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "reason"],
            optional_fields=["adapter", "stop_reason", "text_len"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_local_decided",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "decision",
                "layer",
                "rule_id",
                "classification",
                "risk",
                "policy_version",
                "duration_ms",
                "invocation_count",
                "parse_status",
            ],
            optional_fields=["adapter", "category", "trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_local_escalated",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "reason", "policy_version"],
            optional_fields=["adapter", "rule_id", "layer", "trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_local_short_circuit",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "decision",
                "severity",
                "rule_id",
                "policy_version",
                "latency_ms",
            ],
            optional_fields=["adapter", "category", "trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_local_rewrite",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "policy_version",
                "original_chars",
                "rewritten_chars",
                "transcript_lines",
                "truncated",
            ],
            optional_fields=["adapter", "trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_policy_loaded",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "source",
                "policy_version",
                "rules",
                "shapes",
                "providers",
                "duration_ms",
            ],
            optional_fields=["trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_policy_invalid",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "source", "file", "reason"],
            optional_fields=["trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_local_error",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "error", "reason", "fallback"],
            optional_fields=["adapter", "trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_local_conflict",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "policy_version",
                "decision",
                "rule_id",
                "conflicting",
            ],
            optional_fields=["trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_adapters_json_invalid",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_adapters_not_list",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="classifier_adapter_config_invalid",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "id", "index", "msg", "reason"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="client_config_missing",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "keys", "msg", "scope"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="client_text_json_invalid",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="client_text_miss",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["length", "msg", "sample"],
            optional_fields=[],
            controlled_fields=["sample"],
        )
    )
    specs.append(
        EventSpec(
            name="client_text_not_object",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="first_body_log_failed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="first_request_body",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["api_format", "body_debug", "msg"],
            optional_fields=[],
            controlled_fields=["body_debug"],
        )
    )
    specs.append(
        EventSpec(
            name="format_mismatch",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["by_body", "by_path", "effect", "msg", "path"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="gateway_slow_request",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["latency_ms", "msg", "path", "status", "upstream"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="models_schema_fallback",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "path", "schema"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="note_strip",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["api_format", "msg", "removed"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="output_filter",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["api_format", "msg"],
            optional_fields=[
                "folded",
                "minified",
                "saved_bytes",
                "truncated",
                "unlisted_tools",
            ],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="profile_model_override",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["from", "msg", "profile", "to"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="provider_api_format_invalid",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "msg", "provider", "value"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="provider_config_missing",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["effect", "keys", "msg", "provider"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="providers_json_invalid",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="proxy_error",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "error",
                "error_type",
                "latency_ms",
                "msg",
                "path",
                "stage",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="proxy_http_error_body",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["body", "latency_ms", "model", "msg", "status"],
            optional_fields=[],
            controlled_fields=["body"],
        )
    )
    specs.append(
        EventSpec(
            name="proxy_request",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["latency_ms", "method", "model", "msg", "path", "status"],
            optional_fields=["requested_model"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="proxy_retry",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["attempt", "latency_ms", "msg", "path"],
            optional_fields=["error_type", "model", "reason"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="request_converted",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["direction", "msg", "provider"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="route_fallback",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "provider", "requested", "upstream_model"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="rule_inject_no_target",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg", "user_messages"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="startup",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "db",
                "msg",
                "port",
                "providers",
                "tool_output_db",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="startup_failed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="stream_interrupted",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "elapsed_ms",
                "error",
                "error_type",
                "msg",
                "received",
                "since_last_chunk_ms",
                "stage",
                "ts",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="stream_multiple_message_start",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["count", "model", "msg", "path"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="system_prompt_contains_end_mark",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="system_prompt_read_failed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="tool_output_dedup",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["api_format", "msg", "replaced"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="tool_output_record_failed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="upstream_balance_exhausted",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "error_message",
                "msg",
                "provider",
                "truncated",
                "upstream",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="usage_record_failed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "msg"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="usage_recorded",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=[
                "input_tokens",
                "latency_ms",
                "model",
                "msg",
                "output_tokens",
                "request_level",
                "tool_name",
                "tool_names",
            ],
            optional_fields=["trace_id"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="usage_resolver_new_model",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["model", "msg", "paths"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="usage_resolver_refreshed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["model", "msg", "new_paths"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="write_eof_failed",
            channel="token_proxy",
            format="json",
            marker="",
            required_fields=["error", "error_type", "msg", "received", "stream_error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="quality_score",
            channel="quality",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "trace_id",
                "profile",
                "status",
                "ok",
                "score",
                "category",
                "types",
                "engine",
                "cached",
                "truncated",
                "error_code",
                "elapsed_ms",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="quality_batch",
            channel="quality",
            format="json",
            marker="",
            required_fields=[
                "msg",
                "trace_id",
                "profile",
                "caller",
                "total",
                "ok",
                "failed",
                "elapsed_ms",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="quality_warning",
            channel="quality",
            format="json",
            marker="",
            required_fields=["msg", "component", "operation", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="graph_indexer",
            channel="graph",
            format="json",
            marker="",
            required_fields=[
                "ts",
                "msg",
                "trace_id",
                "op",
                "project",
                "file",
                "elapsed_ms",
                "edge_count",
                "unresolved_count",
            ],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="graph_partial_parse",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "op", "file", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="skipped_large",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "file", "size"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="skipped_dir",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "dir"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="index_failed",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "file", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="graph_marker_error",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "phase", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="graph_parser_unavailable",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "language", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="graph_internal_error",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="project_config_invalid",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "error"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="project_config_secret_rejected",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "key"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="project_config_loaded",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "version"],
            optional_fields=["project_id", "project_name", "tenant"],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="project_path_denied",
            channel="graph",
            format="json",
            marker="",
            required_fields=["ts", "msg", "event", "reason"],
            optional_fields=["request_id"],
            controlled_fields=[],
        )
    )
    for name, required, optional in (
        ("auth_denied", ["ts", "msg", "event", "reason"], []),
        ("invalid_token", ["ts", "msg", "event", "reason"], []),
        (
            "jwks_refresh",
            ["ts", "msg", "event", "source", "key_count"],
            ["forced"],
        ),
        (
            "jwks_fetch_failed",
            ["ts", "msg", "event", "source", "error"],
            [],
        ),
        (
            "jwks_stale",
            ["ts", "msg", "event", "source", "age_seconds"],
            [],
        ),
        (
            "scope_resolved",
            ["ts", "msg", "event", "scope_count"],
            [],
        ),
        (
            "agent_id_unverified",
            ["ts", "msg", "event"],
            [],
        ),
        ("scope_invalid", ["ts", "msg", "event", "reason"], []),
        ("tenant_resolution_failed", ["ts", "msg", "event", "error"], []),
        (
            "cross_scope_denied",
            ["ts", "msg", "event", "reason"],
            [],
        ),
        (
            "migration_started",
            ["ts", "msg", "event", "mode"],
            [],
        ),
        (
            "migration_progress",
            ["ts", "msg", "event", "updated", "remaining", "truncated"],
            [],
        ),
        (
            "migration_completed",
            ["ts", "msg", "event", "updated", "remaining"],
            [],
        ),
        ("migration_backup_failed", ["ts", "msg", "event", "error"], []),
        (
            "legacy_scope_backfill",
            ["ts", "msg", "event", "updated"],
            [],
        ),
        (
            "entity_merge_blocked_cross_scope",
            ["ts", "msg", "event", "reason"],
            [],
        ),
        (
            "promotion_started",
            ["ts", "msg", "event"],
            ["target_scope_id"],
        ),
        (
            "promotion_completed",
            ["ts", "msg", "event"],
            ["target_scope_id", "count"],
        ),
        (
            "promotion_denied",
            ["ts", "msg", "event", "reason"],
            [],
        ),
        (
            "consolidate_truncated",
            ["ts", "msg", "event", "remaining"],
            [],
        ),
        (
            "network_build_truncated",
            ["ts", "msg", "event", "remaining"],
            [],
        ),
        (
            "proxy_auth_denied",
            ["ts", "msg", "event", "reason"],
            [],
        ),
        (
            "usage_scope_missing",
            ["ts", "msg", "event", "reason"],
            [],
        ),
        (
            "scope_rebuild",
            ["ts", "msg", "event"],
            [],
        ),
    ):
        specs.append(
            EventSpec(
                name=name,
                channel="server",
                format="json",
                marker="",
                required_fields=required,
                optional_fields=optional,
                controlled_fields=[],
            )
        )
    specs.append(
        EventSpec(
            name="error_log",
            channel="summarize_error",
            format="json",
            marker="",
            required_fields=["timestamp", "code", "message"],
            optional_fields=[],
            controlled_fields=[],
        )
    )
    specs.append(
        EventSpec(
            name="retrieval_trace",
            channel="retrieval_trace",
            format="json",
            marker="",
            required_fields=[
                "trace_id",
                "tool",
                "query",
                "status",
                "returned",
                "lead",
                "latency_ms",
            ],
            optional_fields=[
                "profile",
                "semantic_query",
                "query_lang",
                "passes",
                "fusion",
                "reranked",
                "gate",
                "count",
                "related_count",
                "related",
                "filtered",
                "fallback_count",
                "floor_fallback_count",
                "rerank_fallback_count",
                "error",
                "layers",
                "candidate_count",
                "candidate_ids",
                "rerank_rescued_count",
                "rerank_rejected_count",
                "rerank_rejected_ids",
                "promoted_count",
                "promoted_ids",
                "promoted_lead",
            ],
            controlled_fields=[
                "query",
                "semantic_query",
                "returned",
                "lead",
                "related",
            ],
        )
    )
    for name in (
        Event.STORAGE_PORT_CALL,
        Event.STORAGE_PORT_REJECT,
        Event.STORAGE_PORT_BUDGET_EXCEEDED,
        Event.STORAGE_ADMIN_AUDIT,
    ):
        required = [
            "event",
            "trace_id",
            "request_id",
            "reason_code",
            "elapsed_ms",
        ]
        if name == Event.STORAGE_ADMIN_AUDIT:
            required.append("action")
        specs.append(
            EventSpec(
                name=name.value,
                channel="server",
                format="kv",
                marker="",
                required_fields=required,
            )
        )
    for name in (
        Event.MAINTENANCE_PHASE_START,
        Event.MAINTENANCE_PHASE_FINISH,
        Event.MAINTENANCE_PHASE_SKIP,
        Event.MAINTENANCE_PHASE_FAIL,
    ):
        specs.append(
            EventSpec(
                name=name.value,
                channel="server",
                format="kv",
                marker="",
                required_fields=["event", "trace_id", "adapter", "phase", "status"],
                optional_fields=["reason_code", "elapsed_ms"],
            )
        )
    return tuple(specs)


EVENTS: tuple[EventSpec, ...] = _build_specs()

CHANNELS: tuple[ChannelSpec, ...] = (
    ChannelSpec(
        name="server",
        path="server.log",
        format="text",
        events=[
            "tool_call",
            "anchor_summary_refresh",
            "anchors_relevance",
            "fact_embedding_backfill",
            "schedule_run",
            "snapshot",
            "memory_consistency",
            "auth_denied",
            "invalid_token",
            "jwks_refresh",
            "jwks_fetch_failed",
            "jwks_stale",
            "scope_resolved",
            "agent_id_unverified",
            "scope_invalid",
            "tenant_resolution_failed",
            "cross_scope_denied",
            "migration_started",
            "migration_progress",
            "migration_completed",
            "migration_backup_failed",
            "legacy_scope_backfill",
            "entity_merge_blocked_cross_scope",
            "promotion_started",
            "promotion_completed",
            "promotion_denied",
            "consolidate_truncated",
            "network_build_truncated",
            "proxy_auth_denied",
            "usage_scope_missing",
            "scope_rebuild",
            "storage.port.call",
            "storage.port.reject",
            "storage.port.budget_exceeded",
            "storage.admin.audit",
            "maintenance.phase.start",
            "maintenance.phase.finish",
            "maintenance.phase.skip",
            "maintenance.phase.fail",
        ],
        rotation="general.logMaxSize/general.logBackupCount",
        privacy_tier="standard",
    ),
    ChannelSpec(
        name="llm_client",
        path="llm_client.log",
        format="jsonl",
        events=[
            "llm_call_ok",
            "llm_call_retry",
            "llm_call_failed",
            "llm_not_configured",
        ],
        rotation="general.logMaxSize/general.logBackupCount",
        privacy_tier="standard",
    ),
    ChannelSpec(
        name="token_proxy",
        path="token_proxy.log",
        format="jsonl",
        events=[
            "classifier_check_skip",
            "classifier_client_not_allowed",
            "classifier_thinking_disabled",
            "classifier_verdict_final",
            "classifier_verdict_repaired",
            "classifier_verdict_unrepairable",
            "classifier_response_retry",
            "classifier_local_decided",
            "classifier_local_escalated",
            "classifier_local_short_circuit",
            "classifier_local_rewrite",
            "classifier_policy_loaded",
            "classifier_policy_invalid",
            "classifier_local_error",
            "classifier_local_conflict",
            "classifier_adapters_json_invalid",
            "classifier_adapters_not_list",
            "classifier_adapter_config_invalid",
            "client_config_missing",
            "client_text_json_invalid",
            "client_text_miss",
            "client_text_not_object",
            "first_body_log_failed",
            "first_request_body",
            "format_mismatch",
            "gateway_slow_request",
            "models_schema_fallback",
            "note_strip",
            "output_filter",
            "profile_model_override",
            "provider_api_format_invalid",
            "provider_config_missing",
            "providers_json_invalid",
            "proxy_error",
            "proxy_http_error_body",
            "proxy_request",
            "proxy_retry",
            "request_converted",
            "route_fallback",
            "rule_inject_no_target",
            "startup",
            "startup_failed",
            "stream_interrupted",
            "stream_multiple_message_start",
            "system_prompt_contains_end_mark",
            "system_prompt_read_failed",
            "tool_output_dedup",
            "tool_output_record_failed",
            "upstream_balance_exhausted",
            "usage_record_failed",
            "usage_recorded",
            "usage_resolver_new_model",
            "usage_resolver_refreshed",
            "write_eof_failed",
        ],
        rotation="general.logMaxSize/general.logBackupCount",
        privacy_tier="mixed",
    ),
    ChannelSpec(
        name="quality",
        path="quality.log",
        format="jsonl",
        events=["quality_score", "quality_batch", "quality_warning"],
        rotation="general.logMaxSize/general.logBackupCount",
        privacy_tier="standard",
    ),
    ChannelSpec(
        name="graph",
        path="<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/graph.log (or cache/graph.log when no project root is registered)",
        format="jsonl",
        events=[
            "graph_indexer",
            "graph_partial_parse",
            "skipped_large",
            "skipped_dir",
            "index_failed",
            "graph_marker_error",
            "graph_parser_unavailable",
            "graph_internal_error",
            "project_config_invalid",
            "project_config_secret_rejected",
            "project_config_loaded",
            "project_path_denied",
        ],
        rotation="general.logMaxSize/general.logBackupCount",
        privacy_tier="standard",
    ),
    ChannelSpec(
        name="summarize_error",
        path="<NOTES_DIR>/流水线错误日志.jsonl",
        format="jsonl",
        events=["error_log"],
        rotation="append (no rotation)",
        privacy_tier="standard",
    ),
    ChannelSpec(
        name="retrieval_trace",
        path="retrieval/YYYY-MM-DD.jsonl",
        format="jsonl",
        events=["retrieval_trace"],
        rotation="RETRIEVAL_TRACE_DAYS default 14",
        privacy_tier="internal_trace",
    ),
    ChannelSpec(
        name="swift_debug_llm",
        path="debug.log",
        format="debug_prefixed_json",
        events=["llm_call_ok", "llm_call_retry", "llm_call_failed"],
        rotation="general.logMaxSize/general.logBackupCount",
        privacy_tier="standard",
    ),
)

_CHANNEL_INDEX: dict[str, ChannelSpec] = {item.name: item for item in CHANNELS}
_EVENT_INDEX: dict[tuple[str, str], EventSpec] = {
    (item.channel, item.name): item for item in EVENTS
}

PRIVACY = PrivacyPolicy(
    forbidden_fields=FORBIDDEN_FIELDS,
    controlled_trace_fields={
        "token_proxy": {
            "first_request_body": ("body_debug",),
            "proxy_http_error_body": ("body",),
            "client_text_miss": ("sample",),
        },
        "retrieval_trace": {
            "retrieval_trace": (
                "query",
                "semantic_query",
                "returned",
                "lead",
                "related",
            ),
        },
    },
)

TRACE = TraceSpec(
    header=TRACE_ID_HEADER,
    prefix=TRACE_ID_PREFIX,
    pattern=TRACE_ID_PATTERN,
    generation="rt_{YYYYMMDD}_{HHMMSS}_{uuid4_hex_6}",
    timestamp_format=TIMESTAMP_FORMAT,
    timestamp_pattern=TIMESTAMP_PATTERN,
    contextvar_module="agent_gateway.core.trace_context",
    contextvar_name="_current",
    retrieval_module="agent_gateway.services.retrieval.trace",
    middleware="agent_gateway.services.proxy.token_proxy",
)


def get_channel(channel: str) -> ChannelSpec | None:
    return _CHANNEL_INDEX.get(channel)


def get_event(channel: str, name: str) -> EventSpec | None:
    return _EVENT_INDEX.get((channel, name))


def event_fields(name: str) -> tuple[str, ...]:
    matches = [spec for spec in EVENTS if spec.name == str(name)]
    if not matches:
        raise KeyError(name)
    fields = matches[0].all_fields
    for spec in matches[1:]:
        if spec.all_fields != fields:
            raise ValueError(f"event {name!r} field mismatch across channels")
    return fields


def legacy_logging_fields() -> dict[str, list[str]]:
    return {
        name: (
            list(TABLE_FIELDS["gateway_log"])
            if name == "gateway_log"
            else list(event_fields(name))
        )
        for name in LEGACY_LOGGING_EVENTS
    }


def _scan_nested(value: Any, errors: list[str], path: str) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            name = str(key)
            child_path = f"{path}.{name}" if path else name
            if (
                name in PRIVACY.forbidden_fields
                or name in PRIVACY.all_controlled_fields
            ):
                errors.append(f"forbidden field at {child_path}")
            else:
                _scan_nested(child, errors, child_path)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan_nested(item, errors, f"{path}[{index}]")


def validate_event(channel: str, name: str, fields: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if get_channel(channel) is None:
        return [f"unknown channel: {channel}"]
    spec = get_event(channel, name)
    if spec is None:
        return [f"unknown event {name!r} for channel {channel!r}"]
    if not isinstance(fields, Mapping):
        return [f"{channel}.{name}: fields must be a mapping"]
    fields = {key: value for key, value in fields.items()}
    for field in spec.contract_required_fields:
        if field not in fields or (field in IDENTITY_FIELDS and fields[field] is None):
            errors.append(f"{channel}.{name}: missing required field {field!r}")
    allowed = frozenset(spec.all_fields)
    for field in fields:
        if field not in allowed:
            errors.append(f"{channel}.{name}: unknown field {field!r}")
    controlled_allowed = frozenset(spec.controlled_fields)
    for field, value in fields.items():
        key = str(field)
        if key in controlled_allowed:
            continue
        if key in PRIVACY.all_controlled_fields:
            errors.append(f"{channel}.{name}: controlled field {key!r} not allowed")
            continue
        if key in PRIVACY.forbidden_fields:
            errors.append(f"{channel}.{name}: forbidden field {key!r}")
            continue
        _scan_nested(value, errors, key)
    return errors


def observability_contract() -> dict[str, Any]:
    event_map: dict[str, dict[str, Any]] = {}
    for channel in CHANNELS:
        event_map[channel.name] = {
            spec.name: {
                "format": spec.format,
                "marker": spec.marker,
                "required_fields": list(spec.contract_required_fields),
                "optional_fields": list(spec.optional_fields),
                "controlled_fields": list(spec.controlled_fields),
                "internal_trace": spec.internal_trace,
            }
            for spec in EVENTS
            if spec.channel == channel.name
        }
    channels_payload = {
        channel.name: {
            "path": channel.path,
            "format": channel.format,
            "events": list(channel.events),
            "rotation": channel.rotation,
            "privacy_tier": channel.privacy_tier,
        }
        for channel in CHANNELS
    }
    controlled = {
        channel: {event: list(fields) for event, fields in events.items()}
        for channel, events in PRIVACY.controlled_trace_fields.items()
    }
    return {
        "package": PACKAGE_NAME,
        "contract_version": CONTRACT_VERSION,
        "channels": channels_payload,
        "events": event_map,
        "privacy": {
            "forbidden_fields": list(PRIVACY.forbidden_fields),
            "controlled_trace_fields": controlled,
            "policy": "controlled fields are internal-only; never exposed via API or tools",
        },
        "trace": {
            "header": TRACE.header,
            "prefix": TRACE.prefix,
            "pattern": TRACE.pattern,
            "generation": TRACE.generation,
            "timestamp_format": TRACE.timestamp_format,
            "timestamp_pattern": TRACE.timestamp_pattern,
            "contextvar": {
                "module": TRACE.contextvar_module,
                "variable": TRACE.contextvar_name,
                "api": ["new_id", "bind", "reset", "current"],
            },
            "retrieval": {
                "module": TRACE.retrieval_module,
                "api": ["new_trace_id", "current_or_new", "record"],
            },
            "http_propagation": {
                "request_header": TRACE.header,
                "response_header": TRACE.header,
                "middleware": TRACE.middleware,
            },
        },
        "error_vocabulary": {
            "llm_failure_kinds": list(LLM_FAILURE_KINDS),
            "llm_retryable_kinds": list(LLM_RETRYABLE_KINDS),
            "swift_llm_failure_kinds": list(SWIFT_LLM_FAILURE_KINDS),
            "schedule_run_statuses": list(DOMAIN_STATUSES["schedule_run_status"]),
            "quality_log_statuses": list(DOMAIN_STATUSES["quality_log"]),
            "summarize_error_codes": list(SUMMARIZE_ERROR_CODES),
        },
        "table_fields": {key: list(value) for key, value in TABLE_FIELDS.items()},
        "surfaces_refs": SURFACES_REFS,
        "legacy_logging_events": list(LEGACY_LOGGING_EVENTS),
        "conventions_ref": "conventions.json",
    }
