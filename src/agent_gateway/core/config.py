"""Shared config reading layer.

The duplicated env reads and defaults of the three monoliths
(server.py / summarize.py / token_proxy.py) are consolidated here,
eliminating "the same variable read in 2-3 files, defaults hardcoded
and scattered" duplication.

Usage (flat same-directory import, reusing the log_utils pattern):
    from agent_gateway.core.config import summary_model, notes_dir, data_dir

Notes:
- This module is a pure function layer depending only on the os standard
  library; importing it has no side effects -- server.py's module-level
  side-effect ordering (setting POSTHOG_DISABLED/MEM0_TELEMETRY before
  importing mem0) is unaffected.
- All returns are expanded strings (defaults run through expanduser); the
  caller decides whether to wrap them in Path (e.g. summarize.py wraps with
  Path(...)).
- Config-surface env keys resolve with env -> YAML -> default priority here;
  runtime host/port envs and the internal proxy token remain explicit reads.
- The LLM is addressed only by model name; routing, upstream URL and API key
  live in the model-proxy provider table.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from typing import overload

from agent_gateway.core import config_loader, paths
from agent_gateway.core.config_defaults import AnchorRelevanceConfig
from agent_gateway.core.conventions import DEFAULT_PROXY_PORT
from agent_gateway.core.llm_contract import INTERNAL_TOKEN_ENV
from agent_gateway.core.numbers import clamp_float, clamp_int, coerce_float, coerce_int
from agent_gateway.core.tenant import (
    LOCAL_TENANT_ID,
    TenantContext,
    current_tenant_context,
)
from agent_gateway.core.types import JsonValue

# Empty string = injected by the Swift layer via env var; when not injected, the related feature is disabled
_DEFAULT_SUMMARY_MODEL = ""
_DEFAULT_NOTES_DIR = ""
_DEFAULT_DATA_DIR = ""

#: env name -> (gateway YAML dotted path, serialization); fallback when env is empty.
_YAML_FALLBACKS: dict[str, tuple[str, str]] = {
    "AI_LLM_TIMEOUT": ("llm.timeout", "text"),
    "GATEWAY_LANG": ("language", "text"),
    "SUMMARY_MODEL": ("llm.model", "text"),
    "NOTES_DIR": ("notes.dir", "text"),
    "STORAGE_BACKEND_DRIVER": ("storage.backend.driver", "text"),
    "STORAGE_PG_DSN": ("storage.backend.pgDsn", "text"),
    "STORAGE_BUCKET": ("storage.backend.bucket", "text"),
    "STORAGE_S3_ENDPOINT": ("storage.backend.s3Endpoint", "text"),
    "STORAGE_S3_REGION": ("storage.backend.s3Region", "text"),
    "STORAGE_S3_ACCESS_KEY": ("storage.backend.s3AccessKey", "text"),
    "STORAGE_S3_SECRET_KEY": ("storage.backend.s3SecretKey", "text"),
    "SUMMARY_EXCLUDE_TAGS": ("notes.excludeTags", "csv"),
    "GATEWAY_LOG_MAX_SIZE": ("logging.maxSize", "text"),
    "GATEWAY_LOG_BACKUP_COUNT": ("logging.backupCount", "text"),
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
    "QDRANT_URL": ("memory.qdrantUrl", "text"),
    "QDRANT_API_KEY": ("memory.qdrantApiKey", "text"),
    "FASTEMBED_CACHE_PATH": ("memory.embedder.cacheDir", "text"),
    "EMBEDDER_MODEL": ("memory.embedder.model", "text"),
    "EMBEDDER_IDLE_UNLOAD_SECONDS": ("memory.embedder.idleUnloadSeconds", "text"),
    "MCP_SYNONYMS": ("server.mcp.synonyms", "json"),
    "MCP_TOOL_DEFAULTS": ("server.mcp.toolDefaults", "json"),
    "MODEL_PROXY_PROVIDERS": ("server.proxy.providers", "json"),
    "MODEL_PROXY_CLASSIFIER_ADAPTERS": ("server.proxy.classifierAdapters", "json"),
    "MODEL_PROXY_CLIENT_TEXT": ("server.proxy.clientText", "json"),
    "MODEL_PROXY_OUTPUT_FILTER": ("server.proxy.outputFilter", "json"),
    "MODEL_PROXY_CLASSIFIER_MODEL": ("server.proxy.classifierModel", "text"),
    "MODEL_PROXY_RESPONSE_NOTE": ("server.proxy.responseAnnotationEnabled", "text"),
    "MODEL_PROXY_STRICT_ROUTING": ("server.proxy.strictRouting", "text"),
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


def _effective_context(context: TenantContext | None) -> TenantContext | None:
    return context if context is not None else current_tenant_context()


def _env_allowed(context: TenantContext | None) -> bool:
    """Process env is the local host surface; named tenants resolve tenant YAML."""
    context = _effective_context(context)
    return context is None or context.tenant_id == LOCAL_TENANT_ID


def _uses_global_config(context: TenantContext | None) -> bool:
    context = _effective_context(context)
    if context is None:
        return True
    if context.tenant_id != LOCAL_TENANT_ID:
        return False
    return os.path.abspath(context.root) == str(paths.gateway_home())


def _yaml_node(
    path: str, default: JsonValue | None, context: TenantContext | None
) -> JsonValue | None:
    context = _effective_context(context)
    if context is None or _uses_global_config(context):
        return config_loader.value(path, default)
    document = config_loader.load_document(
        config_loader.config_file_for_root(context.root)
    )
    return config_loader.value_in(document, path, default)


def get(
    key: str,
    default: str = "",
    *,
    context: TenantContext | None = None,
) -> str:
    """Unified config read: env (local tenant) → YAML → default."""
    if _env_allowed(context):
        raw = os.environ.get(key)
        if raw is not None:
            return raw
    spec = _YAML_FALLBACKS.get(key)
    if spec is None:
        return default
    node = _yaml_node(spec[0], None, context)
    if node is None or node == "" or node == [] or node == {}:
        return default
    return _serialize(node, spec[1])


def raw(
    path: str,
    default: JsonValue | None = None,
    *,
    context: TenantContext | None = None,
) -> JsonValue | None:
    """Raw YAML value at a dotted path; the only config_loader entry for services."""
    return _yaml_node(path, default, context)


def config_file_fingerprint(context: TenantContext) -> tuple[int, int, str]:
    """Stat + sha256 fingerprint of a tenant config file for caches."""
    import hashlib
    from pathlib import Path

    ctx = _effective_context(context)
    if ctx is None or _uses_global_config(ctx):
        path = Path(config_loader.config_file())
    else:
        path = Path(config_loader.config_file_for_root(ctx.root))
    try:
        raw = path.read_bytes()
        stat = path.stat()
    except OSError:
        return (0, 0, "")
    return (stat.st_mtime_ns, stat.st_size, hashlib.sha256(raw).hexdigest())


def cfg_int(
    path: str,
    default: int,
    *,
    context: TenantContext | None = None,
) -> int:
    return coerce_int(raw(path, default, context=context), default)


def cfg_float(
    path: str,
    default: float,
    *,
    context: TenantContext | None = None,
) -> float:
    return coerce_float(raw(path, default, context=context), default)


@overload
def yaml_value(
    path: str, default: bool, *, context: TenantContext | None = None
) -> bool: ...


@overload
def yaml_value(
    path: str, default: int, *, context: TenantContext | None = None
) -> int: ...


@overload
def yaml_value(
    path: str, default: float, *, context: TenantContext | None = None
) -> float: ...


@overload
def yaml_value(
    path: str, default: str, *, context: TenantContext | None = None
) -> str: ...


@overload
def yaml_value(
    path: str, default: list[str], *, context: TenantContext | None = None
) -> list[str]: ...


@overload
def yaml_value(
    path: str, default: tuple[str, ...], *, context: TenantContext | None = None
) -> tuple[str, ...]: ...


def yaml_value(
    path: str,
    default: object,
    *,
    context: TenantContext | None = None,
) -> object:
    """Read an un-env-mapped YAML tuning value with type-safe fallback."""
    value = _yaml_node(path, None, context)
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


def model_proxy_port(
    context: TenantContext | None = None, default: int = DEFAULT_PROXY_PORT
) -> int:
    """Local model-proxy port: MODEL_PROXY_PORT (local tenant) -> server.proxy.port -> default."""
    if _env_allowed(context):
        raw = (os.environ.get("MODEL_PROXY_PORT") or "").strip()
        if raw:
            try:
                port = int(raw)
            except ValueError:
                port = 0
            if port > 0:
                return port
    configured = yaml_value("server.proxy.port", default, context=context)
    return (
        int(configured) if isinstance(configured, int) and configured > 0 else default
    )


def llm_proxy_base_url(context: TenantContext | None = None) -> str:
    """Base URL of the local proxy's transparent OpenAI-compatible entry."""
    return f"http://127.0.0.1:{model_proxy_port(context)}/raw/v1"


def internal_auth_token(context: TenantContext | None = None) -> str:
    """Runtime token injected by the host for trusted internal proxy calls."""
    return (os.environ.get(INTERNAL_TOKEN_ENV) or "").strip()


def llm_timeout(default: float = 120.0, context: TenantContext | None = None) -> float:
    """LLM single-inference timeout (seconds); non-positive values fall back."""
    raw = get("AI_LLM_TIMEOUT", "", context=context)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def ui_language(context: TenantContext | None = None, default: str = "") -> str:
    """UI/prompt language (`zh-Hans` / `en`), injected as `GATEWAY_LANG`."""
    return get("GATEWAY_LANG", default, context=context)


def summary_model(
    context: TenantContext | None = None,
    default: str = _DEFAULT_SUMMARY_MODEL,
) -> str:
    return get("SUMMARY_MODEL", default, context=context)


def notes_dir(context: TenantContext | None = None) -> str:
    raw_value = get("NOTES_DIR", _DEFAULT_NOTES_DIR, context=context)
    if not raw_value:
        base = data_dir(context)
        raw_value = os.path.join(base, "notes") if base else ""
    if not raw_value:
        return ""
    base = os.path.expanduser(raw_value)
    scope_id = _notes_scope_id(context)
    if not scope_id:
        return base
    return os.path.join(base, "scopes", scope_id)


def _notes_scope_id(context: TenantContext | None = None) -> str:
    from agent_gateway.core.scope import bound_scope_id

    return bound_scope_id(context)


def data_dir(
    context: TenantContext | None = None,
    default: str = _DEFAULT_DATA_DIR,
) -> str:
    """State root: tenant root, or `GATEWAY_HOME` when no tenant is bound."""
    context = _effective_context(context)
    if context is not None:
        return context.root
    raw = (os.environ.get("GATEWAY_HOME") or default or "").strip()
    if not raw:
        return str(paths.gateway_home())
    return os.path.abspath(os.path.expanduser(raw))


def summary_exclude_tags(context: TenantContext | None = None) -> set[str]:
    """Read the excluded tag list (comma-separated) from SUMMARY_EXCLUDE_TAGS."""
    raw = get("SUMMARY_EXCLUDE_TAGS", "", context=context)
    return {t.strip() for t in raw.split(",") if t.strip()}


def _env_nonempty(name: str, context: TenantContext | None = None) -> str | None:
    if not _env_allowed(context):
        return None
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw


def _yaml_text(path: str, context: TenantContext | None = None) -> str:
    node = _yaml_node(path, None, context)
    return node.strip() if isinstance(node, str) and node.strip() else ""


def qdrant_path(context: TenantContext | None = None) -> str:
    """Qdrant root: env (local) -> memory.qdrantPath -> tenant root/data/qdrant."""
    raw = _env_nonempty("QDRANT_PATH", context) or _yaml_text(
        "memory.qdrantPath", context
    )
    if raw:
        return os.path.expanduser(raw.strip())
    context = _effective_context(context)
    base = context.root if context is not None else str(paths.gateway_home())
    return os.path.join(base, "data", "qdrant")


def qdrant_url(context: TenantContext | None = None) -> str:
    """Qdrant service URL: env (local) -> memory.qdrantUrl -> empty (local mode)."""
    from urllib.parse import urlsplit

    raw = _env_nonempty("QDRANT_URL", context) or _yaml_text(
        "memory.qdrantUrl", context
    )
    text = str(raw or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return text


def qdrant_api_key(context: TenantContext | None = None) -> str:
    """Qdrant service API key: env (local) -> memory.qdrantApiKey -> empty."""
    raw = _env_nonempty("QDRANT_API_KEY", context) or _yaml_text(
        "memory.qdrantApiKey", context
    )
    return str(raw or "").strip()


def fastembed_cache_path(context: TenantContext | None = None) -> str:
    """FastEmbed cache: env (local) -> memory.embedder.cacheDir -> cache/fastembed."""
    raw = _env_nonempty("FASTEMBED_CACHE_PATH", context) or _yaml_text(
        "memory.embedder.cacheDir", context
    )
    if raw:
        return os.path.expanduser(raw.strip())
    context = _effective_context(context)
    if context is not None and context.tenant_id != LOCAL_TENANT_ID:
        return os.path.join(context.root, "cache", "fastembed")
    return os.path.join(str(paths.gateway_cache()), "fastembed")


def embedder_model(context: TenantContext | None = None) -> str:
    """Embedding model id: env (local) -> memory.embedder.model -> built-in default."""
    raw = _env_nonempty("EMBEDDER_MODEL", context) or _yaml_text(
        "memory.embedder.model", context
    )
    if raw:
        return raw.strip()
    from agent_gateway.core.models import DEFAULT_MODEL_ID

    return DEFAULT_MODEL_ID


def embedder_model_configured(context: TenantContext | None = None) -> bool:
    return _env_nonempty("EMBEDDER_MODEL", context) is not None or bool(
        _yaml_text("memory.embedder.model", context)
    )


def embedder_idle_unload_configured(context: TenantContext | None = None) -> bool:
    if _env_nonempty("EMBEDDER_IDLE_UNLOAD_SECONDS", context) is not None:
        return True
    node = _yaml_node("memory.embedder.idleUnloadSeconds", None, context)
    return (
        not isinstance(node, bool)
        and isinstance(node, (int, float, str))
        and bool(str(node).strip())
    )


def embedder_idle_unload_seconds(context: TenantContext | None = None) -> int:
    """Idle unload seconds: env -> memory.embedder.idleUnloadSeconds -> 0 (disabled)."""
    raw = _env_nonempty("EMBEDDER_IDLE_UNLOAD_SECONDS", context)
    if raw is not None:
        try:
            return max(0, int(float(raw.strip())))
        except ValueError:
            pass
    node = _yaml_node("memory.embedder.idleUnloadSeconds", None, context)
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


def _json_text(env_name: str, path: str, context: TenantContext | None = None) -> str:
    raw = _env_nonempty(env_name, context)
    if raw is not None:
        return raw.strip()
    node = _yaml_node(path, None, context)
    if node in (None, "", [], {}):
        return ""
    if isinstance(node, str):
        return node.strip()
    return json.dumps(node, ensure_ascii=False)


def mcp_synonyms_text(context: TenantContext | None = None) -> str:
    return _json_text("MCP_SYNONYMS", "server.mcp.synonyms", context)


def mcp_tool_defaults_text(context: TenantContext | None = None) -> str:
    return _json_text("MCP_TOOL_DEFAULTS", "server.mcp.toolDefaults", context)


def _json_list_value(value: JsonValue | None) -> list[JsonValue]:
    return list(value) if isinstance(value, list) else []


def _coerce_int(value: JsonValue | None, default: int = 0) -> int:
    return coerce_int(value, default)


def _env_or_json_text(
    env_name: str, build: Callable[[], object], context: TenantContext | None = None
) -> str:
    raw_value = _env_nonempty(env_name, context)
    if raw_value is not None:
        return raw_value.strip()
    payload = build()
    return json.dumps(payload, ensure_ascii=False) if payload else ""


def _env_int_or_none(
    env_name: str,
    *,
    positive: bool = False,
    context: TenantContext | None = None,
) -> int | None:
    raw_value = get(env_name, "", context=context).strip()
    if not raw_value:
        return None
    try:
        value = int(raw_value)
    except ValueError:
        return None
    if positive and value <= 0:
        return None
    return value


def _providers_payload(
    context: TenantContext | None = None,
) -> list[dict[str, JsonValue]]:
    node = _yaml_node("server.proxy.providers", None, context)
    payload: list[dict[str, JsonValue]] = []
    if not isinstance(node, list):
        return payload
    for item in node:
        if not isinstance(item, dict):
            continue
        entry: dict[str, JsonValue] = {
            "name": item.get("name", ""),
            "url": item.get("url", ""),
            "api_format": item.get("apiFormat", ""),
            "api_key": item.get("apiKey", ""),
            "models": _json_list_value(item.get("models")),
        }
        aliases = item.get("aliases")
        if isinstance(aliases, dict):
            cleaned: dict[str, JsonValue] = {}
            for alias, target in aliases.items():
                if not isinstance(alias, str) or not isinstance(target, str):
                    continue
                alias_name = alias.strip()
                target_model = target.strip()
                if alias_name and target_model:
                    cleaned[alias_name] = target_model
            if cleaned:
                entry["aliases"] = cleaned
        payload.append(entry)
    return payload


def proxy_providers_text(context: TenantContext | None = None) -> str:
    return _env_or_json_text(
        "MODEL_PROXY_PROVIDERS",
        lambda: _providers_payload(context) or None,
        context,
    )


def proxies_payload(context: TenantContext | None = None) -> list[dict[str, JsonValue]]:
    return _providers_payload(context)


def proxy_classifier_model(context: TenantContext | None = None) -> str:
    raw = _env_nonempty("MODEL_PROXY_CLASSIFIER_MODEL", context)
    if raw is not None:
        return raw.strip()
    return _yaml_text("server.proxy.classifierModel", context)


def _object_bool(node: dict[str, JsonValue], *keys: str) -> bool:
    for key in keys:
        if key not in node or node[key] is None:
            continue
        value = node[key]
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    return False


def _adapter_clients_payload(value: JsonValue | None) -> list[JsonValue]:
    clients: list[JsonValue] = []
    for item in _json_list_value(value):
        if not isinstance(item, dict):
            continue
        clients.append(
            {
                "name": item.get("name", ""),
                "user_agent_contains": _json_list_value(item.get("userAgentContains")),
                "header_present": _json_list_value(item.get("headerPresent")),
            }
        )
    return clients


def _adapter_nested(node: JsonValue | None) -> dict[str, JsonValue]:
    return node if isinstance(node, dict) else {}


def _classifier_adapters_payload(
    context: TenantContext | None = None,
) -> list[dict[str, JsonValue]] | None:
    node = _yaml_node("server.proxy.classifierAdapters", None, context)
    if not isinstance(node, list) or not node:
        return None
    payload: list[dict[str, JsonValue]] = []
    for item in node:
        if not isinstance(item, dict):
            continue
        request = _adapter_nested(item.get("request"))
        extract = _adapter_nested(item.get("extract"))
        response = _adapter_nested(item.get("response"))
        api_format = item.get("apiFormat", "")
        is_openai = api_format == "openai"
        payload.append(
            {
                "id": item.get("id", ""),
                "name": item.get("name", ""),
                "builtin": bool(item.get("builtin", False)),
                "enabled": bool(item.get("enabled", True)),
                "api_format": item.get("apiFormat", ""),
                "clients": _adapter_clients_payload(item.get("clients")),
                "request": {
                    "bypass_rewrites": bool(request.get("bypassRewrites", True)),
                    "rewrite_prompt": bool(request.get("rewritePrompt", True)),
                    "local_only": bool(request.get("localOnly", False)),
                    "disable_thinking": bool(request.get("disableThinking", True)),
                    "min_max_tokens": request.get("minMaxTokens", 0),
                    "temperature": request.get("temperature", 0.0),
                    "max_messages": request.get("maxMessages", 2),
                    "allow_stream": bool(request.get("allowStream", False)),
                    "allow_tools": bool(request.get("allowTools", False)),
                },
                "extract": {
                    "message_role": extract.get("messageRole", "user"),
                    "text_block_type": extract.get("textBlockType", "text"),
                    "transcript_start_tag": extract.get(
                        "transcriptStartTag", "<transcript>"
                    ),
                    "transcript_end_tag": extract.get(
                        "transcriptEndTag", "</transcript>"
                    ),
                    "skip_keys": (
                        _json_list_value(extract.get("skipKeys"))
                        if "skipKeys" in extract
                        else ["user"]
                    ),
                },
                "response": {
                    "severity_tag": response.get("severityTag", "severity"),
                    "category_tag": response.get("categoryTag", "category"),
                    "thinking_tag": response.get("thinkingTag", "thinking"),
                    "threshold": response.get("threshold", 50),
                    "max_severity": response.get("maxSeverity", 100),
                    "category_pattern": response.get(
                        "categoryPattern", r"[A-Za-z0-9 &_-]{1,64}"
                    ),
                    "pass_stop_reasons": (
                        _json_list_value(response.get("passStopReasons"))
                        if "passStopReasons" in response
                        else (["stop"] if is_openai else ["end_turn", "stop_sequence"])
                    ),
                    "refusal_stop_reason": response.get(
                        "refusalStopReason",
                        "content_filter" if is_openai else "refusal",
                    ),
                    "default_block_category": response.get(
                        "defaultBlockCategory", "Blocked"
                    ),
                },
                "rewrite_instruction": item.get("rewriteInstruction", ""),
            }
        )
    return payload


def proxy_classifier_adapters_text(context: TenantContext | None = None) -> str:
    return _env_or_json_text(
        "MODEL_PROXY_CLASSIFIER_ADAPTERS",
        lambda: _classifier_adapters_payload(context),
        context,
    )


def _client_text_payload(
    context: TenantContext | None = None,
) -> dict[str, JsonValue] | None:
    node = _yaml_node("server.proxy.clientText", None, context)
    if not isinstance(node, dict) or not node:
        return None
    return {
        "continuation_prefixes": _json_list_value(node.get("continuationPrefixes")),
        "summary_prefixes": _json_list_value(node.get("summaryPrefixes")),
        "injected_tags": _json_list_value(node.get("injectedTags")),
        "replace_defaults": _object_bool(node, "replaceDefaults"),
    }


def proxy_client_text_text(context: TenantContext | None = None) -> str:
    return _env_or_json_text(
        "MODEL_PROXY_CLIENT_TEXT", lambda: _client_text_payload(context), context
    )


def _output_filter_payload(
    context: TenantContext | None = None,
) -> dict[str, JsonValue] | None:
    node = _yaml_node("server.proxy.outputFilter", None, context)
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
                "max_bytes": _coerce_int(item.get("maxBytes", 0)),
                "drop_lines": _json_list_value(item.get("dropLines")),
                "keep_lines": _json_list_value(item.get("keepLines")),
            }
        )
    return {
        "enabled": bool(node.get("enabled", True)),
        "max_bytes": _coerce_int(node.get("maxBytes", 0)),
        "format_compress": bool(node.get("formatCompress", True)),
        "fold_repeated_lines": bool(node.get("foldRepeatedLines", False)),
        "bypass_tools": _json_list_value(node.get("bypassTools")),
        "shell_tools": _json_list_value(node.get("shellTools")),
        "rules": rules,
    }


def proxy_output_filter_text(context: TenantContext | None = None) -> str:
    return _env_or_json_text(
        "MODEL_PROXY_OUTPUT_FILTER", lambda: _output_filter_payload(context), context
    )


def proxy_tool_output_dedup(context: TenantContext | None = None) -> bool:
    raw = _env_nonempty("MODEL_PROXY_TOOL_OUTPUT_DEDUP", context)
    if raw is not None:
        return _flag(raw, True)
    return bool(yaml_value("server.proxy.toolOutputDedup", True, context=context))


def proxy_response_annotation_enabled(context: TenantContext | None = None) -> bool:
    raw = _env_nonempty("MODEL_PROXY_RESPONSE_NOTE", context)
    if raw is not None:
        return _flag(raw, True)
    return bool(
        yaml_value("server.proxy.responseAnnotationEnabled", True, context=context)
    )


def proxy_strict_routing(context: TenantContext | None = None) -> bool:
    raw = _env_nonempty("MODEL_PROXY_STRICT_ROUTING", context)
    if raw is not None:
        return _flag(raw, False)
    return bool(yaml_value("server.proxy.strictRouting", False, context=context))


def proxy_context_warn_tokens(context: TenantContext | None = None) -> int:
    raw = _env_nonempty("MODEL_PROXY_CONTEXT_WARN", context)
    if raw is not None:
        try:
            return max(0, int(raw.strip()))
        except ValueError:
            pass
    return max(
        0,
        _coerce_int(
            _yaml_node("server.proxy.contextWarnTokens", None, context), 300_000
        ),
    )


def proxy_cache_alert_enabled(context: TenantContext | None = None) -> bool:
    return bool(yaml_value("server.proxy.cacheAlert.enabled", True, context=context))


def proxy_cache_alert_threshold_pct(context: TenantContext | None = None) -> float:
    return clamp_float(
        _yaml_node("server.proxy.cacheAlert.thresholdPct", None, context),
        90.0,
        1.0,
        100.0,
    )


def proxy_cache_alert_min_requests(context: TenantContext | None = None) -> int:
    return clamp_int(
        _yaml_node("server.proxy.cacheAlert.minRequests", None, context), 20, 1, 100000
    )


def proxy_cache_alert_warmup_minutes(context: TenantContext | None = None) -> int:
    return clamp_int(
        _yaml_node("server.proxy.cacheAlert.warmupMinutes", None, context), 30, 0, 1440
    )


def proxy_cache_alert_cooldown_minutes(context: TenantContext | None = None) -> int:
    return clamp_int(
        _yaml_node("server.proxy.cacheAlert.cooldownMinutes", None, context),
        60,
        0,
        1440,
    )


def proxy_notify_macos_enabled(context: TenantContext | None = None) -> bool:
    return bool(yaml_value("server.proxy.notify.macos", True, context=context))


def archive_enabled(context: TenantContext | None = None) -> bool:
    return bool(yaml_value("archive.enabled", True, context=context))


def archive_retention_days(context: TenantContext | None = None) -> int:
    return clamp_int(_yaml_node("archive.retentionDays", None, context), 365, 1, 36500)


def archive_max_seconds(context: TenantContext | None = None) -> int:
    return clamp_int(_yaml_node("archive.maxSeconds", None, context), 120, 1, 3600)


def archive_max_rows(context: TenantContext | None = None) -> int:
    return clamp_int(_yaml_node("archive.maxRows", None, context), 20000, 1, 1000000)


def archive_max_bytes(context: TenantContext | None = None) -> int:
    return clamp_int(
        _yaml_node("archive.maxBytes", None, context), 50 * 1024 * 1024, 1024, 1024**3
    )


def proxy_pricing(context: TenantContext | None = None) -> dict[str, JsonValue]:
    """Per-model pricing rules as edited by the user (validated by the pricing engine)."""
    from agent_gateway.core.config_defaults import PROXY_PRICING_DEFAULTS

    node = _yaml_node("server.proxy.pricing", None, context)
    default_symbol = str(PROXY_PRICING_DEFAULTS["currencySymbol"])
    symbol: JsonValue = default_symbol
    models: list[JsonValue] = []
    if isinstance(node, dict):
        raw_symbol = node.get("currencySymbol")
        if raw_symbol is not None:
            symbol = raw_symbol if isinstance(raw_symbol, str) else ""
        raw_models = node.get("models")
        if isinstance(raw_models, list):
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                provider = item.get("provider", "")
                model = item.get("model", "")
                formula = item.get("formula", "")
                models.append(
                    {
                        "provider": provider if isinstance(provider, str) else "",
                        "model": model if isinstance(model, str) else "",
                        "formula": formula if isinstance(formula, str) else "",
                    }
                )
    return {"currency_symbol": symbol, "models": models}


def memory_protect_importance(context: TenantContext | None = None) -> int | None:
    """Importance at or above which contradiction checks skip a memory."""
    return _env_int_or_none("MEMORY_PROTECT_IMPORTANCE", positive=True, context=context)


def memory_max_content_chars(context: TenantContext | None = None) -> int | None:
    """Soft write limit for one fact; empty means no limit."""
    return _env_int_or_none("MEMORY_MAX_CONTENT_CHARS", context=context)


def memory_max_summaries(context: TenantContext | None = None) -> int | None:
    """Global cap on active consolidation summaries; empty or zero disables merging."""
    return _env_int_or_none("MEMORY_MAX_SUMMARIES", positive=True, context=context)


def memory_max_summaries_per_episode(
    context: TenantContext | None = None,
) -> int | None:
    """Per-episode cap on active consolidation summaries."""
    return _env_int_or_none(
        "MEMORY_MAX_SUMMARIES_PER_EPISODE", positive=True, context=context
    )


def gateway_user_id(context: TenantContext | None = None) -> str:
    """Tenant user namespace; empty means the host did not inject a user."""
    ctx = context if context is not None else TenantContext.default_local()
    return ctx.user_id


def _flag(raw: str, default: bool) -> bool:
    value = raw.strip().lower()
    if not value:
        return default
    return value not in ("0", "false", "off", "no")


def memory_neuron_enabled(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_NEURON_ENABLED", "", context=context), True)


def memory_neuron_build_enabled(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_NEURON_BUILD", "", context=context), True)


def memory_neuron_maintenance_enabled(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_NEURON_MAINTENANCE", "", context=context), True)


def memory_neuron_max_depth(context: TenantContext | None = None) -> int:
    return max(1, min(5, _int(get("MEMORY_NEURON_MAX_DEPTH", "", context=context), 3)))


def memory_neuron_beam(context: TenantContext | None = None) -> int:
    return max(1, min(20, _int(get("MEMORY_NEURON_BEAM", "", context=context), 5)))


def memory_neuron_activation_floor(context: TenantContext | None = None) -> float:
    raw = get("MEMORY_NEURON_ACTIVATION_FLOOR", "", context=context).strip()
    if not raw:
        return 0.15
    try:
        value = float(raw)
    except ValueError:
        return 0.15
    return max(0.0, min(1.0, value))


def memory_neuron_archive_days(context: TenantContext | None = None) -> int:
    """Retention for archived tiers; 0 or negative falls back to the default."""
    value = _int(get("MEMORY_NEURON_ARCHIVE_DAYS", "", context=context), 180)
    return value if value > 0 else 180


def memory_neuron_trash_days(context: TenantContext | None = None) -> int:
    """Retention for trashed tiers; 0 or negative falls back to the default."""
    value = _int(get("MEMORY_NEURON_TRASH_DAYS", "", context=context), 30)
    return value if value > 0 else 30


def memory_neuron_llm_pairs(context: TenantContext | None = None) -> int:
    return max(0, _int(get("MEMORY_NEURON_LLM_PAIRS", "", context=context), 100))


def memory_neuron_orphan_sweep(context: TenantContext | None = None) -> int:
    return max(0, _int(get("MEMORY_NEURON_ORPHAN_SWEEP", "", context=context), 200))


def memory_neuron_orphan_llm_pairs(context: TenantContext | None = None) -> int:
    return max(0, _int(get("MEMORY_NEURON_ORPHAN_LLM_PAIRS", "", context=context), 40))


def memory_neuron_eval_freeze(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_NEURON_EVAL_FREEZE", "", context=context), False)


def memory_brain_pair_mode(context: TenantContext | None = None) -> str:
    mode = get("MEMORY_BRAIN_PAIR_MODE", "", context=context).strip().lower()
    return mode if mode in {"v2", "v3"} else "v3"


def memory_brain_attractor(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_BRAIN_ATTRACTOR", "", context=context), True)


def memory_brain_forgetting(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_BRAIN_FORGETTING", "", context=context), True)


def memory_brain_buffer(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_BRAIN_BUFFER", "", context=context), True)


def memory_brain_replay(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_BRAIN_REPLAY", "", context=context), True)


def memory_brain_semantic(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_BRAIN_SEMANTIC", "", context=context), True)


def memory_brain_sparse_floor(context: TenantContext | None = None) -> float:
    raw = get("MEMORY_BRAIN_SPARSE_FLOOR", "", context=context).strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return max(0.0, min(1.0, value))


def memory_anchors_enabled(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_ANCHORS_ENABLED", "", context=context), True)


def memory_anchors_auto_promote(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_ANCHORS_AUTO_PROMOTE", "", context=context), True)


def memory_anchors_min_mentions(context: TenantContext | None = None) -> int:
    return max(1, _int(get("MEMORY_ANCHORS_MIN_MENTIONS", "", context=context), 3))


def memory_anchors_min_fact_degree(context: TenantContext | None = None) -> int:
    return max(0, _int(get("MEMORY_ANCHORS_MIN_FACT_DEGREE", "", context=context), 2))


def memory_anchors_min_importance(context: TenantContext | None = None) -> int:
    return max(
        1,
        min(
            10,
            _int(get("MEMORY_ANCHORS_MIN_IMPORTANCE", "", context=context), 7),
        ),
    )


def memory_anchors_auto_max(context: TenantContext | None = None) -> int:
    return max(1, _int(get("MEMORY_ANCHORS_AUTO_MAX", "", context=context), 200))


def memory_anchors_fuzzy_match(context: TenantContext | None = None) -> bool:
    return _flag(get("MEMORY_ANCHORS_FUZZY_MATCH", "", context=context), True)


def memory_anchors_fuzzy_floor(context: TenantContext | None = None) -> float:
    raw = get("MEMORY_ANCHORS_FUZZY_FLOOR", "", context=context).strip()
    if not raw:
        return 0.55
    try:
        value = float(raw)
    except ValueError:
        return 0.55
    return max(0.0, min(1.0, value))


def memory_anchors_recall_max_anchors(context: TenantContext | None = None) -> int:
    return max(
        1,
        min(
            20,
            _int(get("MEMORY_ANCHORS_RECALL_MAX_ANCHORS", "", context=context), 3),
        ),
    )


def memory_anchors_recall_max_related(context: TenantContext | None = None) -> int:
    return max(
        0,
        min(
            20,
            _int(get("MEMORY_ANCHORS_RECALL_MAX_RELATED", "", context=context), 3),
        ),
    )


def memory_anchors_recall_max_chars(context: TenantContext | None = None) -> int:
    return max(
        0, _int(get("MEMORY_ANCHORS_RECALL_MAX_CHARS", "", context=context), 2000)
    )


def memory_anchors_recall_max_facts(context: TenantContext | None = None) -> int:
    return max(
        1,
        min(
            20,
            _int(get("MEMORY_ANCHORS_RECALL_MAX_FACTS", "", context=context), 8),
        ),
    )


def memory_anchors_relevance(
    context: TenantContext | None = None,
) -> AnchorRelevanceConfig:
    """Anchor fact relevance weights, core-slot list and bounded limits."""
    defaults = AnchorRelevanceConfig()
    lexical = yaml_value(
        "memory.anchors.relevance.lexicalWeight",
        defaults.lexical_weight,
        context=context,
    )
    vector = yaml_value(
        "memory.anchors.relevance.vectorWeight",
        defaults.vector_weight,
        context=context,
    )
    profile = yaml_value(
        "memory.anchors.relevance.profileWeight",
        defaults.profile_weight,
        context=context,
    )
    core_boost = yaml_value(
        "memory.anchors.relevance.coreBoost",
        defaults.core_boost,
        context=context,
    )
    raw_slots = yaml_value(
        "memory.anchors.relevance.coreSlots",
        list(defaults.core_slots),
        context=context,
    )
    core_direct_limit = yaml_value(
        "memory.anchors.relevance.coreDirectLimit",
        defaults.core_direct_limit,
        context=context,
    )
    max_candidates = yaml_value(
        "memory.anchors.relevance.maxCandidates",
        defaults.max_candidates,
        context=context,
    )
    embed_batch = yaml_value(
        "memory.anchors.relevance.embedBatch",
        defaults.embed_batch,
        context=context,
    )
    sqlite_chunk = yaml_value(
        "memory.anchors.relevance.sqliteChunk",
        defaults.sqlite_chunk,
        context=context,
    )
    slots: list[str] = []
    for item in raw_slots if isinstance(raw_slots, list) else []:
        name = str(item).strip().lower()
        if name and name not in slots:
            slots.append(name)
    return AnchorRelevanceConfig(
        lexical_weight=max(0.0, float(lexical)),
        vector_weight=max(0.0, float(vector)),
        profile_weight=max(0.0, float(profile)),
        core_boost=max(0.0, float(core_boost)),
        core_slots=tuple(slots),
        core_direct_limit=max(0, int(core_direct_limit)),
        max_candidates=max(1, int(max_candidates)),
        embed_batch=max(1, int(embed_batch)),
        sqlite_chunk=max(1, int(sqlite_chunk)),
    )


def memory_projects(context: TenantContext | None = None) -> tuple[str, ...]:
    """Optional project names used to infer the project dimension from paths."""
    names: list[str] = []
    for value in _json_strings(get("MEMORY_PROJECTS", "", context=context)):
        name = value.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def memory_neuron_review_concurrency(context: TenantContext | None = None) -> int:
    """Parallel LLM review batches; 1 keeps the sequential behavior."""
    return max(
        1,
        min(
            32,
            _int(get("MEMORY_NEURON_REVIEW_CONCURRENCY", "", context=context), 1),
        ),
    )


def _weight(raw: str) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def rank_signal_weights(context: TenantContext | None = None) -> dict[str, float]:
    """Optional ranking signals; all zero means plain score ordering."""
    return {
        "recency": _weight(get("RANK_SIGNAL_RECENCY", "0", context=context)),
        "access": _weight(get("RANK_SIGNAL_ACCESS", "0", context=context)),
        "quality": _weight(get("RANK_SIGNAL_QUALITY", "0", context=context)),
    }


def _int(raw: str, default: int) -> int:
    try:
        return int(raw)
    except (ValueError, TypeError):
        return default


def log_max_size(
    default: int = 10 * 1024 * 1024, context: TenantContext | None = None
) -> int:
    """Log file size limit before rotation (`logging.maxSize`)."""
    value = _int(get("GATEWAY_LOG_MAX_SIZE", "", context=context), default)
    return value if value > 0 else default


def log_backup_count(default: int = 3, context: TenantContext | None = None) -> int:
    """Number of rotated log backups kept (`logging.backupCount`)."""
    value = _int(get("GATEWAY_LOG_BACKUP_COUNT", "", context=context), default)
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


def read_unsupported_hosts(context: TenantContext | None = None) -> tuple[str, ...]:
    """Hosts rejected by read_url with unsupported_site; empty disables the rule."""
    hosts: list[str] = []
    for value in _json_strings(get("READ_UNSUPPORTED_HOSTS", "", context=context)):
        host = value.strip().lower().split(":")[0]
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def auth_mode(context: TenantContext | None = None) -> str:
    """Authentication mode: `local` (loopback only) or `jwt`."""
    value = str(raw("server.auth.mode", "local", context=context) or "local").strip()
    return value if value in ("local", "jwt") else "local"


def _auth_jwt_text(
    path: str, default: str, context: TenantContext | None = None
) -> str:
    node = raw(path, default, context=context)
    return str(node or default).strip()


def jwt_issuer(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.issuer", "", context)


def jwt_audience(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.audience", "", context)


def jwt_jwks_url(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.jwksUrl", "", context)


def jwt_jwks_file(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.jwksFile", "", context)


def jwt_algorithms(context: TenantContext | None = None) -> tuple[str, ...]:
    node = raw("server.auth.jwt.algorithms", ["RS256", "ES256"], context=context)
    if isinstance(node, list):
        items = [str(item).strip() for item in node if str(item).strip()]
        if items:
            return tuple(items)
    return ("RS256", "ES256")


def jwt_clock_skew_seconds(context: TenantContext | None = None) -> int:
    value = coerce_int(raw("server.auth.jwt.clockSkewSeconds", 30, context=context), 30)
    return max(0, min(300, value))


def jwt_tenant_claim(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.tenantClaim", "tenant_id", context)


def jwt_user_claim(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.userClaim", "sub", context)


def jwt_scope_claim(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.scopeClaim", "scope_ids", context)


def jwt_agent_claim(context: TenantContext | None = None) -> str:
    return _auth_jwt_text("server.auth.jwt.agentClaim", "agent_id", context)


def jwt_jwks_ttl_seconds(context: TenantContext | None = None) -> float:
    value = cfg_float("server.auth.jwt.jwksTtlSeconds", 300.0, context=context)
    return max(1.0, min(86400.0, value))


def jwt_jwks_max_stale_seconds(context: TenantContext | None = None) -> float:
    value = cfg_float("server.auth.jwt.jwksMaxStaleSeconds", 900.0, context=context)
    return max(0.0, min(604800.0, value))


def jwt_jwks_min_refresh_seconds(context: TenantContext | None = None) -> float:
    value = cfg_float("server.auth.jwt.jwksMinRefreshSeconds", 60.0, context=context)
    return max(0.0, min(86400.0, value))


def jwt_jwks_fetch_timeout_seconds(context: TenantContext | None = None) -> float:
    value = cfg_float("server.auth.jwt.jwksFetchTimeoutSeconds", 3.0, context=context)
    return max(0.1, min(60.0, value))


def retrieval_mode(context: TenantContext | None = None) -> str:
    value = str(
        raw("retrieval.mode", "personal", context=context) or "personal"
    ).strip()
    return value if value in ("personal", "authorized", "global") else "personal"
