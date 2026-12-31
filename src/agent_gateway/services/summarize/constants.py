"""Runtime configuration accessors and pure constants for summarize."""

import os
import re
from pathlib import Path
from typing import Any

from agent_gateway.core import storage
from agent_gateway.core.config import (
    cfg_float,
    cfg_int,
    data_dir,
    llm_timeout,
    note_exclude_dirs,
    note_extensions,
    notes_dir,
)
from agent_gateway.core.l10n import all_templates
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.services.storage.wiki_tools import wiki_dir

logger = _log_setup("summarize")


def notes_dir_path(context: Any = None) -> Path:
    return Path(notes_dir(context))


def extracts_dir(context: Any = None) -> Path:
    return wiki_dir(context)


def gateway_home_dir() -> Path:
    return Path(data_dir())


def lock_file() -> Path:
    return gateway_home_dir() / storage.SUMMARIZE_LOCK_FILE


def last_run_file() -> Path:
    return gateway_home_dir() / storage.SUMMARIZE_LAST_RUN_FILE


def cold_sync_db() -> Path:
    return gateway_home_dir() / storage.COLD_SYNC_DB_FILE


def memory_server_url() -> str:
    return os.environ.get("MEMORY_SERVER_URL", "")


def summary_exclude_dirs() -> set[str]:
    return note_exclude_dirs()


def summary_note_extensions() -> tuple[str, ...]:
    return note_extensions((".md",))


def summary_memory_days() -> int:
    return cfg_int("summary.memoryDays", 3)


def summary_memory_limit() -> int:
    return cfg_int("summary.memoryLimit", 200)


def summary_min_content_len() -> int:
    return cfg_int("summary.minContentLen", 150)


def summary_git_timeout() -> int:
    return cfg_int("summary.gitTimeout", 30)


def aggregate_batch_threshold() -> int:
    return cfg_int("summary.aggregateBatchThreshold", 60)


def aggregate_batch_size() -> int:
    return cfg_int("summary.aggregateBatchSize", 60)


def aggregate_llm_temperature() -> float:
    return cfg_float("summary.aggregateLlmTemperature", 0.2)


def aggregate_llm_timeout() -> float:
    return llm_timeout()


def aggregate_max_rounds() -> int:
    return cfg_int("summary.aggregateMaxRounds", 3)


def summary_keyword_max_tokens() -> int:
    return cfg_int("summary.keywordMaxTokens", 8192)


def summary_judge_max_tokens() -> int:
    return cfg_int("summary.judgeMaxTokens", 8192)


def summary_gen_max_tokens() -> int:
    return cfg_int("summary.genMaxTokens", 16384)


def summary_search_limit() -> int:
    return cfg_int("summary.searchLimit", 5)


def search_min_token_len() -> int:
    return cfg_int("summary.searchMinTokenLen", 2)


def summary_keyword_count() -> int:
    return cfg_int("summary.keywordCount", 8)


def summary_merge_lookback_chars() -> int:
    return cfg_int("summary.mergeLookbackChars", 8000)


def summary_facts_max_chars() -> int:
    return cfg_int("summary.factsMaxChars", 20000)


def summary_rule_summary_max_chars() -> int:
    return cfg_int("summary.ruleSummaryMaxChars", 2000)


def summary_dup_sim_threshold() -> float:
    return cfg_float("summary.dupSimThreshold", 0.7)


def summary_topic_jaccard() -> float:
    return cfg_float("summary.topicJaccard", 0.05)


def summary_fragment_line_min() -> int:
    return cfg_int("summary.fragmentLineMin", 10)


def summary_llm_timeout() -> float:
    return llm_timeout()


def _marker_set(key: str) -> tuple[str, ...]:
    markers: list[str] = []
    for template in all_templates(key).values():
        markers.extend(line.strip() for line in template.splitlines() if line.strip())
    return tuple(dict.fromkeys(markers))


SUMMARY_PLACEHOLDER_PATTERNS = _marker_set("mcp.summary.placeholder_markers")


def memory_quality_min_len() -> int:
    return cfg_int("summary.memoryQuality.minLen", 15)


def memory_quality_residual_min() -> int:
    return cfg_int("summary.memoryQuality.residualMin", 12)


def memory_quality_half_max() -> int:
    return cfg_int("summary.memoryQuality.halfMax", 60)


def memory_quality_cn_short_max() -> int:
    return cfg_int("summary.memoryQuality.cnShortMax", 50)


def memory_quality_review_votes() -> int:
    return cfg_int("summary.memoryQuality.reviewVotes", 3)


def memory_quality_llm_threads() -> int:
    return cfg_int("summary.memoryQuality.llmThreads", 4)


QUALITY_TRUNC_PLACEHOLDERS = _marker_set("mcp.summary.truncation_markers")

QUALITY_NONTRUNC_PLACEHOLDERS = _marker_set("mcp.summary.placeholder_markers")

QUALITY_PLACEHOLDER_SUBS = _marker_set("mcp.summary.placeholder_subterms")

_QUALITY_EMPTY_TITLE = re.compile(r"^[-*#]?\s*(?:\*\*)?[^：:]{2,40}(?:\*\*)?：\s*$")

_QUALITY_HALF_TRUNC = re.compile(r"(?:\.{3,}$|…$|：$|->\s*$)")

_QUALITY_QUOTE_PAIRS = [("“", "”"), ("「", "」"), ("『", "』"), ("'", "'"), ('"', '"')]

MIN_RUN_INTERVAL = 6 * 3600
