"""Content quality scoring contract: enumerations, request/response and logs."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.config_schema import CONFIG_KEYS as _CONFIG_KEYS

from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DOMAIN_STATUSES,
    ERROR_NAMESPACES,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
)
from agent_gateway.services.quality import config as quality_config
from agent_gateway.services.quality import engines, types

__all__ = ["quality_contract"]

_RESULT_FIELDS = {
    "id": "string",
    "ok": "boolean",
    "score": "number|null",
    "dimensions": "array<{name,score,weight}>",
    "reasons": "array<string>",
    "deduction": "string",
    "signals": "array<string>",
    "category": "string",
    "kind": "string",
    "form": "string",
    "gates": "object<gate,bool>",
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


def _config_ref(path: str) -> dict[str, Any]:
    from agent_gateway.core.config_schema import CONFIG_KEYS

    entry = CONFIG_KEYS.get(path)
    if entry is None:
        return {"path": path}
    return {
        "path": path,
        "type": entry["type"],
        "default": entry["default"],
        "owner": entry["owner"],
        "env": entry["env"],
        "env_serialization": entry["env_serialization"],
    }


def quality_contract() -> dict[str, Any]:
    quality_errors = sorted(ERROR_NAMESPACES["quality"])
    config_paths = [key for key in _CONFIG_KEYS if key.startswith("quality.")]
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "error_codes": quality_errors,
        "error_namespace": "quality",
        "filter_types": [],
        "filter_types_info": {
            "values": [],
            "source": "request-provided filter_types; no built-in labels",
            "accepted": "any non-empty string list (request-defined)",
            "normalization": "collapse whitespace, deduplicate preserving order",
            "default": [],
            "response_fields": ["type_checks", "type_hits"],
        },
        "categories": {
            "contents": list(types.CONTENT_CATEGORIES),
            "forms": list(engines.CONTENT_FORMS),
            "kinds": ["article", "digest"],
            "gates": list(engines.GATE_NAMES),
            "filter_types": [],
        },
        "engines": {
            "registered": sorted(engines.ENGINE_REGISTRY),
            "default_pipeline": list(quality_config.DEFAULT_PIPELINE),
            "rules_short_circuit_signals": [
                "too_short",
                "reference_like",
                "little_prose",
            ],
            "rules_signals": [
                "too_short",
                "link_heavy",
                "low_line_variety",
                "reference_like",
                "little_prose",
            ],
            "llm_response_required_keys": [
                "kind",
                "category",
                "form",
                "gates",
                "evidence",
                "type_checks",
                "type_hits",
                "dimensions",
                "reasons",
                "deduction",
            ],
            "score_caps": {
                "non_article_cap": _config_ref("quality.rules.nonArticleCap")[
                    "default"
                ],
                "gate_deficient_cap": _config_ref("quality.rules.gateDeficientCap")[
                    "default"
                ],
                "non_article_below_3_gates_signal": "gate_incomplete",
            },
        },
        "request": {
            "score": {
                "endpoint": "/api/quality/score",
                "method": "POST",
                "body": {
                    "text": {"type": "string", "required": True},
                    "title": {"type": "string", "default": ""},
                    "source": {"type": "string", "default": ""},
                    "profile": {"type": "string", "default": "default"},
                    "reason_language": {"type": "string", "default": ""},
                    "max_chars": {
                        "type": "integer",
                        "min": quality_config.MIN_CHARS_FLOOR,
                        "max": quality_config.MAX_CHARS_CAP,
                    },
                    "timeout": {"type": "number"},
                    "filter_types": {"type": "array<string>"},
                },
            },
            "score_batch": {
                "endpoint": "/api/quality/score_batch",
                "method": "POST",
                "body": {
                    "items": {"type": "array<object>", "required": True},
                    "profile": {"type": "string", "default": "default"},
                    "reason_language": {"type": "string", "default": ""},
                    "max_chars": {"type": "integer"},
                    "timeout": {
                        "type": "number",
                        "min": quality_config.MIN_BATCH_TIMEOUT,
                        "max": quality_config.MAX_BATCH_TIMEOUT,
                    },
                    "concurrency": {
                        "type": "integer",
                        "min": 1,
                        "max": quality_config.MAX_CONCURRENCY,
                    },
                    "filter_types": {"type": "array<string>"},
                },
                "limits": {
                    "max_items": quality_config.MAX_BATCH_ITEMS,
                    "max_total_chars": quality_config.MAX_TOTAL_CHARS,
                    "default_timeout": quality_config.DEFAULT_BATCH_TIMEOUT,
                },
            },
            "stats": {
                "endpoint": "/api/quality/stats",
                "method": "GET",
                "query": {
                    "days": {"type": "integer", "default": 7, "min": 1, "max": 90}
                },
            },
        },
        "response": {
            "score": {
                "format": "json",
                "envelope": "legacy_quality_result",
                "header": TRACE_ID_HEADER,
                "fields": dict(_RESULT_FIELDS),
            },
            "score_batch": {
                "format": "json",
                "header": TRACE_ID_HEADER,
                "fields": {
                    "ok": "boolean",
                    "trace_id": "string",
                    "results": "array<quality_result>",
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
            },
            "stats": {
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
                        "score_buckets": ["0-19", "20-39", "40-59", "60-79", "80-100"],
                        "latency_ms": "object",
                        "error_codes": "object",
                        "by_profile": "object",
                        "dimensions": "object",
                    },
                },
            },
        },
        "error_shapes": {
            "score": {
                "shape": "quality_result with ok=false and error_code",
                "fields": ["id", "ok", "error_code", "degraded", "trace_id"],
            },
            "score_batch": {
                "shape": {
                    "ok": False,
                    "trace_id": "string",
                    "results": [],
                    "stats": "object",
                    "error_code": "string",
                }
            },
            "conventions_ref": "conventions.json",
        },
        "config": {
            "prefix": "quality.",
            "keys": {path: _config_ref(path) for path in config_paths},
            "defaults": {
                "profile": quality_config.DEFAULT_PROFILE_NAME,
                "max_chars": quality_config.DEFAULT_MAX_CHARS,
                "dimensions": [
                    {
                        "name": spec.name,
                        "weight": spec.weight,
                        "description": spec.description,
                    }
                    for spec in quality_config.DEFAULT_DIMENSIONS
                ],
            },
            "db_path": {
                "config_key": "quality.dbPath",
                "default": "<GATEWAY_CACHE>/quality.sqlite",
                "env": "QUALITY_DB_PATH",
            },
        },
        "logs": {
            "status_values": list(DOMAIN_STATUSES["quality_log"]),
            "events": {
                "quality_score": {
                    "fields": [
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
                    ]
                },
                "quality_batch": {
                    "fields": [
                        "msg",
                        "trace_id",
                        "profile",
                        "caller",
                        "total",
                        "ok",
                        "failed",
                        "elapsed_ms",
                    ]
                },
            },
            "trace": {
                "header": TRACE_ID_HEADER,
                "pattern": TRACE_ID_PATTERN,
            },
        },
        "health": {
            "path": "/health",
            "quality_fields": [
                "enabled",
                "profiles",
                "llm_configured",
                "cache_enabled",
                "store_ok",
                "store_error",
                "circuit_open",
            ],
            "conventions_ref": "health",
        },
    }
