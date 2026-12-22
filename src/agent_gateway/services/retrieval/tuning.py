"""Config-driven retrieval tuning.

Values live under the `retrieval` section of the gateway YAML config. Each signal has its
own enable switch so it can be evaluated and disabled independently; absent keys fall
back to the baseline values below.
"""

from __future__ import annotations

import math

from agent_gateway.core import config
from agent_gateway.core.types import JsonValue

_DEFAULTS: dict[str, JsonValue] = {
    "pipeline.perArmLimit": 10,
    "pipeline.termVariants": 3,
    "pipeline.boost.enabled": True,
    "pipeline.boost.step": 0.10,
    "pipeline.boost.maxFields": 3,
    "pipeline.rerankRescue.enabled": True,
    "pipeline.rerankRescue.maxTokens": 3,
    "pipeline.rerankRescue.stopwords": [
        "the",
        "a",
        "an",
        "of",
        "to",
        "in",
        "on",
        "at",
        "by",
        "for",
        "is",
        "and",
        "or",
        "with",
    ],
    "lexical.enabled": True,
    "lexical.maxScore": 0.60,
    "lexical.baseScore": 0.40,
    "lexical.scoreSpan": 0.20,
    "lexical.minDistinctiveDf": 30,
    "lexical.maxDistinctiveDfRatio": 0.05,
    "recall.floorFallbackRatio": 0.9,
    "recall.floorFallback.enabled": True,
    "recall.hotLiteralCoverage": 0.5,
    "recall.notesSemanticCandidates": 6,
    "recall.heatBase": 0.8,
    "recall.heatWeight": 0.2,
    "associative.hopDecay": 0.75,
    "associative.neighborHeatFactor": 0.75,
    "associative.maxVisitedNeurons": 50,
    "associative.edgesPerNeuron": 8,
    "associative.membersPerVisit": 5,
    "associative.softSeedFloor": 0.40,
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
}


def _section() -> dict[str, JsonValue]:
    raw = config.raw("retrieval", {})
    return raw if isinstance(raw, dict) else {}


def get(path: str, default: JsonValue | None = None) -> JsonValue:
    node: JsonValue = _section()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return _DEFAULTS.get(path, default)
        node = node[part]
    return _DEFAULTS.get(path, default) if node is None else node


def _to_float(value: JsonValue) -> float | None:
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def float_value(path: str, default: float) -> float:
    converted = _to_float(get(path, default))
    return default if converted is None else converted


def int_value(path: str, default: int) -> int:
    value = get(path, default)
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return default
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def bool_value(path: str, default: bool) -> bool:
    value = get(path, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(value)


def list_value(path: str, default: list[str]) -> list[str]:
    default_value: JsonValue = [*default]
    value = get(path, default_value)
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(default)


def map_value(path: str, default: dict[str, float]) -> dict[str, float]:
    default_value: dict[str, JsonValue] = dict(default)
    value = get(path, default_value)
    if not isinstance(value, dict):
        return dict(default)
    out: dict[str, float] = {}
    for key, item in value.items():
        converted = _to_float(item)
        if converted is not None:
            out[str(key)] = converted
    return out or dict(default)
