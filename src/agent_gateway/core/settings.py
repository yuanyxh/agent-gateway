"""Gateway settings shared across transport and domain modules.

Split out of server.py so `server_archive` (and later the memory handlers) can
read the same heat/processed/archive values without importing the entry module.
"""

from __future__ import annotations

import os

from agent_gateway.core.models import configured_model_id, index_name, model_tag
from agent_gateway.core.config import (
    raw,
    ai_api_key,
    note_exclude_dirs,
    note_extensions,
    notes_dir,
    qdrant_path,
    summary_api_url,
    summary_model,
)
from agent_gateway.core.memory_lifecycle import (
    ARCHIVED_AT_FIELD as ARCHIVED_AT_FIELD,
    COLD_SOURCE_MEMORY_IDS_FIELD as COLD_SOURCE_MEMORY_IDS_FIELD,
    COLD_STALE_FIELD as COLD_STALE_FIELD,
    DELETED_AT_FIELD as DELETED_AT_FIELD,
    DISPUTED_AT_FIELD as DISPUTED_AT_FIELD,
    PROCESSED_CONSUMED_MASK as PROCESSED_CONSUMED_MASK,
    PROCESSED_FIELD as PROCESSED_FIELD,
    PROCESSED_RETIRED_MASK as PROCESSED_RETIRED_MASK,
    PROCESSED_SUMMARIZED_MASK as PROCESSED_SUMMARIZED_MASK,
    REVISION_FIELD as REVISION_FIELD,
    STATUS_ACTIVE as STATUS_ACTIVE,
    STATUS_ARCHIVED as STATUS_ARCHIVED,
    STATUS_DELETED as STATUS_DELETED,
    STATUS_FIELD as STATUS_FIELD,
    STATUS_HIDDEN as STATUS_HIDDEN,
    STATUS_SUPERSEDED as STATUS_SUPERSEDED,
    SUPERSEDED_AT_FIELD as SUPERSEDED_AT_FIELD,
    SUPERSEDED_BY_FIELD as SUPERSEDED_BY_FIELD,
    SUPERSES_FIELD as SUPERSES_FIELD,
)

#: Index names carry the model tag so two models never share a collection.
MODEL_TAG = model_tag(configured_model_id())
COLD_COLLECTION = index_name("knowledge_base", MODEL_TAG)

# Paths and note-scan settings shared by server.py (cold client, lock cleanup)
# and server_memory.py (hot-layer config, notes search).
QDRANT_PATH = qdrant_path()
MEM0_QDRANT_PATH = os.path.join(QDRANT_PATH, index_name("mem0", MODEL_TAG))

NOTES_DIR = notes_dir()
EXCLUDE_DIRS = note_exclude_dirs()
NOTE_EXTENSIONS = note_extensions(
    (".md", ".txt", ".py", ".yaml", ".yml", ".json", ".toml")
)

SUMMARY_LLM_MODEL = summary_model()
SUMMARY_LLM_API_URL = summary_api_url()
AI_API_KEY = ai_api_key()


def _raw_cfg_int(path: str, default: int) -> int:
    value = raw(path, default)
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _raw_cfg_float(path: str, default: float) -> float:
    value = raw(path, default)
    if isinstance(value, (int, float, str)):
        try:
            return float(value)
        except ValueError:
            return default
    return default


SUMMARY_LLM_TEMPERATURE = _raw_cfg_float("memory.summary.llmTemperature", 0.1)

HOT_INIT_MAX_RETRIES = _raw_cfg_int("memory.hotInit.maxRetries", 3)
HOT_INIT_RETRY_BASE = _raw_cfg_float("memory.hotInit.retryBase", 0.5)
HOT_INIT_RETRY_MAX = _raw_cfg_float("memory.hotInit.retryMax", 8.0)

# Overridable via SERVER_TIMEOUT (Swift reads it from GeneralConfig.httpTimeout)
DEFAULT_TIMEOUT = float(os.environ.get("SERVER_TIMEOUT", "60.0"))

DEFAULT_HEAT_SCORE = _raw_cfg_float("memory.heat.defaultScore", 1.0)
HEAT_INCREMENT = _raw_cfg_float("memory.heat.increment", 0.1)
HEAT_MAX = _raw_cfg_float("memory.heat.max", 1.0)
HEAT_DECAY_PER_DAY = _raw_cfg_float("memory.heat.decayPerDay", 0.01)

HOT_INIT_RUNTIME_COOLDOWN = _raw_cfg_int("memory.hotInit.runtimeCooldownSeconds", 60)
HOT_INIT_MAX_RUNTIME_FAILURES = _raw_cfg_int("memory.hotInit.maxRuntimeFailures", 5)

PROCESSED_MAX_BIT = 7


def _cfg_int(path: str, default: int) -> int:
    value = raw(path, default)
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _cfg_float(path: str, default: float) -> float:
    value = raw(path, default)
    if isinstance(value, (int, float, str)):
        try:
            return float(value)
        except ValueError:
            return default
    return default


# Write-time dedupe against active hot memories.
DEDUPE_TOP_K = _cfg_int("memory.dedupe.topK", 3)
DEDUPE_EXACT_SIMILARITY = _cfg_float("memory.dedupe.exactSimilarity", 0.97)
DEDUPE_NOTICE_SIMILARITY = _cfg_float("memory.dedupe.noticeSimilarity", 0.90)

# Group key shared by related memories. The inherit threshold sits below dedupe so
# related facts join one group without being merged into a single memory.
EPISODE_FIELD = "episode_id"
EPISODE_INHERIT_SIMILARITY = _cfg_float("memory.episode.inheritSimilarity", 0.65)

# Recall-time expansion: only the top hits seed a group, and expanded rows rank
# behind the row that pulled them in.
EPISODE_EXPAND_TOP_N = _cfg_int("memory.episode.expandTopN", 3)
EPISODE_EXPAND_PER_GROUP = _cfg_int("memory.episode.expandPerGroup", 3)
EPISODE_EXPAND_DECAY = _cfg_float("memory.episode.expandDecay", 0.98)
# Transitive inheritance rolls same-project memories into one giant group; the cap
# opens a fresh group instead of letting a group swallow the whole project.
EPISODE_MAX_GROUP_SIZE = _cfg_int("memory.episode.maxGroupSize", 8)
# Cap the source-memory lookup when a cold summary inherits its group.
EPISODE_COLD_LOOKUP_LIMIT = _cfg_int("memory.episode.coldLookupLimit", 200)
# A summary barely related to any source memory starts its own group.
EPISODE_COLD_MIN_SIMILARITY = _cfg_float("memory.episode.coldMinSimilarity", 0.45)

ERR_MEMORY_IDS_EMPTY = "memory_ids must not be empty"
ERR_VALUE_INVALID = "value must be 0 (reset) or 1 (set)"
ERR_BIT_VALUE_NOT_INT = "bit/value must be integers"
ERR_HOT_LAYER_NOT_READY = "Hot layer not initialized"


def err_bit_out_of_range(bit: int | None = None) -> str:
    """Out-of-range text for bit; the actual value is appended when provided."""
    return f"bit out of range 0-{PROCESSED_MAX_BIT}" + (
        "" if bit is None else f": {bit}"
    )


ARCHIVE_DAYS = _raw_cfg_int("memory.archive.days", 90)
ARCHIVE_INTERVAL_HOURS = _raw_cfg_int("memory.archive.intervalHours", 24)

# Empty string = injected by the host (current system username)
DEFAULT_USER_ID = os.environ.get("GATEWAY_USER_ID") or ""

# Contradiction candidates sit in a similarity band: too close and they are the same
# fact, too far apart and they are unrelated.
CONTRADICTION_SIMILARITY_MIN = _cfg_float("memory.contradiction.similarityMin", 0.4)
CONTRADICTION_SIMILARITY_MAX = _cfg_float("memory.contradiction.similarityMax", 0.75)
CONTRADICTION_TOP_K = _cfg_int("memory.contradiction.topK", 5)
