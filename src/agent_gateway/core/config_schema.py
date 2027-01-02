"""Static schema for every configuration key the gateway reads.

Keys are grouped by owner: `shared` (host-injected env plus gateway YAML
fallback), `host` (host-facing YAML sections) and `gateway` (internal tuning).
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, TypedDict

from agent_gateway.core.config import _YAML_FALLBACKS
from agent_gateway.core.db import OPEN_ATTEMPTS, DURABLE_BUSY_TIMEOUT_MS
from agent_gateway.core.config_defaults import (
    AnchorRelevanceConfig,
    CacheConfig,
    LlmConfig,
    ObserveConfig,
    QUALITY_ENABLED,
    QUALITY_PIPELINE,
    RETRIEVAL_DEFAULTS,
    RuleConfig,
    SEARCH_AD_FILTERS,
    SEARCH_ENGINE_DEFAULTS,
    SEARCH_ORDER_DEFAULTS,
    SEARCH_RUNTIME_DEFAULTS,
)
from agent_gateway.core.conventions import (
    CONFIG_FILE_ENV,
    CONFIG_FILE_NAME,
    CONTRACT_VERSION,
    DEFAULT_EDGE_PORT,
    DEFAULT_PROXY_PORT,
)
from agent_gateway.core.models import DEFAULT_MODEL_ID

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]

OWNER_GATEWAY = "gateway"
OWNER_HOST = "host"
OWNER_SHARED = "shared"
OWNERS: dict[str, dict[str, Any]] = {
    OWNER_GATEWAY: {
        "description": "gateway internal tuning; host does not configure it",
        "writable_by": [OWNER_GATEWAY],
    },
    OWNER_HOST: {
        "description": "host-facing config section; gateway reads it",
        "writable_by": [OWNER_HOST],
    },
    OWNER_SHARED: {
        "description": "host injects env or YAML and gateway also reads it",
        "writable_by": [OWNER_HOST, OWNER_GATEWAY],
    },
}

_YAML_BY_PATH: dict[str, tuple[str, str]] = {
    path: (env, kind) for env, (path, kind) in _YAML_FALLBACKS.items()
}

_SHARED_DESCRIPTION = "env-mapped configuration with YAML fallback"


class ConfigKeySpec(TypedDict):
    path: str
    type: str
    default: Any
    env: str | None
    env_serialization: str | None
    yaml_fallback: bool
    owner: str
    writable_by: list[str]
    shared: bool
    enum: list[Any] | None
    nullable: bool
    constraints: dict[str, Any]
    description: str


def _owner_for(path: str) -> str:
    if path in _YAML_BY_PATH:
        return OWNER_SHARED
    if path.startswith(("server.", "graph.", "read.")):
        return OWNER_HOST
    if path.startswith("memory.embedder.") or path == "memory.qdrantPath":
        return OWNER_HOST
    return OWNER_GATEWAY


def _key(
    path: str,
    default: Any,
    *,
    type_: str,
    owner: str | None = None,
    env: str | None = None,
    env_serialization: str | None = None,
    enum: list[Any] | None = None,
    nullable: bool = False,
    constraints: dict[str, Any] | None = None,
    description: str = "",
) -> ConfigKeySpec:
    resolved_owner = owner or _owner_for(path)
    fallback = _YAML_BY_PATH.get(path)
    yaml_fallback = fallback is not None
    if fallback is not None:
        env = env or fallback[0]
        env_serialization = env_serialization or fallback[1]
    if env is not None and env_serialization is None:
        env_serialization = "text"
    if resolved_owner == OWNER_SHARED and not description:
        description = _SHARED_DESCRIPTION
    return {
        "path": path,
        "type": type_,
        "default": default,
        "env": env,
        "env_serialization": env_serialization,
        "yaml_fallback": yaml_fallback,
        "owner": resolved_owner,
        "writable_by": list(OWNERS[resolved_owner]["writable_by"]),
        "shared": resolved_owner == OWNER_SHARED,
        "enum": enum,
        "nullable": nullable,
        "constraints": constraints or {},
        "description": description,
    }


def _build_keys() -> dict[str, ConfigKeySpec]:
    keys: dict[str, ConfigKeySpec] = {}

    def add(entry: ConfigKeySpec) -> None:
        path = entry["path"]
        if path in keys:
            raise ValueError(f"duplicate config schema key: {path}")
        keys[path] = entry

    add(
        _key(
            "llm.timeout",
            120.0,
            type_="number",
            constraints={"positive": True},
            description="positive seconds; missing or <= 0 uses 120",
        )
    )
    add(_key("language", "", type_="string"))
    add(_key("llm.model", "", type_="string"))
    add(
        _key(
            "storage.backend.driver",
            "local",
            type_="string",
            enum=["local", "enterprise"],
            description="storage backend selected by explicit configuration",
        )
    )
    add(_key("storage.backend.pgDsn", "", type_="string"))
    add(_key("storage.backend.bucket", "", type_="string"))
    add(_key("storage.backend.s3Endpoint", "", type_="string"))
    add(_key("storage.backend.s3Region", "", type_="string"))
    add(_key("storage.backend.s3AccessKey", "", type_="string"))
    add(_key("storage.backend.s3SecretKey", "", type_="string"))
    add(
        _key(
            "notes.dir",
            "",
            type_="string",
            description="empty derives from GATEWAY_HOME/notes",
        )
    )
    add(
        _key(
            "notes.excludeTags",
            [],
            type_="array",
            constraints={
                "items": {"type": "string"},
                "accepts": ["array<string>", "csv_string"],
                "env_csv": "comma-separated tag list",
            },
            description=(
                "host writes string array; env SUMMARY_EXCLUDE_TAGS is csv; "
                "gateway accepts array or string"
            ),
        )
    )
    add(
        _key(
            "logging.maxSize",
            10 * 1024 * 1024,
            type_="integer",
            constraints={"min": 1},
        )
    )
    add(
        _key(
            "logging.backupCount",
            3,
            type_="integer",
            constraints={"min": 1},
        )
    )

    def int_key(
        path: str,
        default: int | None,
        *,
        low: int | None = None,
        high: int | None = None,
        nullable: bool = False,
        owner: str | None = None,
        env: str | None = None,
        constraints: dict[str, Any] | None = None,
        description: str = "",
    ) -> None:
        merged = dict(constraints or {})
        if low is not None:
            merged["min"] = low
        if high is not None:
            merged["max"] = high
        add(
            _key(
                path,
                default,
                type_="integer",
                nullable=nullable,
                owner=owner,
                env=env,
                constraints=merged or None,
                description=description,
            )
        )

    def float_key(
        path: str,
        default: float,
        *,
        low: float | None = None,
        high: float | None = None,
        owner: str | None = None,
        env: str | None = None,
        constraints: dict[str, Any] | None = None,
        description: str = "",
    ) -> None:
        merged = dict(constraints or {})
        if low is not None:
            merged["min"] = low
        if high is not None:
            merged["max"] = high
        add(
            _key(
                path,
                default,
                type_="number",
                owner=owner,
                env=env,
                constraints=merged or None,
                description=description,
            )
        )

    def bool_key(
        path: str,
        default: bool,
        *,
        owner: str | None = None,
        env: str | None = None,
        description: str = "",
    ) -> None:
        add(
            _key(
                path,
                default,
                type_="boolean",
                owner=owner,
                env=env,
                description=description,
            )
        )

    def str_key(
        path: str,
        default: str,
        *,
        owner: str | None = None,
        env: str | None = None,
        enum: list[str] | None = None,
        nullable: bool = False,
        description: str = "",
    ) -> None:
        add(
            _key(
                path,
                default,
                type_="string",
                owner=owner,
                env=env,
                enum=enum,
                nullable=nullable,
                description=description,
            )
        )

    def list_key(
        path: str,
        default: list[Any],
        *,
        owner: str | None = None,
        env: str | None = None,
        env_serialization: str | None = None,
        constraints: dict[str, Any] | None = None,
        description: str = "",
    ) -> None:
        add(
            _key(
                path,
                default,
                type_="array",
                owner=owner,
                env=env,
                env_serialization=env_serialization,
                constraints=constraints,
                description=description,
            )
        )

    def obj_key(
        path: str,
        default: dict[str, Any],
        *,
        owner: str | None = None,
        env: str | None = None,
        env_serialization: str | None = None,
        constraints: dict[str, Any] | None = None,
    ) -> None:
        add(
            _key(
                path,
                default,
                type_="object",
                owner=owner,
                env=env,
                env_serialization=env_serialization,
                constraints=constraints,
            )
        )

    int_key(
        "sqlite.busyTimeoutMs",
        DURABLE_BUSY_TIMEOUT_MS,
        low=1,
        high=60000,
        description="SQLite busy timeout in milliseconds",
    )
    int_key(
        "sqlite.openAttempts",
        OPEN_ATTEMPTS,
        low=1,
        high=20,
        description="SQLite connection open retry attempts",
    )
    list_key("memory.projects", [], env="MEMORY_PROJECTS")
    list_key("read.unsupportedHosts", [], env="READ_UNSUPPORTED_HOSTS")

    int_key(
        "memory.protectImportance",
        None,
        low=0,
        nullable=True,
        constraints={"zero_disables": True},
    )
    int_key("memory.maxContentChars", None, low=0, nullable=True)
    int_key("memory.maxSummaries", None, low=0, nullable=True)
    int_key("memory.maxSummariesPerEpisode", None, low=0, nullable=True)

    bool_key("memory.neuron.enabled", True)
    bool_key("memory.neuron.build", True)
    bool_key("memory.neuron.maintenance", True)
    int_key("memory.neuron.maxDepth", 3, low=1, high=5)
    int_key("memory.neuron.beam", 5, low=1, high=20)
    float_key("memory.neuron.activationFloor", 0.15, low=0.0, high=1.0)
    int_key("memory.neuron.archiveDays", 180, low=1)
    int_key("memory.neuron.trashDays", 30, low=1)
    int_key("memory.neuron.llmPairs", 100, low=0)
    int_key("memory.neuron.orphanSweep", 200, low=0)
    int_key("memory.neuron.orphanLlmPairs", 40, low=0)
    int_key("memory.neuron.reviewConcurrency", 1, low=1, high=32)
    bool_key(
        "memory.neuron.evalFreeze",
        False,
        env="MEMORY_NEURON_EVAL_FREEZE",
    )

    str_key(
        "memory.brain.pairMode",
        "v3",
        enum=["v2", "v3"],
    )
    float_key("memory.brain.sparseFloor", 0.0, low=0.0, high=1.0)
    bool_key("memory.brain.attractor", True)
    bool_key("memory.brain.forgetting", True)
    bool_key("memory.brain.buffer", True)
    bool_key("memory.brain.replay", True)
    bool_key("memory.brain.semantic", True)

    bool_key("memory.anchors.enabled", True)
    bool_key("memory.anchors.autoPromote", True)
    int_key("memory.anchors.minMentions", 3, low=1)
    int_key("memory.anchors.minFactDegree", 2, low=0)
    int_key("memory.anchors.minImportance", 7, low=1, high=10)
    int_key("memory.anchors.autoMax", 200, low=1)
    bool_key("memory.anchors.fuzzyMatch", True)
    float_key("memory.anchors.fuzzyFloor", 0.55, low=0.0, high=1.0)
    int_key("memory.anchors.recall.maxAnchors", 3, low=1, high=20)
    int_key("memory.anchors.recall.maxRelated", 3, low=0, high=20)
    int_key("memory.anchors.recall.maxChars", 2000, low=0)
    int_key("memory.anchors.recall.maxFacts", 8, low=1, high=20)
    int_key(
        "memory.anchors.aliasScanLimit",
        2000,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.anchors.fuzzyCandidateLimit",
        200,
        low=1,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.anchors.score.mentionsWeight",
        1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.anchors.score.degreeWeight",
        0.5,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.anchors.score.importanceWeight",
        0.1,
        owner=OWNER_GATEWAY,
    )
    relevance = AnchorRelevanceConfig()
    float_key(
        "memory.anchors.relevance.lexicalWeight",
        relevance.lexical_weight,
        low=0.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.anchors.relevance.vectorWeight",
        relevance.vector_weight,
        low=0.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.anchors.relevance.profileWeight",
        relevance.profile_weight,
        low=0.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.anchors.relevance.coreBoost",
        relevance.core_boost,
        low=0.0,
        owner=OWNER_GATEWAY,
    )
    list_key(
        "memory.anchors.relevance.coreSlots",
        list(relevance.core_slots),
        owner=OWNER_GATEWAY,
        constraints={"items": {"type": "string"}},
    )
    int_key(
        "memory.anchors.relevance.coreDirectLimit",
        relevance.core_direct_limit,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.anchors.relevance.maxCandidates",
        relevance.max_candidates,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.anchors.relevance.embedBatch",
        relevance.embed_batch,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.anchors.relevance.sqliteChunk",
        relevance.sqlite_chunk,
        low=1,
        owner=OWNER_GATEWAY,
    )

    float_key("memory.rankSignal.recency", 0.0, owner=OWNER_SHARED)
    float_key("memory.rankSignal.access", 0.0, owner=OWNER_SHARED)
    float_key("memory.rankSignal.quality", 0.0, owner=OWNER_SHARED)

    quality_llm = LlmConfig()
    quality_rules = RuleConfig()
    quality_cache = CacheConfig()
    quality_observe = ObserveConfig()
    bool_key("quality.enabled", QUALITY_ENABLED)
    list_key(
        "quality.pipeline",
        list(QUALITY_PIPELINE),
        env="QUALITY_PIPELINE",
        env_serialization="csv",
        constraints={"items": {"enum": ["rules", "llm"]}},
    )
    obj_key("quality.profiles", {})
    str_key(
        "quality.dbPath",
        "",
        description="empty derives from GATEWAY_CACHE/quality.sqlite",
    )
    float_key("quality.llm.timeout", quality_llm.timeout, low=5.0, high=180.0)
    int_key("quality.llm.maxTokens", quality_llm.max_tokens, low=128, high=2048)
    int_key("quality.llm.concurrency", quality_llm.concurrency, low=1, high=16)
    int_key("quality.llm.maxAttempts", quality_llm.max_attempts, low=1, high=5)
    int_key(
        "quality.llm.circuitThreshold",
        quality_llm.circuit_threshold,
        low=1,
        high=100,
    )
    float_key(
        "quality.llm.circuitCooldown",
        quality_llm.circuit_cooldown,
        low=1.0,
        high=600.0,
    )
    int_key("quality.rules.minChars", quality_rules.min_chars, low=0, high=10000)
    int_key(
        "quality.rules.minProseChars",
        quality_rules.min_prose_chars,
        low=0,
        high=100000,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.minProseRatio",
        quality_rules.min_prose_ratio,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.referenceRatio",
        quality_rules.reference_ratio,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.referenceProseCeiling",
        quality_rules.reference_prose_ceiling,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.nonArticleCap",
        quality_rules.non_article_cap,
        low=0.0,
        high=100.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.gateDeficientCap",
        quality_rules.gate_deficient_cap,
        low=0.0,
        high=100.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.linkHeavyRatio",
        quality_rules.link_heavy_ratio,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "quality.rules.lowVarietyMinLines",
        quality_rules.low_variety_min_lines,
        low=1,
        high=1000,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "quality.rules.lowVarietyRatio",
        quality_rules.low_variety_ratio,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    bool_key("quality.cache.enabled", quality_cache.enabled)
    int_key("quality.cache.ttlDays", quality_cache.ttl_days, low=1, high=365)
    int_key(
        "quality.cache.maxEntries",
        quality_cache.max_entries,
        low=100,
        high=1000000,
    )
    int_key(
        "quality.observe.statsRetentionDays",
        quality_observe.stats_retention_days,
        low=1,
        high=365,
    )

    float_key("memory.summary.llmTemperature", 0.1, owner=OWNER_GATEWAY)
    int_key("memory.hotInit.maxRetries", 3, low=0, owner=OWNER_GATEWAY)
    float_key("memory.hotInit.retryBase", 0.5, low=0.0, owner=OWNER_GATEWAY)
    float_key("memory.hotInit.retryMax", 8.0, low=0.0, owner=OWNER_GATEWAY)
    int_key(
        "memory.hotInit.runtimeCooldownSeconds",
        60,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.hotInit.maxRuntimeFailures",
        5,
        low=0,
        owner=OWNER_GATEWAY,
    )
    float_key("memory.heat.defaultScore", 1.0, owner=OWNER_GATEWAY)
    float_key("memory.heat.increment", 0.1, owner=OWNER_GATEWAY)
    float_key("memory.heat.max", 1.0, owner=OWNER_GATEWAY)
    float_key("memory.heat.decayPerDay", 0.01, owner=OWNER_GATEWAY)
    int_key("memory.dedupe.topK", 3, low=1, owner=OWNER_GATEWAY)
    float_key(
        "memory.dedupe.exactSimilarity",
        0.97,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.dedupe.noticeSimilarity",
        0.90,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.episode.inheritSimilarity",
        0.65,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.episode.expandTopN", 3, low=0, owner=OWNER_GATEWAY)
    int_key(
        "memory.episode.expandPerGroup",
        3,
        low=0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.episode.expandDecay",
        0.98,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.episode.maxGroupSize",
        8,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.episode.coldLookupLimit",
        200,
        low=1,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.episode.coldMinSimilarity",
        0.45,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.archive.days", 90, low=0, owner=OWNER_GATEWAY)
    int_key(
        "memory.archive.intervalHours",
        24,
        low=0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.contradiction.similarityMin",
        0.4,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.contradiction.similarityMax",
        0.75,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.contradiction.topK",
        5,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consistency.candidateMax",
        50,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consistency.batchSize",
        20,
        low=1,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.consistency.minConfidence",
        0.8,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.consistency.batchTimeoutSeconds",
        60.0,
        low=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.consistency.totalBudgetSeconds",
        120.0,
        low=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consistency.maxConcurrentTasks",
        2,
        low=1,
        high=16,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consistency.queueMaxSize",
        1000,
        low=1,
        owner=OWNER_GATEWAY,
    )

    for path, default in (
        ("memory.strength.halfLifeDays", 30.0),
        ("memory.strength.synapseHalfLifeDays", 90.0),
        ("memory.strength.accessReinforce", 0.15),
        ("memory.strength.pathReinforce", 0.10),
        ("memory.strength.coactivateReinforce", 0.20),
        ("memory.strength.unbindWeight", 0.15),
        ("memory.strength.coactivateInitialFactor", 0.3),
        ("memory.strength.ltdDelta", 0.05),
        ("memory.strength.stabilityFloor", 1.0),
        ("memory.strength.stabilityFallback", 30.0),
        ("memory.forgetting.decayBase", 0.9),
        ("memory.forgetting.gain", 0.8),
        ("memory.forgetting.minStability", 1.0),
        ("memory.forgetting.maxStability", 3650.0),
        ("memory.forgetting.defaultStability", 30.0),
        ("memory.forgetting.defaultDifficulty", 5.0),
        ("memory.forgetting.initialBase", 3.0),
        ("memory.forgetting.initialSpan", 12.0),
    ):
        float_key(path, default, owner=OWNER_GATEWAY)
    int_key("memory.strength.unbindDays", 60, low=0, owner=OWNER_GATEWAY)

    int_key("memory.buffer.ttlMinutes", 30, low=0, owner=OWNER_GATEWAY)
    float_key(
        "memory.buffer.decayPer5Min",
        0.9,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.buffer.maxRows", 200, low=0, owner=OWNER_GATEWAY)
    float_key(
        "memory.buffer.keep",
        0.01,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.buffer.writebackLockTimeoutSeconds",
        2.0,
        low=0.1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consolidate.relationPairSample",
        200,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consolidate.contradictionJudgeBudget",
        20,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consolidate.contradictionConcurrency",
        3,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.consolidate.loadBatch", 200, low=1, owner=OWNER_GATEWAY)
    int_key(
        "memory.consolidate.nodeScanLimit",
        5000,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consolidate.clusterSizeCap",
        5,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consolidate.compressMinMembers",
        2,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.consolidate.summaryLevelMax",
        3,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.entityMerge.maxEvidence",
        50,
        low=1,
        owner=OWNER_GATEWAY,
    )
    str_key(
        "memory.entityMerge.similarityMode",
        "containment",
        enum=["containment", "jaccard", "dice"],
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.entityMerge.prefixChars",
        2,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.entityMerge.candidateScanLimit",
        500,
        low=1,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.entityMerge.candidateFloor",
        0.5,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.entityMerge.maxCandidates",
        3,
        low=1,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.entityMerge.autoConfidence",
        0.8,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.lifecycle.activeMinStrength",
        0.45,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.lifecycle.warmMinStrength",
        0.20,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.lifecycle.weakIdleDays", 30, low=0, owner=OWNER_GATEWAY)
    int_key(
        "memory.lifecycle.weakImportanceMax",
        3,
        low=1,
        high=10,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.lifecycle.archiveIdleDays",
        90,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.network.pageSize", 2000, low=1, owner=OWNER_GATEWAY)
    int_key("memory.network.llmPairs", 200, low=0, owner=OWNER_GATEWAY)
    int_key("memory.network.llmBatch", 10, low=1, owner=OWNER_GATEWAY)
    int_key("memory.network.llmMaxCalls", 20, low=0, owner=OWNER_GATEWAY)
    int_key(
        "memory.network.maxSynapseDegree",
        20,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.network.promptPairChars",
        120000,
        low=1,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.network.bridgeMaxMain",
        4000,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.network.vectorChunk", 500, low=1, owner=OWNER_GATEWAY)
    int_key("memory.replay.defaultCalls", 40, low=0, owner=OWNER_GATEWAY)
    float_key(
        "memory.replay.defaultSeconds",
        1200.0,
        low=0.0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.replay.width", 5, low=1, owner=OWNER_GATEWAY)
    int_key("memory.replay.hops", 4, low=1, owner=OWNER_GATEWAY)
    float_key(
        "memory.replay.reinforceDelta",
        0.05,
        low=0.0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.replay.seedScanLimit",
        500,
        low=1,
        owner=OWNER_GATEWAY,
    )
    float_key("memory.replay.inferWeight", 0.35, low=0.0, owner=OWNER_GATEWAY)
    float_key(
        "memory.replay.inferAcceptWeight",
        0.6,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.replay.inferDays", 14, low=0, owner=OWNER_GATEWAY)
    int_key(
        "memory.retention.accessCountCap",
        10,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key(
        "memory.retention.recencyWindowDays",
        365,
        low=0,
        owner=OWNER_GATEWAY,
    )
    int_key("memory.retention.highDays", 365, low=0, owner=OWNER_GATEWAY)
    int_key("memory.backup.retentionDays", 5, low=0, owner=OWNER_GATEWAY)
    int_key("memory.retention.midDays", 180, low=0, owner=OWNER_GATEWAY)
    int_key("memory.retention.lowMinDays", 30, low=0, owner=OWNER_GATEWAY)
    int_key("memory.retention.lowMaxDays", 90, low=0, owner=OWNER_GATEWAY)
    float_key(
        "memory.retention.highQuality",
        0.7,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    float_key(
        "memory.retention.midQuality",
        0.5,
        low=0.0,
        high=1.0,
        owner=OWNER_GATEWAY,
    )
    add(
        _key(
            "memory.scopes",
            [],
            type_="array",
            owner=OWNER_GATEWAY,
            description="Configurable rule consolidation scope levels",
        )
    )

    for path, default, typ, constraints in (
        ("summary.memoryDays", 3, "integer", {"min": 0}),
        ("summary.memoryLimit", 200, "integer", {"min": 0}),
        ("summary.minContentLen", 150, "integer", {"min": 0}),
        ("summary.gitTimeout", 30, "integer", {"min": 0}),
        (
            "summary.aggregateBatchThreshold",
            60,
            "integer",
            {"min": 1},
        ),
        ("summary.aggregateBatchSize", 60, "integer", {"min": 1}),
        ("summary.aggregateLlmTemperature", 0.2, "number", {}),
        ("summary.aggregateMaxRounds", 3, "integer", {"min": 1}),
        ("summary.keywordMaxTokens", 8192, "integer", {"min": 1}),
        ("summary.judgeMaxTokens", 8192, "integer", {"min": 1}),
        ("summary.genMaxTokens", 16384, "integer", {"min": 1}),
        ("summary.searchLimit", 5, "integer", {"min": 0}),
        ("summary.searchMinTokenLen", 2, "integer", {"min": 1}),
        ("summary.keywordCount", 8, "integer", {"min": 1}),
        ("summary.mergeLookbackChars", 8000, "integer", {"min": 0}),
        ("summary.factsMaxChars", 20000, "integer", {"min": 0}),
        ("summary.ruleSummaryMaxChars", 2000, "integer", {"min": 0}),
        ("summary.dupSimThreshold", 0.7, "number", {"min": 0.0, "max": 1.0}),
        ("summary.topicJaccard", 0.05, "number", {"min": 0.0, "max": 1.0}),
        ("summary.fragmentLineMin", 10, "integer", {"min": 0}),
        ("summary.memoryQuality.minLen", 15, "integer", {"min": 0}),
        ("summary.memoryQuality.residualMin", 12, "integer", {"min": 0}),
        ("summary.memoryQuality.halfMax", 60, "integer", {"min": 0}),
        ("summary.memoryQuality.cnShortMax", 50, "integer", {"min": 0}),
        ("summary.memoryQuality.reviewVotes", 3, "integer", {"min": 1}),
        ("summary.memoryQuality.llmThreads", 4, "integer", {"min": 1}),
    ):
        add(
            _key(
                path,
                default,
                type_=typ,
                owner=OWNER_GATEWAY,
                constraints=constraints or None,
            )
        )

    list_key("read.urlRewrites", [], owner=OWNER_HOST)
    int_key("read.minChars", 200, low=0, owner=OWNER_HOST)

    str_key(
        "graph.stateDir",
        "",
        owner=OWNER_HOST,
        env="GATEWAY_PROJECT_DIR",
    )
    list_key(
        "graph.languages",
        [],
        owner=OWNER_HOST,
        constraints={
            "items": {
                "enum": [
                    "python",
                    "swift",
                    "javascript",
                    "typescript",
                    "java",
                    "kotlin",
                    "vue",
                    "objc",
                ]
            }
        },
    )

    bool_key("server.mcp.enabled", False, owner=OWNER_HOST)
    int_key(
        "server.mcp.port",
        DEFAULT_EDGE_PORT,
        low=1,
        high=65535,
        owner=OWNER_HOST,
    )
    str_key("server.mcp.bind", "127.0.0.1", owner=OWNER_HOST)
    obj_key("server.mcp.synonyms", {}, owner=OWNER_SHARED)
    obj_key("server.mcp.toolDefaults", {}, owner=OWNER_SHARED)

    bool_key("server.proxy.enabled", False, owner=OWNER_HOST)
    int_key(
        "server.proxy.port",
        DEFAULT_PROXY_PORT,
        low=1,
        high=65535,
        owner=OWNER_HOST,
    )
    str_key("server.proxy.classifierModel", "", owner=OWNER_SHARED)
    list_key(
        "server.proxy.providers",
        [],
        owner=OWNER_SHARED,
        constraints={
            "items": {
                "type": "object",
                "fields": {
                    "name": "string",
                    "url": "string",
                    "apiFormat": "string",
                    "apiKey": "string",
                    "aliases": "object",
                    "models": "array",
                },
            }
        },
    )
    list_key(
        "server.proxy.classifierAdapters",
        [],
        owner=OWNER_SHARED,
        env="MODEL_PROXY_CLASSIFIER_ADAPTERS",
        env_serialization="json",
        constraints={
            "items": {
                "type": "object",
                "fields": {
                    "id": "string",
                    "name": "string",
                    "builtin": "boolean",
                    "enabled": "boolean",
                    "apiFormat": "string",
                    "clients": "array",
                    "request": "object",
                    "extract": "object",
                    "response": "object",
                    "rewriteInstruction": "string",
                },
            }
        },
    )
    obj_key(
        "server.proxy.clientText",
        {},
        owner=OWNER_SHARED,
        constraints={
            "fields": {
                "continuationPrefixes": "array",
                "summaryPrefixes": "array",
                "injectedTags": "array",
                "replaceDefaults": "boolean",
            }
        },
    )
    obj_key(
        "server.proxy.outputFilter",
        {},
        owner=OWNER_SHARED,
        constraints={
            "fields": {
                "enabled": "boolean",
                "maxBytes": "integer",
                "formatCompress": "boolean",
                "foldRepeatedLines": "boolean",
                "bypassTools": "array",
                "shellTools": "array",
                "rules": "array",
            }
        },
    )
    bool_key("server.proxy.toolOutputDedup", True, owner=OWNER_SHARED)
    bool_key(
        "server.proxy.responseAnnotationEnabled",
        True,
        owner=OWNER_SHARED,
    )
    bool_key("server.proxy.strictRouting", False, owner=OWNER_SHARED)
    int_key(
        "server.proxy.contextWarnTokens",
        300000,
        low=0,
        owner=OWNER_SHARED,
    )
    bool_key("server.proxy.cacheAlert.enabled", True, owner=OWNER_SHARED)
    float_key(
        "server.proxy.cacheAlert.thresholdPct",
        90.0,
        low=1.0,
        high=100.0,
        owner=OWNER_SHARED,
    )
    int_key("server.proxy.cacheAlert.minRequests", 20, low=1, owner=OWNER_SHARED)
    int_key("server.proxy.cacheAlert.warmupMinutes", 30, low=0, owner=OWNER_SHARED)
    int_key("server.proxy.cacheAlert.cooldownMinutes", 60, low=0, owner=OWNER_SHARED)
    bool_key("server.proxy.notify.macos", True, owner=OWNER_SHARED)
    bool_key("archive.enabled", True, owner=OWNER_SHARED)
    int_key("archive.retentionDays", 365, low=1, owner=OWNER_SHARED)
    int_key("archive.maxSeconds", 120, low=1, owner=OWNER_SHARED)
    int_key("archive.maxRows", 20000, low=1, owner=OWNER_SHARED)
    int_key("archive.maxBytes", 50 * 1024 * 1024, low=1024, owner=OWNER_SHARED)
    obj_key(
        "server.proxy.pricing",
        {},
        owner=OWNER_HOST,
        constraints={
            "fields": {
                "currencySymbol": "string",
                "models": "array",
            }
        },
    )

    bool_key("server.mesh.enabled", True, owner=OWNER_HOST)
    str_key("server.mesh.gatewayId", "", owner=OWNER_HOST)
    str_key("server.mesh.dataDir", "", owner=OWNER_HOST)
    str_key("server.mesh.token", "", owner=OWNER_HOST)
    int_key(
        "server.mesh.heartbeatTtlSeconds",
        120,
        low=1,
        owner=OWNER_HOST,
    )
    list_key("server.mesh.peers", [], owner=OWNER_HOST)
    str_key("server.mesh.advertiseUrl", "", owner=OWNER_HOST)

    str_key(
        "memory.qdrantPath",
        "<GATEWAY_HOME>/data/qdrant",
        owner=OWNER_SHARED,
        description="empty derives <GATEWAY_HOME>/data/qdrant; env QDRANT_PATH overrides",
    )
    str_key(
        "memory.qdrantUrl",
        "",
        owner=OWNER_SHARED,
        description="Qdrant service URL; empty uses local path, env QDRANT_URL overrides",
    )
    str_key(
        "memory.qdrantApiKey",
        "",
        owner=OWNER_SHARED,
        description="Qdrant service API key; env QDRANT_API_KEY overrides",
    )
    str_key(
        "memory.embedder.cacheDir",
        "<GATEWAY_CACHE>/fastembed",
        owner=OWNER_SHARED,
        description="empty derives <GATEWAY_CACHE>/fastembed; env FASTEMBED_CACHE_PATH overrides",
    )
    str_key(
        "memory.embedder.model",
        DEFAULT_MODEL_ID,
        owner=OWNER_SHARED,
        description="empty uses built-in default; env EMBEDDER_MODEL overrides",
    )
    int_key(
        "memory.embedder.idleUnloadSeconds",
        0,
        low=0,
        owner=OWNER_SHARED,
        description="0 keeps the embedder resident; env EMBEDDER_IDLE_UNLOAD_SECONDS overrides",
    )

    _add_retrieval_keys(keys)
    _add_search_keys(keys)

    add(
        _key(
            "projects",
            [],
            type_="array",
            owner=OWNER_GATEWAY,
            description="Registered project entries for this tenant",
        )
    )
    add(
        _key(
            "server.auth.mode",
            "local",
            type_="string",
            owner=OWNER_GATEWAY,
            enum=["local", "jwt"],
        )
    )
    add(
        _key(
            "server.auth.jwt.issuer",
            "",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "server.auth.jwt.audience",
            "",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "server.auth.jwt.jwksUrl",
            "",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "server.auth.jwt.jwksFile",
            "",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "server.auth.jwt.algorithms",
            ["RS256", "ES256"],
            type_="array",
            owner=OWNER_GATEWAY,
            constraints={"items": {"type": "string"}},
        )
    )
    for jwks_key, jwks_default in (
        ("jwksTtlSeconds", 300),
        ("jwksMaxStaleSeconds", 900),
        ("jwksMinRefreshSeconds", 60),
        ("jwksFetchTimeoutSeconds", 3),
    ):
        add(
            _key(
                f"server.auth.jwt.{jwks_key}",
                jwks_default,
                type_="integer",
                owner=OWNER_GATEWAY,
                constraints={"min": 0},
            )
        )
    add(
        _key(
            "server.auth.jwt.clockSkewSeconds",
            30,
            type_="integer",
            owner=OWNER_GATEWAY,
            constraints={"min": 0, "max": 300},
        )
    )
    add(
        _key(
            "server.auth.jwt.tenantClaim",
            "tenant_id",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(_key("server.auth.jwt.userClaim", "sub", type_="string", owner=OWNER_GATEWAY))
    add(
        _key(
            "server.auth.jwt.scopeClaim",
            "scope_ids",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "server.auth.jwt.agentClaim",
            "agent_id",
            type_="string",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "server.auth.members",
            {},
            type_="object",
            owner=OWNER_GATEWAY,
        )
    )
    add(
        _key(
            "retrieval.mode",
            "personal",
            type_="string",
            owner=OWNER_GATEWAY,
            enum=["personal", "authorized", "global"],
        )
    )
    return keys


def _add_retrieval_keys(keys: dict[str, ConfigKeySpec]) -> None:
    defaults = RETRIEVAL_DEFAULTS
    keys["retrieval"] = _key(
        "retrieval",
        {},
        type_="object",
        owner=OWNER_GATEWAY,
    )
    for relative, value in defaults.items():
        path = f"retrieval.{relative}"
        if isinstance(value, bool):
            type_ = "boolean"
        elif isinstance(value, int):
            type_ = "integer"
        elif isinstance(value, float):
            type_ = "number"
        elif isinstance(value, list):
            type_ = "array"
        elif isinstance(value, dict):
            type_ = "object"
        else:
            type_ = "string"
        keys[path] = _key(path, value, type_=type_, owner=OWNER_GATEWAY)
    keys["retrieval.graphIndex.rebuildSeconds"] = _key(
        "retrieval.graphIndex.rebuildSeconds",
        defaults["graphIndex.rebuildSeconds"],
        type_="number",
        owner=OWNER_GATEWAY,
        constraints={"min": 1.0},
    )


def _add_search_keys(keys: dict[str, ConfigKeySpec]) -> None:
    engines = SEARCH_ENGINE_DEFAULTS
    order = SEARCH_ORDER_DEFAULTS
    runtime = SEARCH_RUNTIME_DEFAULTS
    engine_defaults = {
        name: {
            "enabled": True,
            **spec,
        }
        for name, spec in engines.items()
    }

    def entry(
        path: str,
        default: Any,
        type_: str,
        *,
        env: str | None = None,
        constraints: dict[str, Any] | None = None,
        enum: list[Any] | None = None,
    ) -> ConfigKeySpec:
        return _key(
            path,
            default,
            type_=type_,
            owner=OWNER_SHARED,
            env=env,
            env_serialization="json" if env else None,
            constraints=constraints,
            enum=enum,
        )

    keys["search"] = entry(
        "search",
        {
            "order": order,
            "engines": engine_defaults,
            "providers": {},
            "runtime": runtime,
        },
        "object",
    )
    keys["search.order"] = entry(
        "search.order",
        order,
        "object",
        env="GATEWAY_SEARCH_ORDER",
    )
    keys["search.order.cjk"] = entry(
        "search.order.cjk",
        order["cjk"],
        "array",
        env="GATEWAY_SEARCH_ORDER",
        constraints={"items": {"type": "string"}},
    )
    keys["search.order.latin"] = entry(
        "search.order.latin",
        order["latin"],
        "array",
        env="GATEWAY_SEARCH_ORDER",
        constraints={"items": {"type": "string"}},
    )
    keys["search.engines"] = entry(
        "search.engines",
        {**engine_defaults, "adFilters": SEARCH_AD_FILTERS},
        "object",
        env="GATEWAY_SEARCH_ENGINES",
        constraints={"additional_properties": "engine"},
    )
    keys["search.engines.adFilters"] = entry(
        "search.engines.adFilters",
        SEARCH_AD_FILTERS,
        "array",
        env="GATEWAY_SEARCH_ENGINES",
        constraints={"items": {"type": "string"}},
    )
    for name, spec in engine_defaults.items():
        base = f"search.engines.{name}"
        keys[f"{base}.enabled"] = entry(
            f"{base}.enabled",
            True,
            "boolean",
            env="GATEWAY_SEARCH_ENGINES",
            constraints={"disable_removes_engine": True},
        )
        keys[f"{base}.endpoint"] = entry(
            f"{base}.endpoint",
            spec["endpoint"],
            "string",
            env="GATEWAY_SEARCH_ENGINES",
        )
        keys[f"{base}.home"] = entry(
            f"{base}.home",
            spec["home"],
            "string",
            env="GATEWAY_SEARCH_ENGINES",
        )
        keys[f"{base}.parser"] = entry(
            f"{base}.parser",
            spec["parser"],
            "string",
            env="GATEWAY_SEARCH_ENGINES",
        )
        keys[f"{base}.min_interval"] = entry(
            f"{base}.min_interval",
            spec["min_interval"],
            "number",
            env="GATEWAY_SEARCH_ENGINES",
            constraints={"min": 0.0},
        )
        keys[f"{base}.warmup"] = entry(
            f"{base}.warmup",
            spec["warmup"],
            "boolean",
            env="GATEWAY_SEARCH_ENGINES",
        )
    keys["search.providers"] = entry(
        "search.providers",
        {},
        "object",
        env="GATEWAY_SEARCH_PROVIDERS",
        constraints={
            "additional_properties": {
                "command": "array|string",
                "timeout": "integer",
            }
        },
    )
    keys["search.runtime"] = entry(
        "search.runtime",
        runtime,
        "object",
        env="GATEWAY_SEARCH_RUNTIME",
    )
    keys["search.runtime.timeoutSeconds"] = entry(
        "search.runtime.timeoutSeconds",
        runtime["timeoutSeconds"],
        "number",
        env="GATEWAY_SEARCH_RUNTIME",
        constraints={"min": 1.0},
    )
    keys["search.runtime.parallel"] = entry(
        "search.runtime.parallel",
        runtime["parallel"],
        "boolean",
        env="GATEWAY_SEARCH_RUNTIME",
    )
    keys["search.runtime.concurrency"] = entry(
        "search.runtime.concurrency",
        runtime["concurrency"],
        "integer",
        env="GATEWAY_SEARCH_RUNTIME",
        constraints={"min": 1, "max": 8},
    )


CONFIG_KEYS: dict[str, ConfigKeySpec] = _build_keys()

_HELPER_READERS = {
    "_markers",
    "_mapping",
    "_listing",
}
_DIRECT_FUNCS = {"raw", "get", "yaml_value", "value", "cfg_int", "cfg_float"}
_TUNING_FUNCS = {
    "get",
    "float_value",
    "int_value",
    "bool_value",
    "list_value",
    "map_value",
}


def _literal_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _env_path_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for path, entry in CONFIG_KEYS.items():
        env = entry.get("env")
        if env and env not in mapping:
            mapping[env] = path
    for path, (env, _kind) in _YAML_BY_PATH.items():
        mapping.setdefault(env, path)
    return mapping


def _scan_file_exports(tree: ast.Module, filename: str) -> set[str]:
    keys: set[str] = set()
    config_modules: set[str] = set()
    config_funcs: set[str] = set()
    loader_modules: set[str] = set()
    loader_funcs: set[str] = set()
    tuning_modules: set[str] = set()
    tuning_funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[-1]
                if alias.name == "agent_gateway.core.config":
                    config_modules.add(name)
                elif alias.name == "agent_gateway.core.config_loader":
                    loader_modules.add(name)
                elif alias.name == "agent_gateway.services.retrieval.tuning":
                    tuning_modules.add(name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                local = alias.asname or alias.name
                if module in ("agent_gateway.core.config", "core.config"):
                    if alias.name == "config":
                        config_modules.add(local)
                    elif alias.name in _DIRECT_FUNCS:
                        config_funcs.add(local)
                elif module in (
                    "agent_gateway.core.config_loader",
                    "core.config_loader",
                ):
                    if alias.name == "config_loader":
                        loader_modules.add(local)
                    elif alias.name == "value":
                        loader_funcs.add(local)
                elif module == "agent_gateway.services.retrieval.tuning":
                    if alias.name in _TUNING_FUNCS:
                        tuning_funcs.add(local)
                elif module == "agent_gateway.services.retrieval":
                    if alias.name == "tuning":
                        tuning_modules.add(local)
                elif module == "agent_gateway.core" and alias.name == "config":
                    config_modules.add(local)
                elif module == "agent_gateway.core" and alias.name == "config_loader":
                    loader_modules.add(local)
    if Path(filename).name == "config.py":
        config_funcs.update({"get", "raw", "yaml_value"})
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not node.args:
            continue
        key = _literal_str(node.args[0])
        if not key:
            continue
        kind: str | None = None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            receiver = func.value.id
            if receiver in config_modules and func.attr in ("raw", "get", "yaml_value"):
                kind = f"config.{func.attr}"
            elif receiver in loader_modules and func.attr == "value":
                kind = "config_loader.value"
            elif receiver in tuning_modules and func.attr in _TUNING_FUNCS:
                keys.add(f"retrieval.{key}")
                continue
        elif isinstance(func, ast.Name):
            if func.id in _HELPER_READERS:
                kind = func.id
            elif func.id in config_funcs:
                kind = f"config.{func.id}"
            elif func.id in loader_funcs:
                kind = "config_loader.value"
            elif func.id in tuning_funcs:
                keys.add(f"retrieval.{key}")
                continue
        if not kind:
            continue
        if kind in ("config.get", "get"):
            env_map = _env_path_map()
            keys.add(env_map.get(key, f"env:{key}"))
        else:
            keys.add(key)
    return keys


def _scan_yaml_fallbacks(tree: ast.Module) -> set[str]:
    paths: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_YAML_FALLBACKS":
                    try:
                        value = ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        continue
                    if isinstance(value, dict):
                        for spec in value.values():
                            if isinstance(spec, (tuple, list)) and spec:
                                path = spec[0]
                                if isinstance(path, str):
                                    paths.add(path)
    return paths


def _scan_service_ports(tree: ast.Module) -> set[str]:
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not (isinstance(target, ast.Name) and target.id == "SERVICE_PORTS"):
                continue
            if not isinstance(node.value, ast.Dict):
                continue
            for item in node.value.values:
                if (
                    isinstance(item, (ast.Tuple, ast.List))
                    and item.elts
                    and isinstance(item.elts[0], ast.Constant)
                    and isinstance(item.elts[0].value, str)
                ):
                    keys.add(item.elts[0].value)
    return keys


def _scan_tuning_defaults(tree: ast.Module) -> set[str]:
    keys: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_DEFAULTS":
                    try:
                        value = ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        continue
                    if isinstance(value, dict):
                        for key in value:
                            if isinstance(key, str):
                                keys.add(f"retrieval.{key}")
    return keys


def discover_source_keys(source: str, filename: str = "") -> set[str]:
    """Return config keys read by a Python source string."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    keys = _scan_file_exports(tree, filename)
    keys |= _scan_yaml_fallbacks(tree)
    keys |= _scan_service_ports(tree)
    keys |= _scan_tuning_defaults(tree)
    return keys


def discover_config_keys(root: Path | None = None) -> dict[str, list[str]]:
    """Map each read key to the source files that read it."""
    base = Path(root) if root is not None else _PACKAGE_ROOT
    found: dict[str, set[str]] = {}
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if path.name == "config_schema.py":
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            ast.parse(source)
        except SyntaxError:
            continue
        keys = discover_source_keys(source, path.name)
        for key in keys:
            found.setdefault(key, set()).add(str(path.relative_to(base)))
    return {key: sorted(files) for key, files in sorted(found.items())}


def _covered(key: str) -> bool:
    if key in CONFIG_KEYS:
        return True
    prefix = key + "."
    return any(path.startswith(prefix) for path in CONFIG_KEYS)


def unregistered_config_keys(root: Path | None = None) -> list[str]:
    """Keys read in source but absent from CONFIG_KEYS."""
    discovered = discover_config_keys(root)
    return sorted(key for key in discovered if not _covered(key))


def config_ref(
    path: str,
    *,
    fields: tuple[str, ...] = ("path", "type", "default", "owner"),
) -> dict[str, Any]:
    entry = CONFIG_KEYS.get(path)
    if entry is None:
        return {"path": path}
    data: dict[str, Any] = dict(entry)
    return {field: data[field] for field in fields}


def config_schema_contract() -> dict[str, Any]:
    keys = CONFIG_KEYS
    by_owner: dict[str, list[str]] = {
        OWNER_GATEWAY: [],
        OWNER_HOST: [],
        OWNER_SHARED: [],
    }
    for path, entry in keys.items():
        by_owner[entry["owner"]].append(path)
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "config_file": CONFIG_FILE_NAME,
        "env_file": CONFIG_FILE_ENV,
        "priority": ["env", "yaml", "default"],
        "owners": OWNERS,
        "key_count": len(keys),
        "keys": keys,
        "owner_summary": {
            owner: {"count": len(paths), "keys": sorted(paths)}
            for owner, paths in by_owner.items()
        },
        "search_keys": sorted(
            path for path in keys if path == "search" or path.startswith("search.")
        ),
    }
