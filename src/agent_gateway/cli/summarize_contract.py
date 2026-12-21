"""Summarize pipeline contract: entry, artifacts, ledgers, locks and reports."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.config_schema import CONFIG_KEYS as _CONFIG_KEYS

from agent_gateway.core import storage
from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DOMAIN_STATUSES,
    ERROR_NAMESPACES,
    TIMESTAMP_FORMAT,
)
from agent_gateway.services.summarize import constants, storage as sum_storage
from agent_gateway.services.summarize.summary_llm import (
    ERROR_LOG,
    SUMMARY_API_TIMEOUT,
)

__all__ = ["summarize_contract"]

_ERROR_CODE_MAP = {
    "CONFIG": "config",
    "FETCH_MEMORY": "fetch_memory",
    "WRITE": "write",
    "COLD_SYNC": "cold_sync",
    "COLD_SYNC_DEAD_LETTER": "cold_sync_dead_letter",
    "AGGREGATE_JSON": "aggregate_json",
    "PROMPT_JSON_PARSE": "prompt_json_parse",
    "PROMPT_JSON_MISS": "prompt_json_miss",
    "RULES_JSON": "rules_json",
    "RULES_LLM": "rules_llm",
    "REFINE_FALLBACK": "refine_fallback",
    "REFINE_GEN": "refine_gen",
    "REFINE_JUDGE": "refine_judge",
    "REFINE_JUDGE_JSON": "refine_judge_json",
    "REFINE_KEYWORD": "refine_keyword",
    "REFINE_KEYWORD_DEAD_LETTER": "refine_keyword_dead_letter",
    "GIT_ADD": "git_add",
    "GIT_COMMIT": "git_commit",
    "GIT_TIMEOUT": "git_timeout",
    "GIT_ERROR": "git_error",
    "UNKNOWN": "unknown",
}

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
    }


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
                    "uncaught_exception": "nonzero (Python default)",
                },
                "early_return_conditions": [
                    "single-instance lock busy",
                    "AI_API_KEY missing",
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
            },
        },
        "lock_and_idempotency": {
            "single_instance": {
                "file": storage.SUMMARIZE_LOCK_FILE,
                "path": "<GATEWAY_HOME>/summarize.lock",
                "mechanism": "fcntl.flock",
                "mode": "LOCK_EX|LOCK_NB",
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
            "error_log": "<notes_dir>/流水线错误日志.jsonl",
            "error_log_ref": str(ERROR_LOG.name),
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
                    "limit": constants.SUMMARY_MEMORY_LIMIT,
                    "lookback_days": constants.SUMMARY_MEMORY_DAYS,
                },
                "response_pagination": ["truncated", "remaining", "next_cursor"],
            },
            "aggregate": {
                "max_rounds": constants.AGGREGATE_MAX_ROUNDS,
                "batch_threshold": constants.AGGREGATE_BATCH_THRESHOLD,
                "batch_size": constants.AGGREGATE_BATCH_SIZE,
                "temperature": constants.AGGREGATE_LLM_TEMPERATURE,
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
                    "AI_API_KEY not set",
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
                "timeout_seconds": constants.SUMMARY_GIT_TIMEOUT,
                "stages": ["rules", "after write"],
                "error_codes": ["git_add", "git_commit", "git_timeout", "git_error"],
            },
        },
        "config": {
            "prefix": "summary.",
            "keys": {path: _config_ref(path) for path in config_paths},
            "http_timeout_seconds": SUMMARY_API_TIMEOUT,
            "llm_fields": {
                "temperature": constants.AGGREGATE_LLM_TEMPERATURE,
                "keyword_max_tokens": constants.SUMMARY_KEYWORD_MAX_TOKENS,
                "judge_max_tokens": constants.SUMMARY_JUDGE_MAX_TOKENS,
                "gen_max_tokens": constants.SUMMARY_GEN_MAX_TOKENS,
                "search_limit": constants.SUMMARY_SEARCH_LIMIT,
                "keyword_count": constants.SUMMARY_KEYWORD_COUNT,
                "merge_lookback_chars": constants.SUMMARY_MERGE_LOOKBACK_CHARS,
                "facts_max_chars": constants.SUMMARY_FACTS_MAX_CHARS,
                "rule_summary_max_chars": constants.SUMMARY_RULE_SUMMARY_MAX_CHARS,
                "dup_sim_threshold": constants.SUMMARY_DUP_SIM_THRESHOLD,
                "topic_jaccard": constants.SUMMARY_TOPIC_JACCARD,
                "fragment_line_min": constants.SUMMARY_FRAGMENT_LINE_MIN,
            },
        },
        "conventions": {
            "file": "conventions.json",
            "time_format": TIMESTAMP_FORMAT,
            "error_namespace": "summarize",
            "error_codes": summarize_errors,
        },
    }
