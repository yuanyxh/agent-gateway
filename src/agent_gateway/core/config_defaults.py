"""Single-source defaults shared by config schema and runtime modules."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

RETRIEVAL_DEFAULTS: dict[str, Any] = {
    "pipeline.perArmLimit": 10,
    "pipeline.termVariants": 3,
    "pipeline.boost.enabled": True,
    "pipeline.boost.step": 0.10,
    "pipeline.boost.maxFields": 3,
    "pipeline.rerankRescue.enabled": True,
    "pipeline.rerankRescue.maxTokens": 3,
    "rerank.minScore": 0.0,
    "lexical.enabled": True,
    "lexical.maxScore": 0.60,
    "lexical.baseScore": 0.40,
    "lexical.scoreSpan": 0.20,
    "lexical.minDistinctiveDf": 30,
    "lexical.maxDistinctiveDfRatio": 0.05,
    "recall.floorFallbackRatio": 0.9,
    "recall.floorFallback.enabled": True,
    "recall.hotLiteralCoverage": 0.5,
    "recall.heatBase": 0.8,
    "recall.heatWeight": 0.2,
    "associative.hopDecay": 0.75,
    "associative.neighborHeatFactor": 0.75,
    "associative.maxVisitedNeurons": 50,
    "associative.maxActivatedNeurons": 30,
    "graphIndex.rebuildSeconds": 120.0,
    "associative.edgesPerNeuron": 8,
    "associative.membersPerVisit": 5,
    "associative.softSeedFloor": 0.40,
    "associative.edgeExpandPerSeed": 5,
    "associative.tierPenalty": {
        "active": 1.0,
        "warm": 0.85,
        "archive": 0.60,
        "trash": 0.0,
    },
    "attractor.steps": 10,
    "attractor.topK": 32,
    "attractor.alpha": 0.35,
    "attractor.beta": 0.55,
    "attractor.gamma": 0.10,
    "attractor.relative": 0.02,
    "attractor.restart": 0.6,
    "attractor.floor": 0.005,
    "attractor.hubDegree": 8,
    "attractor.edgesPerNeuron": 8,
    "attractor.maxActive": 200,
    "attractor.convergenceDelta": 0.01,
    "network.pairFloor": 0.56,
    "network.minSynapseWeight": 0.62,
    "network.perAnchor": 5,
    "network.pairLimit": 2000,
    "network.memberMin": 2,
    "network.memberMax": 8,
    "search.candidateTarget": 15,
    "search.minScore": 0.25,
    "search.cjkMinScore": 0.15,
    "search.snippetMinChars": 20,
    "search.snippetPenalty": 0.15,
    "search.exactInDocBoost": 1.0,
    "search.exactInTitleBoost": 0.5,
    "search.titleTokenBoost": 0.1,
    "search.wikiMinChars": 600,
    "search.wikiGap": 1.2,
    "search.snippetMaxChars": 200,
    "search.timeout": 12,
    "search.failureThreshold": 2,
    "search.engineCooldown": 600.0,
    "search.wikiTitleOverlapChars": 4,
    "search.scoreGateMinTokens": 3,
    "search.scoreGateMinMatched": 2,
}

_RETRIEVAL_SCHEMA_ONLY_KEYS = frozenset(
    {
        "associative.edgeExpandPerSeed",
        "search.wikiGap",
        "search.snippetMaxChars",
        "search.timeout",
        "search.failureThreshold",
        "search.engineCooldown",
        "search.wikiTitleOverlapChars",
        "search.scoreGateMinTokens",
        "search.scoreGateMinMatched",
    }
)
RETRIEVAL_TUNING_DEFAULTS: dict[str, Any] = {
    key: copy.deepcopy(value)
    for key, value in RETRIEVAL_DEFAULTS.items()
    if key not in _RETRIEVAL_SCHEMA_ONLY_KEYS
}

SEARCH_AD_FILTERS: list[str] = [
    "baidu\\.php",
    "e\\.baidu\\.com",
    "nourl\\.ubs\\.baidu\\.com",
    "recommend_list\\.baidu\\.com",
]

SEARCH_ENGINE_DEFAULTS: dict[str, dict[str, Any]] = {
    "bing": {
        "endpoint": "https://www.bing.com/search?q={q}&count=10",
        "home": "https://www.bing.com/",
        "parser": "bing",
        "min_interval": 1.2,
        "warmup": False,
    },
    "duckduckgo": {
        "endpoint": "https://html.duckduckgo.com/html/?q={q}",
        "home": "https://html.duckduckgo.com/html/",
        "parser": "duckduckgo",
        "min_interval": 2.5,
        "warmup": False,
    },
    "brave": {
        "endpoint": "https://search.brave.com/search?q={q}",
        "home": "https://search.brave.com/",
        "parser": "brave",
        "min_interval": 2.5,
        "warmup": False,
    },
    "sogou": {
        "endpoint": "https://www.sogou.com/web?query={q}",
        "home": "https://www.sogou.com/",
        "parser": "sogou",
        "min_interval": 2.0,
        "warmup": False,
    },
    "so360": {
        "endpoint": "https://www.so.com/s?q={q}",
        "home": "https://www.so.com/",
        "parser": "so360",
        "min_interval": 1.5,
        "warmup": False,
    },
    "baidu": {
        "endpoint": "https://www.baidu.com/s?wd={q}&rn=10",
        "home": "https://www.baidu.com/",
        "parser": "baidu",
        "min_interval": 2.0,
        "warmup": True,
    },
    "marginalia": {
        "endpoint": "https://old-search.marginalia.nu/search?query={q}",
        "home": "https://old-search.marginalia.nu/",
        "parser": "marginalia",
        "min_interval": 1.5,
        "warmup": False,
    },
}

SEARCH_ORDER_DEFAULTS: dict[str, list[str]] = {
    "cjk": [
        "sogou",
        "google",
        "so360",
        "baidu",
        "bing",
        "marginalia",
        "brave",
        "duckduckgo",
    ],
    "latin": [
        "bing",
        "google",
        "marginalia",
        "brave",
        "duckduckgo",
        "sogou",
        "so360",
        "baidu",
    ],
}

SEARCH_RUNTIME_TIMEOUT_SECONDS = 25.0
SEARCH_RUNTIME_PARALLEL = False
SEARCH_RUNTIME_CONCURRENCY = 4
SEARCH_RUNTIME_DEFAULTS: dict[str, Any] = {
    "timeoutSeconds": SEARCH_RUNTIME_TIMEOUT_SECONDS,
    "parallel": SEARCH_RUNTIME_PARALLEL,
    "concurrency": SEARCH_RUNTIME_CONCURRENCY,
}

QUALITY_ENABLED = True
QUALITY_PIPELINE = ("rules", "llm")


@dataclass(frozen=True)
class LlmConfig:
    timeout: float = 60.0
    max_tokens: int = 1024
    concurrency: int = 4
    max_attempts: int = 2
    circuit_threshold: int = 5
    circuit_cooldown: float = 30.0


@dataclass(frozen=True)
class RuleConfig:
    min_chars: int = 200
    min_prose_chars: int = 400
    min_prose_ratio: float = 0.30
    reference_ratio: float = 0.45
    reference_prose_ceiling: float = 0.30
    non_article_cap: float = 45.0
    gate_deficient_cap: float = 55.0
    link_heavy_ratio: float = 0.5
    low_variety_min_lines: int = 5
    low_variety_ratio: float = 0.5


@dataclass(frozen=True)
class CacheConfig:
    enabled: bool = True
    ttl_days: int = 30
    max_entries: int = 20000


@dataclass(frozen=True)
class ObserveConfig:
    stats_retention_days: int = 30


@dataclass(frozen=True)
class AnchorRelevanceConfig:
    lexical_weight: float = 0.35
    vector_weight: float = 0.45
    profile_weight: float = 0.20
    core_boost: float = 0.25
    core_slots: tuple[str, ...] = ()
    core_direct_limit: int = 3
    max_candidates: int = 20
    embed_batch: int = 64
    sqlite_chunk: int = 500


#: Default proxy pricing configuration (user-configured per upstream model).
PROXY_PRICING_DEFAULTS: dict[str, Any] = {
    "currencySymbol": "¥",
    "models": [],
}

CACHE_ALERT_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "thresholdPct": 90.0,
    "minRequests": 20,
    "warmupMinutes": 30,
    "cooldownMinutes": 60,
}

ARCHIVE_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "retentionDays": 365,
    "maxSeconds": 120,
    "maxRows": 20000,
    "maxBytes": 50 * 1024 * 1024,
}
