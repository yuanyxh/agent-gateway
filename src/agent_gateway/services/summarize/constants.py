"""Constants and thresholds for the summarize pipeline."""

import os
import re
from pathlib import Path

from agent_gateway.core import config, storage
from agent_gateway.core.config import (
    data_dir,
    notes_dir,
    note_exclude_dirs,
    note_extensions,
)
from agent_gateway.core.l10n import all_templates
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.services.summarize.summary_llm import (
    SUMMARY_LLM_TIMEOUT,
)

logger = _log_setup("summarize")


def _cfg_int(path: str, default: int) -> int:
    raw = config.raw(path, default)
    if not isinstance(raw, (int, float, str)):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _cfg_float(path: str, default: float) -> float:
    raw = config.raw(path, default)
    if not isinstance(raw, (int, float, str)):
        return default
    try:
        return float(raw)
    except ValueError:
        return default


NOTES_DIR = Path(notes_dir())

# Empty string = injected by the Swift layer via an environment variable; when not injected, related features are disabled
MEMORY_SERVER_URL = os.environ.get("MEMORY_SERVER_URL", "")

#: Directories skipped when reading the notes tree. Empty = skip nothing; the
#: list is fully user-configured (`mcp.noteExcludeDirs`). Put "Extracts" there
#: if summaries must not rescan their own output.
SUMMARY_EXCLUDE_DIRS = note_exclude_dirs()

#: Extensions listed in the notes-tree prompt. Empty config = markdown only.
SUMMARY_NOTE_EXTENSIONS = note_extensions((".md",))

SUMMARY_MEMORY_DAYS = _cfg_int("summary.memoryDays", 3)

SUMMARY_MEMORY_LIMIT = _cfg_int("summary.memoryLimit", 200)

EXTRACTS_DIR = NOTES_DIR / "Extracts"

SUMMARY_MIN_CONTENT_LEN = _cfg_int("summary.minContentLen", 150)

SUMMARY_GIT_TIMEOUT = _cfg_int("summary.gitTimeout", 30)

AGGREGATE_BATCH_THRESHOLD = _cfg_int("summary.aggregateBatchThreshold", 60)

AGGREGATE_BATCH_SIZE = _cfg_int("summary.aggregateBatchSize", 60)

AGGREGATE_LLM_TEMPERATURE = _cfg_float("summary.aggregateLlmTemperature", 0.2)

#: LLM timeout for batch aggregation. Same source (config `ai.llmTimeout`) -- the
#: aggregate output is longer (max_tokens relaxed to 16384), but it hits the same
#: upstream timeout, so it shares the value with single summary instead of each
#: writing its own.
AGGREGATE_LLM_TIMEOUT = SUMMARY_LLM_TIMEOUT

AGGREGATE_MAX_ROUNDS = _cfg_int("summary.aggregateMaxRounds", 3)

SUMMARY_KEYWORD_MAX_TOKENS = _cfg_int("summary.keywordMaxTokens", 8192)

SUMMARY_JUDGE_MAX_TOKENS = _cfg_int("summary.judgeMaxTokens", 8192)

SUMMARY_GEN_MAX_TOKENS = _cfg_int("summary.genMaxTokens", 16384)

SUMMARY_SEARCH_LIMIT = _cfg_int("summary.searchLimit", 5)

SEARCH_MIN_TOKEN_LEN = _cfg_int("summary.searchMinTokenLen", 2)

SUMMARY_KEYWORD_COUNT = _cfg_int("summary.keywordCount", 8)

SUMMARY_MERGE_LOOKBACK_CHARS = _cfg_int("summary.mergeLookbackChars", 8000)

SUMMARY_FACTS_MAX_CHARS = _cfg_int("summary.factsMaxChars", 20000)

SUMMARY_RULE_SUMMARY_MAX_CHARS = _cfg_int("summary.ruleSummaryMaxChars", 2000)

SUMMARY_DUP_SIM_THRESHOLD = _cfg_float("summary.dupSimThreshold", 0.7)

SUMMARY_TOPIC_JACCARD = _cfg_float("summary.topicJaccard", 0.05)

SUMMARY_FRAGMENT_LINE_MIN = _cfg_int("summary.fragmentLineMin", 10)


def _marker_set(key: str) -> tuple[str, ...]:
    """Union of a newline-separated marker list across languages.

    Detection must work for content generated under either language (and for memories
    written before the language changed), so every language's markers are accepted.
    """
    markers: list[str] = []
    for template in all_templates(key).values():
        markers.extend(line.strip() for line in template.splitlines() if line.strip())
    return tuple(dict.fromkeys(markers))


SUMMARY_PLACEHOLDER_PATTERNS = _marker_set("mcp.summary.placeholder_markers")

MEMORY_QUALITY_MIN_LEN = _cfg_int("summary.memoryQuality.minLen", 15)

MEMORY_QUALITY_RESIDUAL_MIN = _cfg_int("summary.memoryQuality.residualMin", 12)

MEMORY_QUALITY_HALF_MAX = _cfg_int("summary.memoryQuality.halfMax", 60)

MEMORY_QUALITY_CN_SHORT_MAX = _cfg_int("summary.memoryQuality.cnShortMax", 50)

MEMORY_QUALITY_REVIEW_VOTES = _cfg_int("summary.memoryQuality.reviewVotes", 3)

MEMORY_QUALITY_LLM_THREADS = _cfg_int("summary.memoryQuality.llmThreads", 4)

QUALITY_TRUNC_PLACEHOLDERS = _marker_set("mcp.summary.truncation_markers")

QUALITY_NONTRUNC_PLACEHOLDERS = _marker_set("mcp.summary.placeholder_markers")

QUALITY_PLACEHOLDER_SUBS = _marker_set("mcp.summary.placeholder_subterms")

_QUALITY_EMPTY_TITLE = re.compile(r"^[-*#]?\s*(?:\*\*)?[^：:]{2,40}(?:\*\*)?：\s*$")

_QUALITY_HALF_TRUNC = re.compile(r"(?:\.{3,}$|…$|：$|->\s*$)")

_QUALITY_QUOTE_PAIRS = [("“", "”"), ("「", "」"), ("『", "』"), ("'", "'"), ('"', '"')]


GATEWAY_HOME_DIR = Path(data_dir())

LOCK_FILE = GATEWAY_HOME_DIR / storage.SUMMARIZE_LOCK_FILE

LAST_RUN_FILE = GATEWAY_HOME_DIR / storage.SUMMARIZE_LAST_RUN_FILE

MIN_RUN_INTERVAL = 6 * 3600

COLD_SYNC_DB = GATEWAY_HOME_DIR / storage.COLD_SYNC_DB_FILE
