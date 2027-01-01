"""HTTP API contract built from the gateway's registered route tables."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_LLM_UNAVAILABLE,
    ERROR_NAMESPACES,
    ERROR_CONTRACT_VERSION_MISMATCH,
    HEALTH_STATUSES,
)

READ_ERRORS = sorted(ERROR_NAMESPACES["read"])
QUALITY_ERRORS = sorted(ERROR_NAMESPACES["quality"])
MESH_ERRORS = sorted(ERROR_NAMESPACES["mesh"])


def _field(
    type_: str,
    *,
    required: bool = False,
    default: Any = None,
    enum: list[Any] | None = None,
    min: int | float | None = None,
    max: int | float | None = None,
    description: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": type_}
    if required:
        payload["required"] = True
    if default is not None:
        payload["default"] = default
    if enum is not None:
        payload["enum"] = enum
    if min is not None:
        payload["min"] = min
    if max is not None:
        payload["max"] = max
    if description:
        payload["description"] = description
    return payload


def _route(
    path: str,
    methods: tuple[str, ...],
    *,
    service: str,
    handler: str,
    kind: str = "rest",
    request: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    auth: str = "none",
    streaming: bool = False,
    sse: bool = False,
    transport: str = "starlette",
    status_codes: list[int] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "path": path,
        "methods": list(methods),
        "service": service,
        "kind": kind,
        "handler": handler,
        "transport": transport,
        "auth": auth,
        "request": request or {},
        "response": response or {"format": "json"},
        "error_codes": sorted(errors or []),
        "status_codes": status_codes or [200],
        "streaming": streaming,
        "sse": sse,
    }
    if notes:
        payload["notes"] = notes
    return payload


def _quality_result_fields() -> dict[str, str]:
    return {
        "id": "string",
        "ok": "boolean",
        "score": "number|null",
        "dimensions": "array",
        "reasons": "array<string>",
        "deduction": "string",
        "signals": "array<string>",
        "category": "string",
        "kind": "string",
        "form": "string",
        "gates": "object",
        "types": "array<string>",
        "engine": "string",
        "degraded": "boolean",
        "truncated": "boolean",
        "cached": "boolean",
        "error_code": "string",
        "chars": "integer",
        "elapsed_ms": "integer",
        "trace_id": "string",
    }


def _routes() -> list[dict[str, Any]]:
    routes: list[dict[str, Any]] = []

    routes.append(
        _route(
            "/api/prompts/reload",
            ("POST",),
            service="mcp",
            handler="api_prompts_reload",
            response={
                "format": "json",
                "success_envelope": True,
                "success_fields": {"ok": "boolean", "cleared": "integer"},
                "error_fields": {"ok": "boolean", "error": "string"},
            },
            notes="clears in-process prompt template cache",
        )
    )
    routes.append(
        _route(
            "/api/summarize",
            ("POST",),
            service="mcp",
            handler="api_summarize",
            request={
                "body": {
                    "text": _field("string", required=True),
                    "instruction": _field("string", default=""),
                    "max_tokens": _field("integer", default=1024, min=64, max=4000),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "ok": "boolean",
                    "summary": "string",
                    "chars": "integer",
                    "input_truncated": "boolean",
                    "error": "string",
                },
            },
            errors=[ERROR_LLM_UNAVAILABLE],
        )
    )
    routes.append(
        _route(
            "/api/read",
            ("POST",),
            service="mcp",
            handler="api_read",
            request={
                "body": {
                    "url": _field("string", required=True),
                    "max_chars": _field(
                        "integer", default=0, min=0, description="0 = unlimited"
                    ),
                    "use_proxy": _field("boolean", default=False),
                    "render": _field("boolean", default=False),
                }
            },
            response={
                "format": "json",
                "success_fields": {
                    "ok": "boolean",
                    "id": "string",
                    "requested_url": "string",
                    "url": "string",
                    "title": "string",
                    "markdown": "string",
                    "chars": "integer",
                    "truncated": "boolean",
                    "tier": "string",
                    "attempts": "array",
                    "warnings": "array",
                },
                "failure_fields": {
                    "ok": "boolean",
                    "requested_url": "string",
                    "error_code": "string",
                    "message": "string",
                    "attempts": "array",
                    "failure_kind": "string",
                    "hint": "string",
                },
            },
            errors=READ_ERRORS,
        )
    )
    routes.append(
        _route(
            "/api/llm/chat",
            ("POST",),
            service="mcp",
            handler="api_llm_chat",
            request={
                "body": {
                    "prompt": _field("string", required=True),
                    "system": _field("string", default=""),
                    "temperature": _field("number"),
                    "max_tokens": _field("integer", default=1024),
                    "timeout": _field("number"),
                    "disable_thinking": _field("boolean", default=False),
                    "extra_body": _field("object"),
                    "label": _field("string", default="host_chat"),
                    "background": _field("boolean", default=False),
                }
            },
            response={
                "format": "json",
                "success_envelope": True,
                "success_fields": {"ok": "boolean", "text": "string"},
                "error_fields": {
                    "ok": "boolean",
                    "error": "string",
                    "kind": "string",
                },
            },
            errors=[ERROR_LLM_UNAVAILABLE],
        )
    )
    routes.append(
        _route(
            "/api/quality/score",
            ("POST",),
            service="mcp",
            handler="api_quality_score",
            request={
                "body": {
                    "text": _field("string", required=True),
                    "title": _field("string", default=""),
                    "source": _field("string", default=""),
                    "profile": _field("string", default="default"),
                    "reason_language": _field("string", default=""),
                    "max_chars": _field("integer"),
                    "timeout": _field("number"),
                    "filter_types": _field("array<string>"),
                }
            },
            response={
                "format": "json",
                "envelope": "legacy_quality_result",
                "fields": _quality_result_fields(),
                "header": "X-Trace-Id",
                "error_envelope_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                    "error": "string",
                },
            },
            errors=[ERROR_INVALID_REQUEST, ERROR_INTERNAL] + QUALITY_ERRORS,
        )
    )
    routes.append(
        _route(
            "/api/quality/score_batch",
            ("POST",),
            service="mcp",
            handler="api_quality_score_batch",
            request={
                "body": {
                    "items": _field("array<object>", required=True),
                    "profile": _field("string", default="default"),
                    "reason_language": _field("string", default=""),
                    "max_chars": _field("integer"),
                    "timeout": _field("number"),
                    "concurrency": _field("integer"),
                    "filter_types": _field("array<string>"),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "ok": "boolean",
                    "trace_id": "string",
                    "results": "array",
                    "stats": {
                        "total": "integer",
                        "ok": "integer",
                        "failed": "integer",
                        "cached": "integer",
                        "degraded": "integer",
                        "elapsed_ms": "integer",
                    },
                    "error_code": "string",
                },
                "header": "X-Trace-Id",
            },
            errors=[ERROR_INVALID_REQUEST, ERROR_INTERNAL] + QUALITY_ERRORS,
        )
    )
    routes.append(
        _route(
            "/api/quality/stats",
            ("GET",),
            service="mcp",
            handler="api_quality_stats",
            request={
                "query": {
                    "days": _field("integer", default=7, min=1, max=90),
                }
            },
            response={
                "format": "json",
                "success_envelope": True,
                "fields": {
                    "ok": "boolean",
                    "stats": {
                        "days": "integer",
                        "total": "integer",
                        "ok": "integer",
                        "failed": "integer",
                        "cached": "integer",
                        "degraded": "integer",
                        "avg_score": "number|null",
                        "score_buckets": "object",
                        "latency_ms": "object",
                        "error_codes": "object",
                        "by_profile": "object",
                        "dimensions": "object",
                    },
                },
            },
            errors=[ERROR_INTERNAL],
        )
    )

    routes.append(
        _route(
            "/api/memory/add_knowledge",
            ("POST",),
            service="mcp",
            handler="api_memory_add_knowledge",
            request={
                "body": {
                    "content": _field("string", required=True),
                    "source_file": _field("string", default=""),
                    "importance": _field("integer", default=5, min=1, max=10),
                    "created_at": _field("string", default=""),
                    "category": _field("string", default=""),
                    "tags": _field("array", default=[]),
                    "confidence": _field("number", default=1.0),
                    "source_memory_ids": _field("array"),
                    "episode_id": _field("string", default=""),
                    "importance_source": _field("string"),
                    "protected": _field("boolean", default=False),
                }
            },
            response={
                "format": "json",
                "fields": {"success": "boolean", "layer": "cold"},
                "error_field": "error",
            },
            status_codes=[200, 500],
            notes="legacy error string field; cold layer unavailable returns 500",
        )
    )
    routes.append(
        _route(
            "/api/memories/recent",
            ("GET",),
            service="mcp",
            handler="api_memories_recent",
            request={
                "query": {
                    "since": _field("string", default=""),
                    "limit": _field("integer", default=200, min=1, max=1000),
                    "offset": _field("integer", default=0, min=0),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "results": "array",
                    "count": "integer",
                    "total": "integer",
                    "offset": "integer",
                    "limit": "integer",
                    "truncated": "boolean",
                    "has_more": "boolean",
                    "truncated_by": "string|null",
                    "invalid_created_at": "integer",
                    "paging": "object",
                    "next_offset": "integer",
                    "next_cursor": "string",
                    "remaining": "integer",
                },
                "error_field": "error",
            },
            status_codes=[200, 503, 500],
        )
    )
    routes.append(
        _route(
            "/api/memories/processed",
            ("POST",),
            service="mcp",
            handler="api_memories_processed",
            request={
                "body": {
                    "memory_ids": _field(
                        "array<string>", required=True, description="non-empty"
                    ),
                    "bit": _field("integer", default=0, min=0, max=7),
                    "value": _field("integer", default=1, enum=[0, 1]),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "success": "boolean",
                    "bit": "integer",
                    "value": "integer",
                    "updated": "integer",
                    "failed": "integer",
                    "failed_ids": "array<string>",
                },
                "error_field": "error",
            },
            status_codes=[200, 400, 503],
        )
    )
    routes.append(
        _route(
            "/api/memories/status",
            ("POST",),
            service="mcp",
            handler="api_memories_status",
            request={
                "body": {
                    "memory_ids": _field("array<string>", required=True),
                    "status": _field(
                        "string",
                        required=True,
                        enum=["active", "superseded", "archived", "deleted"],
                    ),
                    "superseded_by": _field("string", default=""),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "updated": "integer",
                    "failed": "integer",
                    "retired": "integer",
                    "failed_ids": "array<string>",
                },
                "error_field": "error",
            },
            status_codes=[200, 400, 500, 503],
        )
    )
    routes.append(
        _route(
            "/api/memories/archive",
            ("GET", "POST"),
            service="mcp",
            handler="api_memories_archive",
            request={
                "body": {
                    "action": _field(
                        "string",
                        required=True,
                        enum=["run", "rollback"],
                    )
                }
            },
            response={
                "format": "json",
                "get_fields": {
                    "hot_archived": "integer",
                    "archive_points": "integer",
                },
                "post_fields": {
                    "action": "string",
                    "archived_hot": "integer",
                    "cold_archived": "integer",
                    "cold_decayed": "integer",
                    "hot_archived": "integer",
                    "archive_points": "integer",
                },
                "error_field": "error",
            },
            status_codes=[200, 400, 500, 503],
        )
    )
    routes.append(
        _route(
            "/api/memory/schedules",
            ("GET",),
            service="mcp",
            handler="api_memory_schedules",
            response={
                "format": "json",
                "success_envelope": True,
                "fields": {
                    "ok": "boolean",
                    "schedules": "object",
                    "conventions": "object",
                },
                "schedule_fields": {
                    "task": "string",
                    "status": "string",
                    "enabled": "boolean",
                    "last_started_at": "string|null",
                    "last_finished_at": "string|null",
                    "last_duration_ms": "integer|null",
                    "last_error": "string",
                    "last_trace_id": "string|null",
                    "last_result": "object",
                    "next_run_at": "string|null",
                    "interval_seconds": "number|null",
                },
            },
            errors=[ERROR_INTERNAL],
            notes="read-only archive/consolidation/replay/pending_reconcile status",
        )
    )
    routes.append(
        _route(
            "/api/memory/anchor-summaries",
            ("GET",),
            service="mcp",
            handler="api_memory_anchor_summaries",
            response={
                "format": "json",
                "success_envelope": True,
                "fields": {
                    "ok": "boolean",
                    "queue": {
                        "size": "integer",
                        "max": "integer",
                        "dropped": "integer",
                        "enqueued": "integer",
                        "completed": "integer",
                        "failed": "integer",
                        "deduped": "integer",
                        "skipped": "integer",
                    },
                    "inflight": "array",
                    "db": {
                        "rows": "integer",
                        "ok": "integer",
                        "error": "integer",
                        "stale": "integer",
                        "missing": "integer",
                        "oldest_stale_updated_at": "string|null",
                    },
                },
            },
            errors=[ERROR_INTERNAL],
            notes="read-only anchor summary refresh queue and cache status",
        )
    )
    routes.append(
        _route(
            "/api/memories/promote",
            ("POST",),
            service="mcp",
            handler="api_memories_promote",
            request={
                "body": {
                    "source_scope_id": _field("string", required=True),
                    "target_scope_id": _field("string", required=True),
                    "memory_ids": _field("array<string>", required=True),
                    "reason": _field("string", default=""),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "source_scope_id": "string",
                    "target_scope_id": "string",
                    "promoted": "array<string>",
                    "sources": "array<string>",
                    "skipped": "array<string>",
                    "audit_ids": "array<integer>",
                    "edges": "integer",
                    "count": "integer",
                },
                "error_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                    "detail": "string",
                },
            },
            errors=[
                ERROR_INVALID_REQUEST,
                "scope_forbidden",
                "scope_invalid",
                "unauthorized",
            ],
            status_codes=[200, 400, 403],
            notes=(
                "admin/local only; source must be readable, target writable; "
                "shared target requires admin"
            ),
        )
    )
    routes.append(
        _route(
            "/api/memory/network/promote",
            ("POST",),
            service="mcp",
            handler="api_memory_network_promote",
            request={
                "body": {
                    "source_scope_id": _field("string", required=True),
                    "target_scope_id": _field("string", required=True),
                    "from_neuron": _field("string", required=True),
                    "to_neuron": _field("string", required=True),
                    "network_id": _field("string", default=""),
                    "target_network_id": _field("string", default=""),
                    "weight": _field("number", default=0.5),
                    "reason": _field("string", default=""),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "synapse_id": "integer",
                    "promoted": "boolean",
                },
                "error_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                    "detail": "string",
                },
            },
            errors=[
                ERROR_INVALID_REQUEST,
                "scope_forbidden",
                "scope_invalid",
                "unauthorized",
            ],
            status_codes=[200, 400, 403],
            notes=(
                "admin/local only; source must be readable, target writable; "
                "shared target requires admin"
            ),
        )
    )
    routes.append(
        _route(
            "/api/memory/snapshot/export",
            ("POST",),
            service="mcp",
            handler="api_memory_snapshot_export",
            request={
                "body": {
                    "target_dir": _field("string", required=True),
                    "batch_size": _field("integer", default=256, min=1, max=10000),
                    "max_points": _field("integer", min=0),
                    "time_budget_seconds": _field("number", min=0),
                    "scope_ids": _field(
                        "string",
                        description='Use "all" with admin role for a full-tenant export',
                    ),
                    "full_tenant": _field("boolean", default=False),
                }
            },
            response={
                "format": "json",
                "success_envelope": True,
                "fields": {
                    "ok": "boolean",
                    "tenant_id": "string",
                    "scope_ids": "string|array<string>",
                    "schema": "string",
                    "schema_version": "integer",
                    "status": "string",
                    "embedder": "object",
                    "collections": "array",
                    "collection_names": "array<string>",
                    "point_count": "integer",
                    "payload_count": "integer",
                    "shard_count": "integer",
                    "shards": "array",
                    "cursor": "object",
                },
                "error_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                    "detail": "string",
                },
            },
            errors=[
                ERROR_INVALID_REQUEST,
                ERROR_INTERNAL,
                "snapshot_locked",
                "snapshot_timeout",
                "snapshot_missing_dir",
                "snapshot_invalid_manifest",
                "snapshot_embedder_mismatch",
                "snapshot_point_mismatch",
                "snapshot_quota_exceeded",
                "snapshot_invalid_state",
            ],
            status_codes=[200, 400, 404, 409, 413, 500, 504],
        )
    )
    routes.append(
        _route(
            "/api/memory/snapshot/restore",
            ("POST",),
            service="mcp",
            handler="api_memory_snapshot_restore",
            request={"body": {"source_dir": _field("string", required=True)}},
            response={
                "format": "json",
                "success_envelope": True,
                "fields": {
                    "ok": "boolean",
                    "status": "string",
                    "source_dir": "string",
                    "cold_path": "string",
                    "hot_path": "string",
                    "collections": "array<string>",
                    "cold_collections": "array<string>",
                    "hot_collections": "array<string>",
                    "point_count": "integer",
                    "payload_count": "integer",
                    "shard_count": "integer",
                    "backups": "array<string>",
                },
                "error_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                    "detail": "string",
                },
            },
            errors=[
                ERROR_INVALID_REQUEST,
                ERROR_INTERNAL,
                "snapshot_missing_dir",
                "snapshot_invalid_manifest",
                "snapshot_incomplete",
                "snapshot_embedder_mismatch",
                "snapshot_point_mismatch",
                "snapshot_quota_exceeded",
                "snapshot_invalid_state",
                "snapshot_locked",
            ],
            status_codes=[200, 400, 404, 409, 413, 500],
        )
    )

    routes.append(
        _route(
            "/api/consolidation/run",
            ("POST",),
            service="mcp",
            handler="api_consolidation_run",
            request={
                "body": {
                    "job": _field("string", default="daily", enum=["daily", "weekly"]),
                    "now": _field("string", description="ISO datetime"),
                    "dry_run": _field("boolean", default=False),
                }
            },
            response={
                "format": "json",
                "fields": {"job": "string", "now": "string"},
                "notes": "result fields of the selected consolidation job",
            },
        )
    )
    routes.append(
        _route(
            "/api/retrieval/stats",
            ("GET",),
            service="mcp",
            handler="api_retrieval_stats",
            request={
                "query": {
                    "limit": _field("integer", default=50, min=1),
                }
            },
            response={
                "format": "json",
                "fields": {
                    "stats": {
                        "samples": "integer",
                        "by_status": "object",
                        "by_tool": "object",
                        "latency_p50": "number|null",
                        "latency_p95": "number|null",
                        "write_errors": "integer",
                    },
                    "recent": "array",
                },
            },
        )
    )
    routes.append(
        _route(
            "/api/retrieval/rebuild",
            ("POST",),
            service="mcp",
            handler="api_retrieval_rebuild",
            request={
                "body": {
                    "target": _field("string", default="all"),
                    "model": _field("string", description="default EMBEDDER_MODEL"),
                }
            },
            response={
                "format": "json",
                "fields": {"started": "boolean", "status": "object"},
            },
        )
    )
    routes.append(
        _route(
            "/api/retrieval/rebuild/status",
            ("GET",),
            service="mcp",
            handler="api_retrieval_rebuild_status",
            response={
                "format": "json",
                "fields": {
                    "running": "boolean",
                    "target": "string",
                    "model": "string",
                    "done": "integer",
                    "total": "integer",
                    "error": "string",
                    "stage": "string",
                },
            },
        )
    )
    routes.append(
        _route(
            "/api/retrieval/diagnose",
            ("POST",),
            service="mcp",
            handler="api_retrieval_diagnose",
            request={"body": {"query": _field("string", default="")}},
            response={
                "format": "json",
                "fields": {
                    "query": "string",
                    "hot_ready": "boolean",
                    "collection": "string",
                    "points": "integer",
                    "embed_len": "integer|null",
                    "store_search": "object",
                    "keyword": "object",
                    "mem0_search": "integer",
                    "rows": "array",
                    "floors_path": "string",
                    "floors": "object",
                },
            },
        )
    )
    routes.append(
        _route(
            "/api/retrieval/calibrate",
            ("POST",),
            service="mcp",
            handler="api_retrieval_calibrate",
            request={
                "body": {
                    "tag": _field("string", description="default EMBEDDER_SPEC.tag"),
                    "write": _field("boolean", default=True),
                }
            },
            response={
                "format": "json",
                "fields": {"tag": "string", "written": "string|null"},
            },
        )
    )

    storage_errors = sorted([*ERROR_NAMESPACES["storage"], "unauthorized"])
    routes.append(
        _route(
            "/api/storage/health",
            ("GET",),
            service="mcp",
            handler="api_storage_health",
            response={
                "format": "json",
                "fields": {
                    "ok": "boolean",
                    "driver": "string",
                    "ready": "boolean",
                    "failures": "integer",
                    "reason_code": "string",
                    "trace_id": "string",
                    "request_id": "string",
                },
            },
            errors=storage_errors,
            auth="admin",
            status_codes=[200, 403, 501, 503],
        )
    )
    routes.append(
        _route(
            "/api/storage/capabilities",
            ("GET",),
            service="mcp",
            handler="api_storage_capabilities",
            response={
                "format": "json",
                "fields": {
                    "ok": "boolean",
                    "driver": "string",
                    "ports": "object",
                    "reason_code": "string",
                    "trace_id": "string",
                    "request_id": "string",
                },
            },
            auth="admin",
            errors=storage_errors,
            status_codes=[200, 400, 403, 501],
        )
    )
    for path, handler, body_fields, response_fields in (
        (
            "/api/storage/migrate",
            "api_storage_migrate",
            {
                "source": _field("string", required=True),
                "cursor": _field("string", default=""),
                "limit": _field("integer", default=200, min=0, max=200),
            },
            {
                "ok": "boolean",
                "reason_code": "string",
                "trace_id": "string",
                "request_id": "string",
                "backup": "string",
                "processed": "integer",
                "total": "integer",
                "next_cursor": "string",
                "truncated": "boolean",
            },
        ),
        (
            "/api/storage/backup",
            "api_storage_backup",
            {
                "cursor": _field("string", default=""),
                "limit": _field("integer", default=200, min=0, max=200),
            },
            {
                "ok": "boolean",
                "reason_code": "string",
                "trace_id": "string",
                "request_id": "string",
                "snapshot_version": "integer",
                "items": "array",
                "total": "integer",
                "next_cursor": "string",
                "truncated": "boolean",
            },
        ),
        (
            "/api/storage/restore",
            "api_storage_restore",
            {
                "items": _field("array", required=True),
                "cursor": _field("string", default=""),
                "limit": _field("integer", default=200, min=0, max=200),
            },
            {
                "ok": "boolean",
                "reason_code": "string",
                "trace_id": "string",
                "request_id": "string",
                "processed": "integer",
                "total": "integer",
                "next_cursor": "string",
                "truncated": "boolean",
            },
        ),
    ):
        routes.append(
            _route(
                path,
                ("POST",),
                service="mcp",
                handler=handler,
                request={"body": body_fields},
                response={"format": "json", "fields": response_fields},
                auth="admin",
                errors=storage_errors,
                status_codes=[200, 400, 403, 501],
            )
        )

    mesh_auth = "mesh guard: loopback or Bearer token"
    mesh_tail = ["invalid_origin", "invalid_host", "unauthorized"]
    mesh_cards = {
        "schema_version": "string",
        "id": "string",
        "name": "string",
        "kind": "workspace|agent|gateway|custom",
        "owner_gateway": "string",
        "transport": "directory|http",
        "endpoint": "string",
        "capabilities": "array<string>",
        "metadata": "object",
        "status": "offline|starting|ready|pending|busy|blocked",
        "start_command": "string|null",
        "startable": "boolean",
        "heartbeat_at": "string",
        "ttl_seconds": "integer",
    }
    routes.append(
        _route(
            "/mesh/register",
            ("POST",),
            service="mesh",
            kind="mesh",
            handler="register",
            request={
                "body": {
                    "card": {"type": "object", "fields": mesh_cards},
                    "fields": mesh_cards,
                }
            },
            response={
                "format": "json",
                "fields": {"ok": "boolean", "card": "object"},
                "error_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                    "detail": "string",
                },
            },
            errors=MESH_ERRORS + mesh_tail,
            auth=mesh_auth + "; local source only",
            notes="remote clients rejected before parsing",
        )
    )
    routes.append(
        _route(
            "/mesh/deregister",
            ("POST",),
            service="mesh",
            kind="mesh",
            handler="deregister",
            request={"body": {"service_id": _field("string", required=True)}},
            response={
                "format": "json",
                "fields": {"ok": "boolean", "service_id": "string"},
            },
            errors=MESH_ERRORS + mesh_tail,
            auth=mesh_auth + "; local source only",
            status_codes=[200, 404],
        )
    )
    routes.append(
        _route(
            "/mesh/send",
            ("POST",),
            service="mesh",
            kind="mesh",
            handler="send",
            request={
                "body": {
                    "message": {
                        "type": "object",
                        "fields": {
                            "id": "string",
                            "sender": "string",
                            "recipient": "string",
                            "kind": "notify|task|reply|control",
                            "payload": "object",
                            "reply_to": "string|null",
                            "sent_at": "string",
                        },
                    },
                    "sender_card": "object",
                }
            },
            response={
                "format": "json",
                "fields": {
                    "ok": "boolean",
                    "message_id": "string",
                    "error_code": "string",
                    "detail": "string",
                    "startable": "boolean",
                },
            },
            errors=MESH_ERRORS + mesh_tail,
            auth=mesh_auth,
        )
    )
    routes.append(
        _route(
            "/mesh/heartbeat",
            ("POST",),
            service="mesh",
            kind="mesh",
            handler="heartbeat",
            request={
                "body": {
                    "service_id": _field("string", required=True),
                    "status": _field(
                        "string",
                        enum=[
                            "offline",
                            "starting",
                            "ready",
                            "pending",
                            "busy",
                            "blocked",
                        ],
                    ),
                }
            },
            response={
                "format": "json",
                "fields": {"ok": "boolean", "error_code": "string"},
            },
            errors=MESH_ERRORS + mesh_tail,
            auth=mesh_auth,
        )
    )
    routes.append(
        _route(
            "/mesh/services",
            ("GET",),
            service="mesh",
            kind="mesh",
            handler="services",
            request={
                "query": {
                    "remote": _field("string", default="1", enum=["0", "1"]),
                }
            },
            response={
                "format": "json",
                "fields": {"ok": "boolean", "services": "array<card>"},
            },
            errors=mesh_tail,
            auth=mesh_auth,
        )
    )
    routes.append(
        _route(
            "/mesh/services/{service_id}",
            ("GET",),
            service="mesh",
            kind="mesh",
            handler="service",
            request={"path_params": {"service_id": _field("string", required=True)}},
            response={
                "format": "json",
                "fields": {"ok": "boolean", "card": "object"},
                "error_fields": {
                    "ok": "boolean",
                    "error_code": "string",
                },
            },
            errors=["target_unknown"] + mesh_tail,
            auth=mesh_auth,
        )
    )
    routes.append(
        _route(
            "/mesh/health",
            ("GET",),
            service="mesh",
            kind="health",
            handler="health",
            response={
                "format": "json",
                "fields": {"ok": "boolean", "gateway": "string"},
            },
            errors=mesh_tail,
            auth=mesh_auth,
            notes="gateway identity health, not the service status envelope",
        )
    )
    routes.append(
        _route(
            "/.well-known/agent-card.json",
            ("GET",),
            service="mesh",
            kind="mesh",
            handler="agent_card",
            response={"format": "json", "fields": mesh_cards},
            errors=mesh_tail,
            auth=mesh_auth,
            notes="ServiceCard of the gateway endpoint",
        )
    )

    routes.append(
        _route(
            "/",
            ("GET", "POST", "DELETE"),
            service="mcp",
            kind="mcp",
            handler="mcp.streamable_http_app",
            transport="mcp-streamable-http",
            request={
                "body": {
                    "jsonrpc": "string",
                    "id": "string|integer",
                    "method": "string",
                    "params": "object",
                }
            },
            response={
                "format": "mcp-jsonrpc",
                "streaming": "SSE response stream",
                "notes": "notifications/progress requires SSE; JSON response mode disabled",
            },
            errors=[ERROR_CONTRACT_VERSION_MISMATCH],
            streaming=True,
            sse=True,
            notes="stateless HTTP transport, json_response=False",
        )
    )
    routes.append(
        _route(
            "/mcp",
            ("GET", "POST", "DELETE"),
            service="mcp",
            kind="mcp",
            handler="mcp.streamable_http_app",
            transport="mcp-streamable-http",
            request={
                "body": {
                    "jsonrpc": "string",
                    "id": "string|integer",
                    "method": "string",
                    "params": "object",
                }
            },
            response={
                "format": "mcp-jsonrpc",
                "streaming": "SSE response stream",
            },
            errors=[ERROR_CONTRACT_VERSION_MISMATCH],
            streaming=True,
            sse=True,
            notes="alias mounted at /mcp alongside /",
        )
    )
    routes.append(
        _route(
            "/health",
            ("GET",),
            service="mcp",
            kind="health",
            handler="health_route",
            response={
                "format": "json",
                "fields": {
                    "status": "ok|degraded",
                    "service": "string",
                    "ready": "boolean",
                    "components": "object",
                    "tenant_id": "string",
                    "auth_mode": "string",
                    "memory_network": "object|{error:string}",
                    "quality": {
                        "enabled": "boolean",
                        "profiles": "array<string>",
                        "llm_configured": "boolean",
                        "cache_enabled": "boolean",
                        "store_ok": "boolean",
                        "store_error": "string|null",
                        "circuit_open": "array<string>",
                    },
                    "schedules": "object",
                    "error": "string",
                },
                "health_status_enum": list(HEALTH_STATUSES),
                "conventions_ref": "health",
            },
            status_codes=[200, 400],
            notes="health answers 200 when a tenant context is resolved (even when degraded), 400 on invalid tenant context",
        )
    )

    proxy_routes = [
        ("/health", ("*",), "handle_health", "health", {}),
        (
            "/usage/summary",
            ("GET",),
            "handle_usage_summary",
            "usage",
            {
                "query": {"days": _field("integer", default=7, min=1, max=90)},
            },
        ),
        (
            "/usage/tools",
            ("GET",),
            "handle_usage_tools",
            "usage",
            {
                "query": {"days": _field("integer", default=7, min=1, max=90)},
            },
        ),
        (
            "/usage/layers",
            ("GET",),
            "handle_usage_layers",
            "usage",
            {
                "query": {
                    "level": _field("string", default="core"),
                    "limit": _field("integer", default=50, min=0),
                    "offset": _field("integer", default=0, min=0),
                }
            },
        ),
        ("/open/{path:.*}", ("*",), "handle_proxy", "proxy", {}),
        ("/raw/{path:.*}", ("*",), "handle_proxy", "proxy", {}),
        ("/v1/{path:.*}", ("*",), "handle_proxy", "proxy", {}),
    ]
    for path, methods, handler, kind, request in proxy_routes:
        if kind == "health":
            response = {
                "format": "json",
                "fields": {"status": "ok"},
                "conventions_ref": "health",
            }
            notes = "aiohttp proxy health"
            streaming = False
        elif kind == "usage":
            if path == "/usage/summary":
                fields = {
                    "input_tokens": "integer",
                    "output_tokens": "integer",
                    "cache_read_tokens": "integer",
                    "total_requests": "integer",
                    "invalid_requests": "integer",
                }
            elif path == "/usage/tools":
                fields = {
                    "days": "integer",
                    "total_calls": "integer",
                    "legacy_calls": "integer",
                    "tools": "array",
                }
            else:
                fields = {"items": "array"}
            response = {"format": "json", "fields": fields}
            notes = ""
            streaming = False
        else:
            response = {
                "format": "anthropic|openai proxy pass-through",
                "streaming": "upstream SSE when client requests stream",
            }
            notes = (
                "/v1 is native, /open legacy alias, /raw transparent no-rewrite; "
                "path normalized into upstream"
            )
            streaming = True
        routes.append(
            _route(
                path,
                methods,
                service="proxy",
                kind=kind,
                handler=handler,
                transport="aiohttp",
                request=request,
                response=response,
                auth="local bind 127.0.0.1",
                errors=["proxy_not_configured", "upstream_error"],
                status_codes=[200, 400, 401, 402, 403, 404, 410, 429, 500, 502, 503],
                streaming=streaming,
                sse=kind in ("proxy",),
                notes=notes,
            )
        )
    return routes


def _validate_error_codes(routes: list[dict[str, Any]]) -> None:
    from agent_gateway.core.conventions import is_registered_error

    for route in routes:
        for code in route["error_codes"]:
            if not is_registered_error(code):
                raise ValueError(f"unregistered error code {code} on {route['path']}")


def api_contract() -> dict[str, Any]:
    routes = _routes()
    _validate_error_codes(routes)
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions": {
            "file": "conventions.json",
            "error_namespaces": sorted(ERROR_NAMESPACES),
            "error_registry": "reuse conventions.json errors.namespaces",
            "envelopes": {
                "success": "success_envelope: {ok: true, ...fields}",
                "error": "error_envelope: {ok: false, error_code: string, ...}",
                "legacy_error": "some memory REST routes keep {error: string}",
            },
            "time_format": "UTC RFC3339 milliseconds",
            "trace_header": "X-Trace-Id",
        },
        "route_count": len(routes),
        "services": sorted({route["service"] for route in routes}),
        "exception_routes": [
            {
                "path": route["path"],
                "service": route["service"],
                "reason": "streaming/SSE response stream",
            }
            for route in routes
            if route["streaming"] or route["sse"]
        ],
        "health_routes": [
            {
                "path": route["path"],
                "service": route["service"],
                "methods": route["methods"],
            }
            for route in routes
            if route["kind"] == "health"
        ],
        "authentication": {
            "modes": ["local", "jwt"],
            "local": {
                "tenant": "local tenant only",
                "transport": "loopback requests only",
                "admin": True,
            },
            "jwt": {
                "transport": "Authorization: Bearer <token>",
                "issuer_config": "server.auth.jwt.issuer",
                "audience_config": "server.auth.jwt.audience",
                "tenant_header": "x-tenant-id must match the token tenant claim when present",
                "claims": {
                    "tenant_id": {
                        "config": "server.auth.jwt.tenantClaim",
                        "required": True,
                    },
                    "sub": {
                        "config": "server.auth.jwt.userClaim",
                        "required": True,
                    },
                    "agent_id": {
                        "config": "server.auth.jwt.agentClaim",
                        "required": False,
                    },
                    "scope_ids": {
                        "config": "server.auth.jwt.scopeClaim",
                        "required": True,
                        "description": "readable scope ids as an array or comma/space separated string",
                    },
                    "writable_scope_ids": {
                        "required": False,
                        "description": (
                            "writable scope ids; omitted defaults to the caller's personal "
                            "scope (must be readable), an explicit empty array grants zero "
                            "write access; every entry must be readable"
                        ),
                    },
                    "active_scope_id": {
                        "required": False,
                        "description": "must be readable; defaults to personal scope when readable",
                    },
                },
                "members": {
                    "config": "server.auth.members",
                    "description": (
                        "required for named JWT tenants; list, comma string, tenant "
                        'mapping object or ["*"]; enforced fail-closed'
                    ),
                },
            },
        },
        "routes": routes,
    }
