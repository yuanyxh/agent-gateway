"""Memory lifecycle, retrieval, archive, snapshot and schedule contract."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.config_schema import CONFIG_KEYS as _CONFIG_KEYS
from agent_gateway.core.config_schema import config_ref
from agent_gateway.core.observability import Event, event_fields

from agent_gateway.core import storage
from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DOMAIN_STATUSES,
    ERROR_NAMESPACES,
    ERROR_SNAPSHOT_LOCKED,
    TIMESTAMP_FORMAT,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
)
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.memory_lifecycle import (
    ARCHIVED_AT_FIELD,
    COLD_STALE_FIELD,
    COLD_SOURCE_MEMORY_IDS_FIELD,
    DELETED_AT_FIELD,
    DISPUTED_AT_FIELD,
    OWNER_AGENT_FIELD,
    PROCESSED_CONSUMED_MASK,
    PROCESSED_FIELD,
    PROCESSED_RETIRED_MASK,
    PROCESSED_SUMMARIZED_MASK,
    REVISION_FIELD,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_FIELD,
    STATUS_HIDDEN,
    STATUS_SUPERSEDED,
    SUPERSEDED_AT_FIELD,
    SUPERSEDED_BY_FIELD,
    SUPERSES_FIELD,
    VISIBILITY_FIELD,
)
from agent_gateway.core.models import (
    DEFAULT_MODEL_ID,
    LEGACY_TAG,
    index_name,
    model_spec,
    model_tag,
)
from agent_gateway.core.prompt_catalog import BASELINE_LANG
from agent_gateway.services.memory import archive, schedule_status, snapshot
from agent_gateway.services.retrieval.gate import thresholds
from agent_gateway.services.retrieval import tuning

__all__ = ["memory_contract"]

_CONFIG_REF_FIELDS = ("path", "type", "default", "owner", "env")


def _collection_identity(tag: str) -> dict[str, Any]:
    return {
        "tag": tag,
        "cold_collection": index_name("knowledge_base", tag),
        "hot_root": index_name("mem0", tag),
        "hot_collection": "mem0",
        "archive_collection": "mem0" + archive.ARCHIVE_COLLECTION_SUFFIX,
        "shared_namespace_suffix": "_t_<slug>_<sha256(tenant_id NUL root)[:8]>",
    }


def _snapshot_section() -> dict[str, Any]:
    from agent_gateway.services.memory import store

    return {
        "schema": snapshot.SNAPSHOT_SCHEMA,
        "schema_version": snapshot.SNAPSHOT_SCHEMA_VERSION,
        "manifest_name": snapshot.MANIFEST_NAME,
        "shards_dir": snapshot.SHARDS_DIR,
        "archive_relative_dir": storage.MEMORY_SNAPSHOT_DIR,
        "archive_root": "GATEWAY_HOME",
        "default_batch_size": snapshot.DEFAULT_BATCH_SIZE,
        "max_batch_size": snapshot.MAX_BATCH_SIZE,
        "status_values": list(DOMAIN_STATUSES["snapshot_status"]),
        "restore_status_values": list(DOMAIN_STATUSES["snapshot_restore_status"]),
        "stores": list(snapshot.STORE_IDS),
        "manifest_required_fields": list(snapshot.MANIFEST_REQUIRED_FIELDS),
        "embedder_identity_fields": list(snapshot.EMBEDDER_IDENTITY_FIELDS),
        "store_ids": list(snapshot.STORE_IDS),
        "collection_required_fields": list(snapshot.COLLECTION_REQUIRED_FIELDS),
        "shard_required_fields": list(snapshot.SHARD_REQUIRED_FIELDS),
        "top_shard_required_fields": list(snapshot.TOP_SHARD_REQUIRED_FIELDS),
        "vector_config_kinds": list(snapshot.VECTOR_CONFIG_KINDS),
        "manifest_fields": {
            "schema": snapshot.SNAPSHOT_SCHEMA,
            "schema_version": snapshot.SNAPSHOT_SCHEMA_VERSION,
            "status": "incomplete|complete|failed",
            "embedder": {
                "model": "string",
                "tag": "string",
                "dims": "integer",
                "identity": "string tag:dims[:prefix_sha1_8]",
                "query_prefix": "string",
                "doc_prefix": "string",
                "max_tokens": "integer",
            },
            "collections": {
                "store": "cold|hot",
                "name": "string",
                "point_count": "integer",
                "payload_count": "integer",
                "expected_point_count": "integer",
                "vector_config": "dense|named size/distance",
                "sparse_vectors": "array<string>",
                "status": "pending|incomplete|complete",
                "cursor": "json nullable scroll offset",
                "shards": "array<{file,point_count,payload_count,sha256}>",
            },
            "point_count": "integer",
            "payload_count": "integer",
            "expected_point_count": "integer",
            "shard_count": "integer",
            "shards": "array flattened shard entries",
            "cursor": "object map <store>:<collection> -> offset",
        },
        "shard_layout": {
            "pattern": "shards/<store>_<collection>_<seq:06d>.jsonl",
            "format": "jsonl",
            "encoding": "utf-8",
            "point_record_fields": ["id", "vector", "payload"],
        },
        "host_validation": {
            "before_restore": [
                "schema",
                "schema_version",
                "contract_version",
                "status == complete",
                "embedder.model",
                "embedder.tag",
                "embedder.dims",
                "embedder.identity",
                "collections[].store",
                "collections[].name",
                "collections[].vector_config size",
                "collections[].point_count",
                "point_count",
                "shard_count",
            ],
            "fields": {
                "collection_names": "collection list with store-qualified names",
                "embedder_model": "embedder.model equals current EMBEDDER_MODEL",
                "embedder_tag": "embedder.tag equals current model tag",
                "embedder_dims": "embedder.dims equals current vector dims",
                "point_count": "sum of collection points equals manifest point_count",
            },
            "errors": {
                "snapshot_missing_dir": {
                    "meaning": "snapshot source directory or shard file missing",
                    "remedy": "export a snapshot via memorySnapshot export before restore",
                },
                "snapshot_invalid_manifest": {
                    "meaning": "manifest schema/version/fields/shards malformed",
                    "remedy": "re-export a valid snapshot",
                },
                "snapshot_incomplete": {
                    "meaning": "manifest status is incomplete or failed (partial export)",
                    "remedy": "resume memorySnapshot export with the same target_dir",
                },
                "snapshot_invalid_state": {
                    "meaning": "manifest status or target directory is not usable",
                    "remedy": "inspect manifest state and re-export a valid snapshot",
                },
                "snapshot_embedder_mismatch": {
                    "meaning": "embedder model/tag/dims/identity or vector dims differ",
                    "remedy": "use matching embedder config or re-export with current embedder",
                },
                "snapshot_point_mismatch": {
                    "meaning": "shard/collection/manifest point or payload counts differ",
                    "remedy": "re-export snapshot; do not import partial shards",
                },
                "snapshot_quota_exceeded": {
                    "meaning": "point count exceeds max_points quota",
                    "remedy": "raise max_points or reduce source data",
                },
                "snapshot_locked": {
                    "meaning": "local Qdrant storage lock held by another instance",
                    "remedy": "stop the holding process or use the running server endpoint",
                },
                "snapshot_timeout": {
                    "meaning": "export time budget reached with shards and cursor kept",
                    "remedy": "resume memorySnapshot export with the same target_dir",
                },
            },
            "rebuild_entry": {
                "entry": "memorySnapshot",
                "module": "agent_gateway.services.memory.snapshot",
                "commands": ["validate", "export", "restore"],
                "server_export_endpoint": "/api/memory/snapshot/export",
                "server_restore_endpoint": "/api/memory/snapshot/restore",
            },
        },
        "error_codes": sorted(ERROR_NAMESPACES["memory"]),
        "cli": {
            "entry": "memorySnapshot",
            "module": "agent_gateway.services.memory.snapshot",
            "bootstrap": (
                'python -c "import sys; from agent_gateway.services.memory.snapshot '
                'import main; sys.exit(main())"'
            ),
            "commands": ["export", "restore", "validate"],
            "arguments": {
                "export": [
                    "--target-dir",
                    "--qdrant-path",
                    "--hot-path",
                    "--batch-size",
                    "--max-points",
                    "--time-budget-seconds",
                ],
                "restore": [
                    "--source-dir",
                    "--qdrant-path",
                    "--hot-path",
                    "--batch-size",
                ],
                "validate": ["--source-dir"],
            },
            "defaults": {
                "qdrant_path": "<GATEWAY_HOME>/data/qdrant",
                "hot_path": "<qdrant_path>/<index_name('mem0', tag)>",
                "hot_path_derivation": "derived from final resolved cold_path when --hot-path is omitted",
            },
            "empty_dataset": {
                "supported": True,
                "zero_collections": "export writes complete manifest with collections=[] and point_count=0; validate accepts; restore creates empty cold/hot roots",
                "zero_point_collection": "collection exported with point_count=0 and shards=[]; validate accepts",
            },
            "exit_codes": dict(snapshot.CLI_EXIT_CODES),
            "output": {
                "format": "json",
                "success_stream": "stdout",
                "error_stream": "stderr",
                "success_fields": ["ok", "operation", "entry"],
                "error_fields": [
                    "ok",
                    "operation",
                    "entry",
                    "error_code",
                    "detail",
                ],
            },
            "server_required": False,
            "export_without_server": {
                "supported": True,
                "failure_error_code": ERROR_SNAPSHOT_LOCKED,
                "failure_semantics": (
                    "server or another Qdrant client holds the local storage lock; "
                    "stop it or use the server endpoint"
                ),
            },
            "restore_without_server": {
                "supported": True,
                "note": "host Setup can validate/restore before starting the MCP service",
            },
        },
        "schema_version_of_sqlite": store.SCHEMA_VERSION,
    }


def _schedules_section() -> dict[str, Any]:
    return {
        "endpoint": "/api/memory/schedules",
        "method": "GET",
        "response_envelope": "success_envelope",
        "fields": [
            "ok",
            "schedules",
            "conventions",
        ],
        "tasks": list(schedule_status.TASK_NAMES),
        "status_values": list(schedule_status.STATUS_VALUES),
        "task_fields": [
            "task",
            "status",
            "enabled",
            "last_started_at",
            "last_finished_at",
            "last_duration_ms",
            "last_error",
            "last_trace_id",
            "last_result",
            "next_run_at",
            "interval_seconds",
        ],
        "trace": {
            "header": TRACE_ID_HEADER,
            "pattern": TRACE_ID_PATTERN,
            "field": "last_trace_id",
        },
        "time": {
            "format": TIMESTAMP_FORMAT,
            "timezone": "UTC",
            "fields": ["last_started_at", "last_finished_at", "next_run_at"],
        },
        "log_event": Event.SCHEDULE_RUN.value,
        "log_fields": list(event_fields("schedule_run")),
        "conventions_ref": "conventions.json",
    }


def _known_model_catalog() -> list[dict[str, Any]]:
    from agent_gateway.core import models as model_mod
    from agent_gateway.core.embedder import resolve_embedder_dims

    model_ids = sorted(set(model_mod._MODEL_TAGS) | set(model_mod._MODEL_MAX_TOKENS))
    catalog: list[dict[str, Any]] = []
    for model_id in model_ids:
        dims = resolve_embedder_dims(model_id)
        spec = model_mod.model_spec(model_id, dims)
        catalog.append(
            {
                "model": spec.id,
                "tag": spec.tag,
                "dims": int(spec.dims),
                "max_tokens": int(spec.max_tokens),
                "query_prefix": spec.query_prefix,
                "doc_prefix": spec.doc_prefix,
                "identity": spec.identity,
                "cold_collection": index_name("knowledge_base", spec.tag),
                "hot_root_name": index_name("mem0", spec.tag),
                "archive_collection": f"mem0{archive.ARCHIVE_COLLECTION_SUFFIX}",
                "is_legacy_tag": spec.tag == LEGACY_TAG,
            }
        )
    return catalog


def _embedder_section() -> dict[str, Any]:
    default_spec = model_spec(DEFAULT_MODEL_ID, 384)
    catalog = _known_model_catalog()
    layout = StorageLayout.from_config(TenantContext.default_local())
    spec = layout.embedder_spec
    current_identity = {
        "model": layout.embedder_model,
        "tag": spec.tag,
        "dims": int(layout.embedder_dims),
        "identity": spec.identity,
        "query_prefix": spec.query_prefix,
        "doc_prefix": spec.doc_prefix,
        "max_tokens": int(spec.max_tokens),
    }
    return {
        "fields": [
            "model",
            "tag",
            "dims",
            "identity",
            "query_prefix",
            "doc_prefix",
            "max_tokens",
        ],
        "default": {
            "model": DEFAULT_MODEL_ID,
            "tag": model_tag(DEFAULT_MODEL_ID),
            "dims": 384,
            "identity": default_spec.identity,
            "query_prefix": default_spec.query_prefix,
            "doc_prefix": default_spec.doc_prefix,
            "max_tokens": default_spec.max_tokens,
        },
        "configured": current_identity,
        "identity_format": "<tag>:<dims>[:sha1(query_prefix\\0doc_prefix)[:8]]",
        "identity_rule": (
            "identity = tag + ':' + dims; append ':' + sha1(query_prefix + '\\0' + doc_prefix)[:8] "
            "only when query_prefix or doc_prefix is non-empty"
        ),
        "hot_path_rule": (
            "hot_root = <qdrant_path>/<hot_root_name>; hot_root_name = 'mem0' when tag is legacy "
            "minilm384 else 'mem0_' + tag; hot collection = 'mem0'; archive = 'mem0_archive'"
        ),
        "legacy_tag": LEGACY_TAG,
        "naming": {
            "legacy": "<base>",
            "other": "<base>_<tag>",
        },
        "known_models": catalog,
        "catalog": list(catalog),
        "models": list(catalog),
        "max_tokens_fallback": 512,
        "env": "EMBEDDER_MODEL",
        "config_key": "memory.embedder.model",
        "cache_dir_env": "FASTEMBED_CACHE_PATH",
        "cache_dir_config_key": "memory.embedder.cacheDir",
        "cache_dir_default": "<GATEWAY_CACHE>/fastembed",
        "resolution": {
            "priority": ["env", "yaml", "default"],
            "model": config_ref(
                "memory.embedder.model",
                fields=_CONFIG_REF_FIELDS,
            ),
            "cache_dir": config_ref(
                "memory.embedder.cacheDir",
                fields=_CONFIG_REF_FIELDS,
            ),
            "idle_unload_seconds": config_ref(
                "memory.embedder.idleUnloadSeconds",
                fields=_CONFIG_REF_FIELDS,
            ),
            "qdrant_path": config_ref(
                "memory.qdrantPath",
                fields=_CONFIG_REF_FIELDS,
            ),
            "qdrant_url": config_ref(
                "memory.qdrantUrl",
                fields=_CONFIG_REF_FIELDS,
            ),
            "qdrant_api_key": config_ref(
                "memory.qdrantApiKey",
                fields=_CONFIG_REF_FIELDS,
            ),
            "env": {
                "model": "EMBEDDER_MODEL",
                "cache_dir": "FASTEMBED_CACHE_PATH",
                "idle_unload_seconds": "EMBEDDER_IDLE_UNLOAD_SECONDS",
                "qdrant_path": "QDRANT_PATH",
                "qdrant_url": "QDRANT_URL",
                "qdrant_api_key": "QDRANT_API_KEY",
            },
        },
    }


def memory_contract() -> dict[str, Any]:
    from agent_gateway.services.memory import consolidate

    tag = model_tag(DEFAULT_MODEL_ID)
    cold_collection = index_name("knowledge_base", tag)
    hot_root_name = index_name("mem0", tag)
    hot_collection = "mem0"
    archive_collection = f"{hot_collection}{archive.ARCHIVE_COLLECTION_SUFFIX}"
    retrieval_keys = {
        key: entry["default"]
        for key, entry in _CONFIG_KEYS.items()
        if key.startswith("retrieval.")
    }
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "schema_version": 1,
        "memory_schema_version": storage.MEMORY_SCHEMA_VERSION,
        "lifecycle": {
            "statuses": list(DOMAIN_STATUSES["memory_lifecycle"]),
            "status_values": {
                "active": STATUS_ACTIVE,
                "superseded": STATUS_SUPERSEDED,
                "archived": STATUS_ARCHIVED,
                "deleted": STATUS_DELETED,
            },
            "hidden_statuses": list(STATUS_HIDDEN),
            "fields": {
                "status": STATUS_FIELD,
                "superseded_by": SUPERSEDED_BY_FIELD,
                "superseded_at": SUPERSEDED_AT_FIELD,
                "supersedes": SUPERSES_FIELD,
                "revision": REVISION_FIELD,
                "archived_at": ARCHIVED_AT_FIELD,
                "disputed_at": DISPUTED_AT_FIELD,
                "deleted_at": DELETED_AT_FIELD,
                "source_memory_ids": COLD_SOURCE_MEMORY_IDS_FIELD,
                "stale": COLD_STALE_FIELD,
                "visibility": VISIBILITY_FIELD,
                "owner_agent_id": OWNER_AGENT_FIELD,
            },
            "visibility_values": ["all", "agent-specific", "user-only"],
            "processed": {
                "field": PROCESSED_FIELD,
                "bits": {
                    "summarized": 0,
                    "retired": 1,
                },
                "masks": {
                    "summarized": PROCESSED_SUMMARIZED_MASK,
                    "retired": PROCESSED_RETIRED_MASK,
                    "consumed": PROCESSED_CONSUMED_MASK,
                },
                "max_bit": 7,
                "api_endpoint": "/api/memories/processed",
                "api_fields": ["memory_ids", "bit", "value"],
            },
            "consolidate": {
                "summary_level_max": int(consolidate.SUMMARY_LEVEL_MAX),
                "summary_level_max_config": config_ref(
                    "memory.consolidate.summaryLevelMax",
                    fields=_CONFIG_REF_FIELDS,
                ),
                "state_file": storage.CONSOLIDATION_STATE_FILE,
                "jobs": ["daily", "weekly"],
                "run_endpoint": "/api/consolidation/run",
            },
            "rest_api": {
                "recent": {
                    "path": "/api/memories/recent",
                    "pagination_fields": [
                        "limit",
                        "offset",
                        "count",
                        "total",
                        "has_more",
                        "next_offset",
                        "next_cursor",
                        "remaining",
                        "truncated",
                        "truncated_by",
                    ],
                    "pagination_conventions_ref": "pagination",
                },
                "status": {
                    "path": "/api/memories/status",
                    "statuses": list(DOMAIN_STATUSES["memory_lifecycle"]),
                },
                "processed": {
                    "path": "/api/memories/processed",
                    "bits": [0, 1],
                    "max_bit": 7,
                },
                "archive": {
                    "path": "/api/memories/archive",
                    "methods": ["GET", "POST"],
                    "actions": ["run", "rollback"],
                    "get_fields": ["hot_archived", "archive_points"],
                    "post_fields": [
                        "action",
                        "archived_hot",
                        "cold_archived",
                        "cold_decayed",
                        "hot_archived",
                        "archive_points",
                    ],
                    "error_shape": "legacy_error",
                },
                "conventions_ref": "conventions.json",
            },
        },
        "collections": {
            "cold": {
                "root": "QDRANT_PATH",
                "root_default": "<GATEWAY_HOME>/data/qdrant",
                "remote_root": "QDRANT_URL",
                "collection_naming": "index_name('knowledge_base', tag)",
                "remote_collection_naming": (
                    "index_name('knowledge_base', tag) + '_' + namespace"
                ),
                "legacy_name": "knowledge_base",
                "tagged_name": "knowledge_base_<tag>",
                "current_name": cold_collection,
                "embedder": _embedder_section()["configured"],
            },
            "hot": {
                "root": "MEM0_QDRANT_PATH",
                "root_derivation": "<QDRANT_PATH>/<index_name('mem0', tag)>",
                "legacy_root": "<QDRANT_PATH>/mem0",
                "tagged_root": "<QDRANT_PATH>/mem0_<tag>",
                "remote_root": "QDRANT_URL",
                "remote_collection_naming": "index_name('mem0', tag) + '_' + namespace",
                "current_root_name": hot_root_name,
                "collection_name": hot_collection,
                "archive_collection_suffix": archive.ARCHIVE_COLLECTION_SUFFIX,
                "archive_collection_name": f"<hot>{archive.ARCHIVE_COLLECTION_SUFFIX}",
                "current_archive_collection": archive_collection,
            },
            "shared_service": {
                "modes": ["local", "remote"],
                "selection": "memory.qdrantUrl / QDRANT_URL non-empty selects remote mode",
                "enabled_by": {
                    "url": config_ref("memory.qdrantUrl", fields=_CONFIG_REF_FIELDS),
                    "api_key": config_ref(
                        "memory.qdrantApiKey", fields=_CONFIG_REF_FIELDS
                    ),
                },
                "env": {"url": "QDRANT_URL", "api_key": "QDRANT_API_KEY"},
                "client": "QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)",
                "namespace_rule": (
                    "t_<slug(tenant_id)[:24]>_<sha256(tenant_id + NUL + root)[:8]>"
                ),
                "cold_collection_template": (
                    "index_name('knowledge_base', tag) + '_' + namespace"
                ),
                "hot_collection_template": (
                    "index_name('mem0', tag) + '_' + namespace"
                ),
                "archive_collection_template": "<hot>_archive",
                "snapshot_scope": "current tenant cold/hot collections only",
                "rebuild_scope": "current tenant collections only",
            },
            "identities": {
                "legacy_tag": LEGACY_TAG,
                "legacy": _collection_identity(LEGACY_TAG),
                "default": _collection_identity(tag),
            },
            "archive_relocation": {
                "policy": "copy to archive collection -> verify payload -> delete hot point",
                "rollback": "copy archived point back to hot collection -> verify -> delete archive point",
                "batch_size": archive.RELOCATE_BATCH_SIZE,
                "same_qdrant_client": True,
                "archive_days_config": config_ref(
                    "memory.archive.days", fields=_CONFIG_REF_FIELDS
                ),
                "interval_hours_config": config_ref(
                    "memory.archive.intervalHours", fields=_CONFIG_REF_FIELDS
                ),
            },
        },
        "embedder": _embedder_section(),
        "retrieval": {
            "floors": {
                "keys": list(thresholds.FLOOR_KEYS),
                "provisional": dict(thresholds.PROVISIONAL_FLOORS),
                "override_file": storage.RETRIEVAL_THRESHOLDS_FILE,
                "override_structure": "<embedder_tag>: {<floor_key>: number}",
                "floors_path_field": "floors_path",
                "verdict_statuses": list(DOMAIN_STATUSES["retrieval_verdict"]),
                "search_engine_statuses": list(DOMAIN_STATUSES["search_engine"]),
                "config_prefix": "retrieval.",
            },
            "tuning_defaults": dict(tuning._DEFAULTS),
            "config_keys": retrieval_keys,
            "diagnose_endpoint": "/api/retrieval/diagnose",
            "calibrate_endpoint": "/api/retrieval/calibrate",
            "rebuild_endpoint": "/api/retrieval/rebuild",
            "rebuild_status_endpoint": "/api/retrieval/rebuild/status",
        },
        "snapshot": _snapshot_section(),
        "schedules": _schedules_section(),
        "archive_snapshot_relative_dir": storage.MEMORY_SNAPSHOT_DIR,
        "locales_baseline": BASELINE_LANG,
    }
