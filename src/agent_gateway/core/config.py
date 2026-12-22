"""Shared config reading layer.

The duplicated env reads and defaults of the three monoliths
(server.py / summarize.py / token_proxy.py) are consolidated here,
eliminating "the same variable read in 2-3 files, defaults hardcoded
and scattered" duplication.

Usage (flat same-directory import, reusing the log_utils pattern):
    from agent_gateway.core.config import ai_api_key, summary_model, summary_api_url, notes_dir, data_dir

Notes:
- This module is a pure function layer depending only on the os standard
  library; importing it has no side effects -- server.py's module-level
  side-effect ordering (setting POSTHOG_DISABLED/MEM0_TELEMETRY before
  importing mem0) is unaffected.
- All returns are expanded strings (defaults run through expanduser); the
  caller decides whether to wrap them in Path (e.g. summarize.py wraps with
  Path(...)).
- Config-surface env keys resolve with env -> YAML -> default priority here;
  API keys (AI_API_KEY) and runtime host/port envs remain direct reads.
- SUMMARY_MODEL / SUMMARY_API_URL defaults differ per script: server/summarize
  use the real defaults, token_proxy uses an empty string as a
  "unconfigured = disable LLM calls" guard (see token_proxy _ask_model), so the
  accessors accept a default argument and behave exactly as before the split.
"""

from __future__ import annotations

import json
import math
import os
from typing import overload

from agent_gateway.core import config_loader, paths
from agent_gateway.core.types import JsonValue

# Empty string = injected by the Swift layer via env var; when not injected, the related feature is disabled
_DEFAULT_SUMMARY_MODEL = ""
_DEFAULT_SUMMARY_API_URL = ""
_DEFAULT_NOTES_DIR = ""
_DEFAULT_DATA_DIR = ""

#: env name -> (config.yaml dotted path, serialization); fallback when env is empty.
_YAML_FALLBACKS: dict[str, tuple[str, str]] = {
    "AI_API_KEY": ("llm.apiKey", "text"),
    "AI_LLM_TIMEOUT": ("llm.timeout", "text"),
    "GATEWAY_LANG": ("language", "text"),
    "SUMMARY_MODEL": ("llm.model", "text"),
    "SUMMARY_API_URL": ("llm.baseURL", "text"),
    "NOTES_DIR": ("notes.dir", "text"),
    "SUMMARY_EXCLUDE_TAGS": ("notes.excludeTags", "csv"),
    "GATEWAY_LOG_MAX_SIZE": ("logging.maxSize", "text"),
    "GATEWAY_LOG_BACKUP_COUNT": ("logging.backupCount", "text"),
    "NOTE_EXCLUDE_DIRS": ("notes.excludeDirs", "json"),
    "NOTE_EXTENSIONS": ("notes.extensions", "json"),
    "MEMORY_PROJECTS": ("memory.projects", "json"),
    "READ_UNSUPPORTED_HOSTS": ("read.unsupportedHosts", "json"),
    "MEMORY_PROTECT_IMPORTANCE": ("memory.protectImportance", "text"),
    "MEMORY_MAX_CONTENT_CHARS": ("memory.maxContentChars", "text"),
    "MEMORY_MAX_SUMMARIES": ("memory.maxSummaries", "text"),
    "MEMORY_MAX_SUMMARIES_PER_EPISODE": ("memory.maxSummariesPerEpisode", "text"),
    "MEMORY_NEURON_ENABLED": ("memory.neuron.enabled", "text"),
    "MEMORY_NEURON_BUILD": ("memory.neuron.build", "text"),
    "MEMORY_NEURON_MAINTENANCE": ("memory.neuron.maintenance", "text"),
    "MEMORY_NEURON_MAX_DEPTH": ("memory.neuron.maxDepth", "text"),
    "MEMORY_NEURON_BEAM": ("memory.neuron.beam", "text"),
    "MEMORY_NEURON_ACTIVATION_FLOOR": ("memory.neuron.activationFloor", "text"),
    "MEMORY_NEURON_ARCHIVE_DAYS": ("memory.neuron.archiveDays", "text"),
    "MEMORY_NEURON_TRASH_DAYS": ("memory.neuron.trashDays", "text"),
    "MEMORY_NEURON_LLM_PAIRS": ("memory.neuron.llmPairs", "text"),
    "MEMORY_NEURON_ORPHAN_SWEEP": ("memory.neuron.orphanSweep", "text"),
    "MEMORY_NEURON_ORPHAN_LLM_PAIRS": ("memory.neuron.orphanLlmPairs", "text"),
    "MEMORY_NEURON_REVIEW_CONCURRENCY": (
        "memory.neuron.reviewConcurrency",
        "text",
    ),
    "MEMORY_BRAIN_PAIR_MODE": ("memory.brain.pairMode", "text"),
    "MEMORY_BRAIN_SPARSE_FLOOR": ("memory.brain.sparseFloor", "text"),
    "MEMORY_BRAIN_ATTRACTOR": ("memory.brain.attractor", "text"),
    "MEMORY_BRAIN_FORGETTING": ("memory.brain.forgetting", "text"),
    "MEMORY_BRAIN_BUFFER": ("memory.brain.buffer", "text"),
    "MEMORY_BRAIN_REPLAY": ("memory.brain.replay", "text"),
    "MEMORY_BRAIN_SEMANTIC": ("memory.brain.semantic", "text"),
    "MEMORY_ANCHORS_ENABLED": ("memory.anchors.enabled", "text"),
    "MEMORY_ANCHORS_AUTO_PROMOTE": ("memory.anchors.autoPromote", "text"),
    "MEMORY_ANCHORS_MIN_MENTIONS": ("memory.anchors.minMentions", "text"),
    "MEMORY_ANCHORS_MIN_FACT_DEGREE": ("memory.anchors.minFactDegree", "text"),
    "MEMORY_ANCHORS_MIN_IMPORTANCE": ("memory.anchors.minImportance", "text"),
    "MEMORY_ANCHORS_AUTO_MAX": ("memory.anchors.autoMax", "text"),
    "MEMORY_ANCHORS_FUZZY_MATCH": ("memory.anchors.fuzzyMatch", "text"),
    "MEMORY_ANCHORS_FUZZY_FLOOR": ("memory.anchors.fuzzyFloor", "text"),
    "MEMORY_ANCHORS_RECALL_MAX_ANCHORS": (
        "memory.anchors.recall.maxAnchors",
        "text",
    ),
    "MEMORY_ANCHORS_RECALL_MAX_RELATED": (
        "memory.anchors.recall.maxRelated",
        "text",
    ),
    "MEMORY_ANCHORS_RECALL_MAX_CHARS": ("memory.anchors.recall.maxChars", "text"),
    "MEMORY_ANCHORS_RECALL_RELEVANCE": (
        "memory.anchors.recall.relevance",
        "text",
    ),
    "MEMORY_ANCHORS_RECALL_MAX_FACTS": (
        "memory.anchors.recall.maxFacts",
        "text",
    ),
    "RANK_SIGNAL_RECENCY": ("memory.rankSignal.recency", "text"),
    "RANK_SIGNAL_ACCESS": ("memory.rankSignal.access", "text"),
    "RANK_SIGNAL_QUALITY": ("memory.rankSignal.quality", "text"),
    "QUALITY_ENABLED": ("quality.enabled", "text"),
    "QUALITY_PIPELINE": ("quality.pipeline", "csv"),
    "QUALITY_PROFILES": ("quality.profiles", "json"),
    "QUALITY_DB_PATH": ("quality.dbPath", "text"),
    "QUALITY_LLM_TIMEOUT": ("quality.llm.timeout", "text"),
    "QUALITY_LLM_MAX_TOKENS": ("quality.llm.maxTokens", "text"),
    "QUALITY_LLM_CONCURRENCY": ("quality.llm.concurrency", "text"),
    "QUALITY_LLM_MAX_ATTEMPTS": ("quality.llm.maxAttempts", "text"),
    "QUALITY_LLM_CIRCUIT_THRESHOLD": ("quality.llm.circuitThreshold", "text"),
    "QUALITY_LLM_CIRCUIT_COOLDOWN": ("quality.llm.circuitCooldown", "text"),
    "QUALITY_RULES_MIN_CHARS": ("quality.rules.minChars", "text"),
    "QUALITY_CACHE_ENABLED": ("quality.cache.enabled", "text"),
    "QUALITY_CACHE_TTL_DAYS": ("quality.cache.ttlDays", "text"),
    "QUALITY_CACHE_MAX_ENTRIES": ("quality.cache.maxEntries", "text"),
    "QUALITY_STATS_RETENTION_DAYS": ("quality.observe.statsRetentionDays", "text"),
    "QDRANT_PATH": ("memory.qdrantPath", "text"),
    "FASTEMBED_CACHE_PATH": ("memory.embedder.cacheDir", "text"),
    "EMBEDDER_MODEL": ("memory.embedder.model", "text"),
    "EMBEDDER_IDLE_UNLOAD_SECONDS": ("memory.embedder.idleUnloadSeconds", "text"),
    "MCP_SYNONYMS": ("server.mcp.synonyms", "json"),
    "MCP_TOOL_DEFAULTS": ("server.mcp.toolDefaults", "json"),
    "MODEL_PROXY_URL": ("server.proxy.url", "text"),
    "MODEL_PROXY_PROVIDERS": ("server.proxy.providers", "json"),
    "MODEL_PROXY_CLIENT_ACCEL": ("server.proxy.clientAccel", "json"),
    "MODEL_PROXY_CLIENT_TEXT": ("server.proxy.clientText", "json"),
    "MODEL_PROXY_OUTPUT_FILTER": ("server.proxy.outputFilter", "json"),
    "MODEL_PROXY_CLASSIFIER_MODEL": ("server.proxy.classifierModel", "text"),
    "MODEL_PROXY_RESPONSE_NOTE": ("server.proxy.responseAnnotationEnabled", "text"),
    "MODEL_PROXY_CONTEXT_WARN": ("server.proxy.contextWarnTokens", "text"),
    "MODEL_PROXY_TOOL_OUTPUT_DEDUP": ("server.proxy.toolOutputDedup", "text"),
}


def _serialize(node: JsonValue, kind: str) -> str:
    """Render a YAML value in the exact shape its env consumer expects."""
    if kind == "json":
        return json.dumps(node, ensure_ascii=False)
    if kind == "csv":
        if isinstance(node, list):
            return ",".join(str(item) for item in node)
        return str(node)
    return str(node)


def get(key: str, default: str = "") -> str:
    """Unified config read: env first, native YAML fallback, then `default`."""
    raw = os.environ.get(key)
    if raw is not None:
        return raw
    spec = _YAML_FALLBACKS.get(key)
    if spec is None:
        return default
    node = config_loader.value(spec[0])
    if node is None or node == "" or node == [] or node == {}:
        return default
    return _serialize(node, spec[1])


def raw(path: str, default: JsonValue | None = None) -> JsonValue | None:
    """Raw YAML value at a dotted path; the only config_loader entry for services."""
    return config_loader.value(path, default)


@overload
def yaml_value(path: str, default: bool) -> bool: ...


@overload
def yaml_value(path: str, default: int) -> int: ...


@overload
def yaml_value(path: str, default: float) -> float: ...


@overload
def yaml_value(path: str, default: str) -> str: ...


@overload
def yaml_value(path: str, default: list[str]) -> list[str]: ...


@overload
def yaml_value(path: str, default: tuple[str, ...]) -> tuple[str, ...]: ...


def yaml_value(path: str, default: object) -> object:
    """Read an un-env-mapped YAML tuning value with type-safe fallback."""
    value = config_loader.value(path)
    if value is None or value == "":
        return default
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off", "")
        return bool(value)
    if isinstance(default, int):
        if not isinstance(value, (int, float, str)):
            return default
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(default, float):
        if not isinstance(value, (int, float, str)):
            return default
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        return parsed if math.isfinite(parsed) else default
    if isinstance(default, (list, tuple)):
        if isinstance(value, list):
            items = [str(item) for item in value]
        elif isinstance(value, str):
            items = [item.strip() for item in value.split(",") if item.strip()]
        else:
            return default
        return tuple(items) if isinstance(default, tuple) else items
    if isinstance(default, dict):
        return value if isinstance(value, dict) else dict(default)
    return value


def ai_api_key() -> str:
    """Generic AI API key (shared by text generation and vector embedding, decoupled from provider).

    The env var `AI_API_KEY` is injected by Swift `EnvKeys.aiAPIKey`; the
    consistency of both sides is asserted by
    `scripts/check-router-config-contract.py`.
    """
    return get("AI_API_KEY", "")


def llm_timeout(default: float = 120.0) -> float:
    """LLM single-inference timeout (seconds). The env var `AI_LLM_TIMEOUT` is injected by Swift from `ai.llmTimeout`.

    Missing / non-numeric / non-positive values all fall back to `default`,
    consistent with the "0 = use default" convention of Swift's
    `OpenAIClient.init`. **Do not** apply the `general.httpTimeout` convention
    of "0 = unlimited": the same 0 means the opposite in the two configs and is
    the easiest way to misconfigure "never timeout".
    """
    raw = get("AI_LLM_TIMEOUT", "")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def ui_language(default: str = "") -> str:
    """UI/prompt language (`zh-Hans` / `en`), injected as `GATEWAY_LANG`.

    The prompt directory is selected by it (`prompts/<lang>/<feature>.md`), so
    it must share the same source as the UI language. When not injected it
    returns an empty string, and the caller (prompt_loader) falls back to the
    baseline language.
    """
    return get("GATEWAY_LANG", default)


def summary_model(default: str = _DEFAULT_SUMMARY_MODEL) -> str:
    return get("SUMMARY_MODEL", default)


def summary_api_url(default: str = _DEFAULT_SUMMARY_API_URL) -> str:
    return get("SUMMARY_API_URL", default)


def notes_dir(default: str = _DEFAULT_NOTES_DIR) -> str:
    raw = get("NOTES_DIR", default)
    if not raw:
        # Empty `mcp.knowledgeBasePath` derives from the config root, same as the Swift host.
        base = data_dir()
        raw = os.path.join(base, "notes") if base else ""
    if not raw:
        return ""
    return os.path.expanduser(raw)


def data_dir(default: str = _DEFAULT_DATA_DIR) -> str:
    """State root: `GATEWAY_HOME`, then `default`, then the package home."""
    raw = (os.environ.get("GATEWAY_HOME") or default or "").strip()
    if not raw:
        return str(paths.gateway_home())
    return os.path.abspath(os.path.expanduser(raw))


def summary_exclude_tags() -> set[str]:
    """Read the excluded tag list (comma-separated) from env var SUMMARY_EXCLUDE_TAGS."""
    raw = get("SUMMARY_EXCLUDE_TAGS", "")
    return {t.strip() for t in raw.split(",") if t.strip()}


def _env_nonempty(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw


def _yaml_text(path: str) -> str:
    node = config_loader.value(path)
    return node.strip() if isinstance(node, str) and node.strip() else ""


def qdrant_path() -> str:
    """Qdrant root: env QDRANT_PATH -> memory.qdrantPath -> GATEWAY_HOME/data/qdrant."""
    raw = _env_nonempty("QDRANT_PATH") or _yaml_text("memory.qdrantPath")
    if raw:
        return os.path.expanduser(raw.strip())
    return os.path.join(str(paths.gateway_home()), "data", "qdrant")


def fastembed_cache_path() -> str:
    """FastEmbed cache: env FASTEMBED_CACHE_PATH -> memory.embedder.cacheDir -> cache/fastembed."""
    raw = _env_nonempty("FASTEMBED_CACHE_PATH") or _yaml_text(
        "memory.embedder.cacheDir"
    )
    if raw:
        return os.path.expanduser(raw.strip())
    return os.path.join(str(paths.gateway_cache()), "fastembed")


def embedder_model() -> str:
    """Embedding model id: env EMBEDDER_MODEL -> memory.embedder.model -> built-in default."""
    raw = _env_nonempty("EMBEDDER_MODEL") or _yaml_text("memory.embedder.model")
    if raw:
        return raw.strip()
    from agent_gateway.core.models import DEFAULT_MODEL_ID

    return DEFAULT_MODEL_ID


def embedder_model_configured() -> bool:
    return _env_nonempty("EMBEDDER_MODEL") is not None or bool(
        _yaml_text("memory.embedder.model")
    )


def embedder_idle_unload_configured() -> bool:
    if _env_nonempty("EMBEDDER_IDLE_UNLOAD_SECONDS") is not None:
        return True
    node = config_loader.value("memory.embedder.idleUnloadSeconds")
    return (
        not isinstance(node, bool)
        and isinstance(node, (int, float, str))
        and bool(str(node).strip())
    )


def embedder_idle_unload_seconds() -> int:
    """Idle unload seconds: env -> memory.embedder.idleUnloadSeconds -> 0 (disabled)."""
    raw = _env_nonempty("EMBEDDER_IDLE_UNLOAD_SECONDS")
    if raw is not None:
        try:
            return max(0, int(float(raw.strip())))
        except ValueError:
            pass
    node = config_loader.value("memory.embedder.idleUnloadSeconds")
    if isinstance(node, bool):
        return 0
    if isinstance(node, (int, float)):
        return max(0, int(node))
    if isinstance(node, str):
        try:
            return max(0, int(float(node.strip())))
        except ValueError:
            return 0
    return 0


def _json_text(env_name: str, path: str) -> str:
    raw = _env_nonempty(env_name)
    if raw is not None:
        return raw.strip()
    node = config_loader.value(path)
    if node in (None, "", [], {}):
        return ""
    if isinstance(node, str):
        return node.strip()
    return json.dumps(node, ensure_ascii=False)


def mcp_synonyms_text() -> str:
    return _json_text("MCP_SYNONYMS", "server.mcp.synonyms")


def mcp_tool_defaults_text() -> str:
    return _json_text("MCP_TOOL_DEFAULTS", "server.mcp.toolDefaults")


def _json_list_value(value: JsonValue | None) -> list[JsonValue]:
    return list(value) if isinstance(value, list) else []


def _coerce_int(value: JsonValue | None, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, (bool, int)):
        return int(value)
    if isinstance(value, float):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return default
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _fallback_list(node: dict[str, JsonValue], *keys: str) -> list[JsonValue]:
    for key in keys:
        value = node.get(key)
        if value:
            return _json_list_value(value)
    return []


def _providers_payload() -> list[dict[str, JsonValue]]:
    node = config_loader.value("server.proxy.providers")
    payload: list[dict[str, JsonValue]] = []
    if not isinstance(node, list):
        return payload
    for item in node:
        if not isinstance(item, dict):
            continue
        payload.append(
            {
                "name": item.get("name", ""),
                "url": item.get("url", ""),
                "api_format": item.get("apiFormat", item.get("api_format", "")),
                "api_key": item.get("apiKey", item.get("api_key", "")),
                "models": _json_list_value(item.get("models")),
            }
        )
    return payload


def proxy_providers_text() -> str:
    raw = _env_nonempty("MODEL_PROXY_PROVIDERS")
    if raw is not None:
        return raw.strip()
    payload = _providers_payload()
    return json.dumps(payload, ensure_ascii=False) if payload else ""


def proxies_payload() -> list[dict[str, JsonValue]]:
    return _providers_payload()


def proxy_url() -> str:
    raw = _env_nonempty("MODEL_PROXY_URL")
    if raw is not None:
        return raw.strip()
    return _yaml_text("server.proxy.url")


def proxy_classifier_model() -> str:
    raw = _env_nonempty("MODEL_PROXY_CLASSIFIER_MODEL")
    if raw is not None:
        return raw.strip()
    return _yaml_text("server.proxy.classifierModel")


def _object_bool(node: dict[str, JsonValue], *keys: str) -> bool:
    for key in keys:
        if key not in node or node[key] is None:
            continue
        value = node[key]
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    return False


def _client_accel_payload() -> dict[str, JsonValue] | None:
    node = config_loader.value("server.proxy.clientAccel")
    if not isinstance(node, dict) or not node:
        return None
    clients: list[JsonValue] = []
    for item in _json_list_value(node.get("clients")):
        if not isinstance(item, dict):
            continue
        clients.append(
            {
                "name": item.get("name", ""),
                "user_agent_contains": _json_list_value(item.get("userAgentContains")),
                "header_present": _json_list_value(item.get("headerPresent")),
            }
        )
    return {
        "enabled": bool(node.get("enabled", True)),
        "replace_defaults": _object_bool(node, "replaceDefaults", "replace_defaults"),
        "clients": clients,
    }


def proxy_client_accel_text() -> str:
    raw = _env_nonempty("MODEL_PROXY_CLIENT_ACCEL")
    if raw is not None:
        return raw.strip()
    payload = _client_accel_payload()
    return json.dumps(payload, ensure_ascii=False) if payload is not None else ""


def _client_text_payload() -> dict[str, JsonValue] | None:
    node = config_loader.value("server.proxy.clientText")
    if not isinstance(node, dict) or not node:
        return None
    return {
        "continuation_prefixes": _json_list_value(node.get("continuationPrefixes")),
        "summary_prefixes": _json_list_value(node.get("summaryPrefixes")),
        "injected_tags": _json_list_value(node.get("injectedTags")),
        "replace_defaults": _object_bool(node, "replaceDefaults", "replace_defaults"),
    }


def proxy_client_text_text() -> str:
    raw = _env_nonempty("MODEL_PROXY_CLIENT_TEXT")
    if raw is not None:
        return raw.strip()
    payload = _client_text_payload()
    return json.dumps(payload, ensure_ascii=False) if payload is not None else ""


def _output_filter_payload() -> dict[str, JsonValue] | None:
    node = config_loader.value("server.proxy.outputFilter")
    if not isinstance(node, dict) or not node:
        return None
    rules: list[JsonValue] = []
    for item in _json_list_value(node.get("rules")):
        if not isinstance(item, dict):
            continue
        rules.append(
            {
                "command": item.get("command", ""),
                "subcommand": item.get("subcommand", ""),
                "max_bytes": _coerce_int(
                    item.get("maxBytes", item.get("max_bytes", 0))
                ),
                "drop_lines": _fallback_list(item, "dropLines", "drop_lines"),
                "keep_lines": _fallback_list(item, "keepLines", "keep_lines"),
            }
        )
    return {
        "enabled": bool(node.get("enabled", True)),
        "max_bytes": _coerce_int(node.get("maxBytes", node.get("max_bytes", 0))),
        "format_compress": bool(
            node.get("formatCompress", node.get("format_compress", True))
        ),
        "fold_repeated_lines": bool(
            node.get("foldRepeatedLines", node.get("fold_repeated_lines", False))
        ),
        "bypass_tools": _fallback_list(node, "bypassTools", "bypass_tools"),
        "shell_tools": _fallback_list(node, "shellTools", "shell_tools"),
        "rules": rules,
    }


def proxy_output_filter_text() -> str:
    raw = _env_nonempty("MODEL_PROXY_OUTPUT_FILTER")
    if raw is not None:
        return raw.strip()
    payload = _output_filter_payload()
    return json.dumps(payload, ensure_ascii=False) if payload is not None else ""


def proxy_tool_output_dedup() -> bool:
    raw = _env_nonempty("MODEL_PROXY_TOOL_OUTPUT_DEDUP")
    if raw is not None:
        return _flag(raw, True)
    return bool(yaml_value("server.proxy.toolOutputDedup", True))


def proxy_response_annotation_enabled() -> bool:
    raw = _env_nonempty("MODEL_PROXY_RESPONSE_NOTE")
    if raw is not None:
        return _flag(raw, True)
    return bool(yaml_value("server.proxy.responseAnnotationEnabled", True))


def proxy_context_warn_tokens() -> int:
    raw = _env_nonempty("MODEL_PROXY_CONTEXT_WARN")
    if raw is not None:
        try:
            return max(0, int(raw.strip()))
        except ValueError:
            pass
    return max(
        0, _coerce_int(config_loader.value("server.proxy.contextWarnTokens"), 300_000)
    )


def memory_protect_importance() -> int | None:
    """Importance at or above which contradiction checks skip a memory.

    Zero disables the threshold; returning it as-is would protect every memory,
    because every importance is >= 0.
    """
    raw = get("MEMORY_PROTECT_IMPORTANCE", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        return None
    return value if value > 0 else None


def memory_max_content_chars() -> int | None:
    """Soft write limit for one fact; empty means no limit."""
    raw = get("MEMORY_MAX_CONTENT_CHARS", "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def memory_max_summaries() -> int | None:
    """Global cap on active consolidation summaries; empty or zero disables merging."""
    raw = get("MEMORY_MAX_SUMMARIES", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        return None
    return value if value > 0 else None


def memory_max_summaries_per_episode() -> int | None:
    """Per-episode cap on active consolidation summaries."""
    raw = get("MEMORY_MAX_SUMMARIES_PER_EPISODE", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        return None
    return value if value > 0 else None


def _flag(raw: str, default: bool) -> bool:
    value = raw.strip().lower()
    if not value:
        return default
    return value not in ("0", "false", "off", "no")


def memory_neuron_enabled() -> bool:
    return _flag(get("MEMORY_NEURON_ENABLED", ""), True)


def memory_neuron_build_enabled() -> bool:
    return _flag(get("MEMORY_NEURON_BUILD", ""), True)


def memory_neuron_maintenance_enabled() -> bool:
    return _flag(get("MEMORY_NEURON_MAINTENANCE", ""), True)


def memory_neuron_max_depth() -> int:
    return max(1, min(5, _int(get("MEMORY_NEURON_MAX_DEPTH", ""), 3)))


def memory_neuron_beam() -> int:
    return max(1, min(20, _int(get("MEMORY_NEURON_BEAM", ""), 5)))


def memory_neuron_activation_floor() -> float:
    raw = get("MEMORY_NEURON_ACTIVATION_FLOOR", "").strip()
    if not raw:
        return 0.15
    try:
        value = float(raw)
    except ValueError:
        return 0.15
    return max(0.0, min(1.0, value))


def memory_neuron_archive_days() -> int:
    """Retention for archived tiers; 0 or negative falls back to the default."""
    value = _int(get("MEMORY_NEURON_ARCHIVE_DAYS", ""), 180)
    return value if value > 0 else 180


def memory_neuron_trash_days() -> int:
    """Retention for trashed tiers; 0 or negative falls back to the default."""
    value = _int(get("MEMORY_NEURON_TRASH_DAYS", ""), 30)
    return value if value > 0 else 30


def memory_neuron_llm_pairs() -> int:
    return max(0, _int(get("MEMORY_NEURON_LLM_PAIRS", ""), 100))


def memory_neuron_orphan_sweep() -> int:
    return max(0, _int(get("MEMORY_NEURON_ORPHAN_SWEEP", ""), 200))


def memory_neuron_orphan_llm_pairs() -> int:
    return max(0, _int(get("MEMORY_NEURON_ORPHAN_LLM_PAIRS", ""), 40))


def memory_neuron_eval_freeze() -> bool:
    return _flag(get("MEMORY_NEURON_EVAL_FREEZE", ""), False)


def memory_brain_pair_mode() -> str:
    mode = get("MEMORY_BRAIN_PAIR_MODE", "").strip().lower()
    return mode if mode in {"v2", "v3"} else "v3"


def memory_brain_attractor() -> bool:
    return _flag(get("MEMORY_BRAIN_ATTRACTOR", ""), True)


def memory_brain_forgetting() -> bool:
    return _flag(get("MEMORY_BRAIN_FORGETTING", ""), True)


def memory_brain_buffer() -> bool:
    return _flag(get("MEMORY_BRAIN_BUFFER", ""), True)


def memory_brain_replay() -> bool:
    return _flag(get("MEMORY_BRAIN_REPLAY", ""), True)


def memory_brain_semantic() -> bool:
    return _flag(get("MEMORY_BRAIN_SEMANTIC", ""), True)


def memory_brain_sparse_floor() -> float:
    raw = get("MEMORY_BRAIN_SPARSE_FLOOR", "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return max(0.0, min(1.0, value))


def memory_anchors_enabled() -> bool:
    return _flag(get("MEMORY_ANCHORS_ENABLED", ""), True)


def memory_anchors_auto_promote() -> bool:
    return _flag(get("MEMORY_ANCHORS_AUTO_PROMOTE", ""), True)


def memory_anchors_min_mentions() -> int:
    return max(1, _int(get("MEMORY_ANCHORS_MIN_MENTIONS", ""), 3))


def memory_anchors_min_fact_degree() -> int:
    return max(0, _int(get("MEMORY_ANCHORS_MIN_FACT_DEGREE", ""), 2))


def memory_anchors_min_importance() -> int:
    return max(1, min(10, _int(get("MEMORY_ANCHORS_MIN_IMPORTANCE", ""), 7)))


def memory_anchors_auto_max() -> int:
    return max(1, _int(get("MEMORY_ANCHORS_AUTO_MAX", ""), 200))


def memory_anchors_fuzzy_match() -> bool:
    return _flag(get("MEMORY_ANCHORS_FUZZY_MATCH", ""), True)


def memory_anchors_fuzzy_floor() -> float:
    raw = get("MEMORY_ANCHORS_FUZZY_FLOOR", "").strip()
    if not raw:
        return 0.55
    try:
        value = float(raw)
    except ValueError:
        return 0.55
    return max(0.0, min(1.0, value))


def memory_anchors_recall_max_anchors() -> int:
    return max(1, min(20, _int(get("MEMORY_ANCHORS_RECALL_MAX_ANCHORS", ""), 3)))


def memory_anchors_recall_max_related() -> int:
    return max(0, min(20, _int(get("MEMORY_ANCHORS_RECALL_MAX_RELATED", ""), 3)))


def memory_anchors_recall_max_chars() -> int:
    return max(0, _int(get("MEMORY_ANCHORS_RECALL_MAX_CHARS", ""), 2000))


def memory_anchors_recall_relevance() -> bool:
    return _flag(get("MEMORY_ANCHORS_RECALL_RELEVANCE", ""), True)


def memory_anchors_recall_max_facts() -> int:
    return max(1, min(20, _int(get("MEMORY_ANCHORS_RECALL_MAX_FACTS", ""), 8)))


def memory_projects() -> tuple[str, ...]:
    """Optional project names used to infer the project dimension from paths."""
    names: list[str] = []
    for value in _json_strings(get("MEMORY_PROJECTS", "")):
        name = value.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def memory_neuron_review_concurrency() -> int:
    """Parallel LLM review batches; 1 keeps the sequential behavior."""
    return max(1, min(32, _int(get("MEMORY_NEURON_REVIEW_CONCURRENCY", ""), 1)))


def _weight(raw: str) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def rank_signal_weights() -> dict[str, float]:
    """Optional ranking signals; all zero means plain score ordering.

    Each key is read literally so `--export-contracts` picks it up; a loop over
    a key list is invisible to the AST scan and would drop it from the contract.
    """
    return {
        "recency": _weight(get("RANK_SIGNAL_RECENCY", "0")),
        "access": _weight(get("RANK_SIGNAL_ACCESS", "0")),
        "quality": _weight(get("RANK_SIGNAL_QUALITY", "0")),
    }


def _int(raw: str, default: int) -> int:
    try:
        return int(raw)
    except (ValueError, TypeError):
        return default


def log_max_size(default: int = 10 * 1024 * 1024) -> int:
    """Log file size limit before rotation (`logging.maxSize`)."""
    value = _int(get("GATEWAY_LOG_MAX_SIZE", ""), default)
    return value if value > 0 else default


def log_backup_count(default: int = 3) -> int:
    """Number of rotated log backups kept (`logging.backupCount`)."""
    value = _int(get("GATEWAY_LOG_BACKUP_COUNT", ""), default)
    return value if value > 0 else default


def _json_list(raw: str) -> list[JsonValue]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def _json_strings(raw: str) -> list[str]:
    return [v for v in _json_list(raw) if isinstance(v, str)]


def read_unsupported_hosts() -> tuple[str, ...]:
    """Hosts rejected by read_url with unsupported_site; empty disables the rule."""
    hosts: list[str] = []
    for value in _json_strings(get("READ_UNSUPPORTED_HOSTS", "")):
        host = value.strip().lower().split(":")[0]
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def note_exclude_dirs() -> set[str]:
    """Note directory names to skip (JSON array). Empty = exclude nothing.

    Entries match by basename at any depth, so "Private" and "/notes/Private"
    are equivalent. ".", ".." and glob-looking entries are ignored.
    """
    names: set[str] = set()
    for value in _json_strings(get("NOTE_EXCLUDE_DIRS", "")):
        name = value.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if name and name not in {".", ".."} and not any(c in name for c in "*?[]"):
            names.add(name)
    return names


def note_extensions(default: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Note file extensions (JSON array). Empty/invalid = ``default``.

    "md" / ".MD" / "*.md" all normalize to ".md"; entries containing path
    separators or leftover glob characters are ignored.
    """
    out: list[str] = []
    for value in _json_strings(get("NOTE_EXTENSIONS", "")):
        ext = value.strip().lower()
        if ext.startswith("*."):
            ext = ext[1:]
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if ext == "." or any(c in ext for c in "*?[]/\\"):
            continue
        if ext not in out:
            out.append(ext)
    return tuple(out) or tuple(default)
