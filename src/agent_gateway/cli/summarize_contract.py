"""Summarize pipeline contract: entry, artifacts, ledgers, locks and reports."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.config_schema import CONFIG_KEYS as _CONFIG_KEYS
from agent_gateway.core.config_schema import config_ref

from agent_gateway.core import storage
from agent_gateway.core.observability import SUMMARIZE_ERROR_CODES
from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DOMAIN_STATUSES,
    ERROR_NAMESPACES,
    TIMESTAMP_FORMAT,
)
from agent_gateway.services.summarize import constants, storage as sum_storage
from agent_gateway.services.summarize.summary_llm import SUMMARY_API_TIMEOUT
from agent_gateway.services.summarize import summary_llm as sum_llm

__all__ = ["summarize_contract"]

_ERROR_CODE_MAP = {code: code.lower() for code in SUMMARIZE_ERROR_CODES}

REFINE_STATS_FIELDS = [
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
    "hit_files",
    "groups_total",
    "skipped_groups",
    "completed",
    "failed_groups",
    "retryable_groups",
]


def summarize_contract() -> dict[str, Any]:
    config_paths = [key for key in _CONFIG_KEYS if key.startswith("summary.")]
    summarize_errors = sorted(ERROR_NAMESPACES["summarize"])
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "entry": {
            "name": "summarize",
            "module": "agent_gateway.services.summarize.summarize",
            "bootstrap": (
                'python -c "import sys; from agent_gateway.services.summarize.summarize '
                'import main; sys.exit(main())"'
            ),
            "main_signature": "main() -> None",
            "cli": {
                "args": [],
                "command": 'python -c "from agent_gateway.services.summarize.summarize import main; main()"',
                "exit_codes": {
                    "ok": 0,
                    "early_return": 0,
                    "tenant_invalid": 2,
                    "uncaught_exception": "nonzero (Python default)",
                },
                "early_return_conditions": [
                    "single-instance lock busy",
                    "LLM model not configured (ai.model)",
                    "throttle window active",
                    "fetch_memories failed",
                    "no new memories in lookback window",
                    "no processable memories after filters",
                    "aggregation failed or empty groups",
                    "all article groups failed or too short",
                ],
            },
            "runtime_env": {
                "memory_server_url": "MEMORY_SERVER_URL",
                "gateway_home": "GATEWAY_HOME",
                "gateway_cache": "GATEWAY_CACHE",
                "tenant_id": "GATEWAY_TENANT_ID",
                "tenant_root": "GATEWAY_TENANT_ROOT",
                "user_id": "GATEWAY_USER_ID",
            },
        },
        "lock_and_idempotency": {
            "single_instance": {
                "file": storage.SUMMARIZE_LOCK_FILE,
                "path": "<GATEWAY_HOME>/summarize.lock",
                "mechanism": "advisory_file_lock",
                "mode": "exclusive|non_blocking",
                "busy_behavior": "returns early with skip message",
            },
            "throttle": {
                "file": storage.SUMMARIZE_LAST_RUN_FILE,
                "path": "<GATEWAY_HOME>/summarize_last_run",
                "format": "unix epoch seconds string",
                "min_interval_seconds": constants.MIN_RUN_INTERVAL,
                "write_when": "only after full successful article write and git commit",
                "busy_behavior": "returns early without writing",
            },
            "processed_bit": {
                "field": "processed",
                "bit": 0,
                "mask": 1,
                "endpoint": "/api/memories/processed",
                "condition": "all groups have explicit outcome, no cold-sync pending blocks",
            },
            "cold_sync_dedupe": {
                "file": storage.COLD_SYNC_DB_FILE,
                "table": "synced",
                "fields": ["hash", "at"],
                "hash": "sha256(source_file|content)",
            },
        },
        "paths": {
            "notes_dir": {
                "config_key": "notes.dir",
                "env": "NOTES_DIR",
                "default": "<GATEWAY_HOME>/notes",
            },
            "extracts_dir": "<notes_dir>/Extracts",
            "error_log": "<notes_dir>/pipeline_error_log.jsonl",
            "error_log_ref": str(sum_llm.error_log_path().name),
            "cold_sync_db": storage.COLD_SYNC_DB_FILE,
            "last_run": storage.SUMMARIZE_LAST_RUN_FILE,
            "lock": storage.SUMMARIZE_LOCK_FILE,
            "data_files_contract": "data.json",
        },
        "pipeline": {
            "steps": [
                "acquire_single_instance",
                "config_guard",
                "throttle_guard",
                "retry_pending_cold_syncs",
                "warn_dead_letters",
                "fetch_memories",
                "filter_processed_tags_quality",
                "scan_notes_structure",
                "aggregate_memories",
                "refine_groups",
                "write_articles",
                "mark_processed",
                "phase3_rule_extraction",
                "git_commit",
                "mark_run_success",
                "print_report",
            ],
            "fetch": {
                "endpoint": "/api/memories/recent",
                "query_defaults": {
                    "limit": constants.summary_memory_limit(),
                    "lookback_days": constants.summary_memory_days(),
                },
                "response_pagination": ["truncated", "remaining", "next_cursor"],
            },
            "aggregate": {
                "max_rounds": constants.aggregate_max_rounds(),
                "batch_threshold": constants.aggregate_batch_threshold(),
                "batch_size": constants.aggregate_batch_size(),
                "temperature": constants.aggregate_llm_temperature(),
                "group_fields": ["topic", "tags", "facts", "retain"],
            },
            "refine": {
                "stats_fields": list(REFINE_STATS_FIELDS),
                "terminal_skip_keys": [
                    "dup_skip",
                    "too_short",
                    "too_low_quality",
                    "kw_empty",
                    "kw_dead_letter",
                ],
                "status_values": list(DOMAIN_STATUSES["summarize_refine_status"]),
                "hit_files_serialized": "sorted array",
            },
            "article_write": {
                "root": "<notes_dir>/Extracts",
                "file_naming": "<slug>.md",
                "action": "new|append",
                "result_fields": ["written", "cold_synced"],
            },
        },
        "ledgers": {
            "cold_sync": {
                "file": storage.COLD_SYNC_DB_FILE,
                "tables": {
                    "synced": {"primary": "hash", "columns": ["hash", "at"]},
                    "cold_sync_pending": {
                        "primary": "hash",
                        "columns": ["hash", "payload", "attempts", "updated_at"],
                        "payload_fields": [
                            "content",
                            "source_file",
                            "category",
                            "tags",
                            "confidence",
                            "source_memory_ids",
                        ],
                    },
                    "cold_sync_dead_letter": {
                        "primary": "hash",
                        "columns": ["hash", "payload", "attempts", "dead_at"],
                    },
                },
                "max_attempts": sum_storage.MAX_COLD_SYNC_ATTEMPTS,
                "retry_result_fields": [
                    "pending",
                    "retried",
                    "succeeded",
                    "failed",
                    "dead_lettered",
                    "remaining",
                ],
                "dead_letter_fields": [
                    "hash",
                    "payload",
                    "attempts",
                    "dead_at",
                    "attempts",
                ],
                "target_endpoint": "/api/memory/add_knowledge",
            },
            "keyword_failure": {
                "file": storage.COLD_SYNC_DB_FILE,
                "tables": {
                    "kw_fail_ledger": {
                        "primary": "topic",
                        "columns": ["topic", "attempts", "updated_at"],
                    },
                    "kw_fail_dead_letter": {
                        "primary": "topic",
                        "columns": ["topic", "attempts", "dead_at"],
                    },
                },
                "max_attempts": sum_storage.MAX_KW_FAIL_ATTEMPTS,
                "dead_letter_fields": ["topic", "attempts", "dead_at"],
            },
            "dead_letter_counts": {
                "fields": ["cold_sync", "kw_fail"],
                "warn_log_fields": ["context", "cold_sync", "kw_fail"],
            },
        },
        "outputs": {
            "stdout": {
                "refine_stats_prefix": "REFINE_STATS=",
                "refine_stats_format": "json",
                "status_messages": [
                    "A summarize instance is already running, skipping this run",
                    "LLM model not configured (ai.model)",
                    "No new memories in the lookback window, skipping summary",
                    "No processable new memories (all processed or failing quality), skipping summary",
                    "Memory aggregation failed, skipping this summary",
                    "All article generation failed or content was too short, skipping summary",
                ],
                "report": "localized terminal report lines",
            },
            "error_log": {
                "file": "<notes_dir>/流水线错误日志.jsonl",
                "format": "jsonl",
                "encoding": "utf-8",
                "fields": ["code", "message", "timestamp"],
                "timestamp": {
                    "format": TIMESTAMP_FORMAT,
                    "timezone": "UTC",
                    "conventions_ref": "conventions.json time",
                },
                "legacy_codes": sorted(_ERROR_CODE_MAP),
                "conventions_namespace": "summarize",
                "conventions_error_codes": summarize_errors,
                "code_map": dict(_ERROR_CODE_MAP),
            },
            "git": {
                "timeout_seconds": constants.summary_git_timeout(),
                "stages": ["rules", "after write"],
                "error_codes": ["git_add", "git_commit", "git_timeout", "git_error"],
            },
        },
        "config": {
            "prefix": "summary.",
            "keys": {
                path: config_ref(
                    path,
                    fields=("path", "type", "default", "owner", "env"),
                )
                for path in config_paths
            },
            "http_timeout_seconds": SUMMARY_API_TIMEOUT,
            "llm_fields": {
                "temperature": constants.aggregate_llm_temperature(),
                "keyword_max_tokens": constants.summary_keyword_max_tokens(),
                "judge_max_tokens": constants.summary_judge_max_tokens(),
                "gen_max_tokens": constants.summary_gen_max_tokens(),
                "search_limit": constants.summary_search_limit(),
                "keyword_count": constants.summary_keyword_count(),
                "merge_lookback_chars": constants.summary_merge_lookback_chars(),
                "facts_max_chars": constants.summary_facts_max_chars(),
                "rule_summary_max_chars": constants.summary_rule_summary_max_chars(),
                "dup_sim_threshold": constants.summary_dup_sim_threshold(),
                "topic_jaccard": constants.summary_topic_jaccard(),
                "fragment_line_min": constants.summary_fragment_line_min(),
            },
        },
        "conventions": {
            "file": "conventions.json",
            "time_format": TIMESTAMP_FORMAT,
            "error_namespace": "summarize",
            "error_codes": summarize_errors,
        },
    }
