"""Quality scorer configuration from the gateway YAML config with env overrides."""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from agent_gateway.core import paths
from agent_gateway.core.config import get, yaml_value
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.core.config_defaults import (
    CacheConfig as CacheConfig,
    LlmConfig as LlmConfig,
    ObserveConfig as ObserveConfig,
    QUALITY_PIPELINE,
    RuleConfig as RuleConfig,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.numbers import clamp_float as _as_float
from agent_gateway.core.numbers import clamp_int as _as_int
from agent_gateway.services.quality.types import DimensionSpec, QualityProfile

logger = setup_logging("quality_config")

DEFAULT_PROMPT = "quality_score"
DEFAULT_PROFILE_NAME = "default"
DEFAULT_PIPELINE = QUALITY_PIPELINE
DEFAULT_MAX_CHARS = 12000
MAX_CHARS_CAP = 60000
MIN_CHARS_FLOOR = 500
MAX_BATCH_ITEMS = 50
MAX_TOTAL_CHARS = 600000
DEFAULT_BATCH_TIMEOUT = 180.0
MIN_BATCH_TIMEOUT = 10.0
MAX_BATCH_TIMEOUT = 900.0
MAX_CONCURRENCY = 16

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

DEFAULT_DIMENSIONS: tuple[DimensionSpec, ...] = (
    DimensionSpec("depth", 0.25, "Technical depth and implementation detail"),
    DimensionSpec("originality", 0.20, "Original insight and analysis"),
    DimensionSpec("evidence", 0.20, "Concrete facts, data, examples, or code"),
    DimensionSpec("density", 0.20, "Information density without filler"),
    DimensionSpec("actionability", 0.15, "Usable methods or conclusions"),
)


@dataclass(frozen=True)
class QualityConfig:
    enabled: bool = True
    db_path: str = ""
    pipeline: tuple[str, ...] = DEFAULT_PIPELINE
    profiles: dict[str, QualityProfile] = field(
        default_factory=lambda: {DEFAULT_PROFILE_NAME: default_profile()}
    )
    llm: LlmConfig = LlmConfig()
    rules: RuleConfig = RuleConfig()
    cache: CacheConfig = CacheConfig()
    observe: ObserveConfig = ObserveConfig()

    def profile(self, name: str) -> QualityProfile | None:
        return self.profiles.get(name)

    @classmethod
    def from_config(cls, context: TenantContext | None = None) -> QualityConfig:
        return load_quality_config(context)


QualitySettings = QualityConfig


def default_profile() -> QualityProfile:
    return QualityProfile(
        name=DEFAULT_PROFILE_NAME,
        prompt=DEFAULT_PROMPT,
        max_chars=DEFAULT_MAX_CHARS,
        dimensions=DEFAULT_DIMENSIONS,
    )


def _as_bool(raw: object, default: bool) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def normalize_filter_types(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split())
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _parse_dimensions(raw: object) -> tuple[DimensionSpec, ...] | None:
    if not isinstance(raw, list) or not raw:
        return None
    specs: list[DimensionSpec] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        name = str(entry.get("name", "")).strip()
        if not _NAME_RE.match(name) or name in seen:
            return None
        weight = entry.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            return None
        weight = float(weight)
        if weight < 0 or math.isnan(weight) or math.isinf(weight):
            return None
        seen.add(name)
        specs.append(
            DimensionSpec(
                name=name,
                weight=weight,
                description=str(entry.get("description", "") or ""),
            )
        )
    if sum(spec.weight for spec in specs) <= 0:
        return None
    return tuple(specs)


def _parse_profile(name: str, raw: object) -> QualityProfile | None:
    if not isinstance(raw, dict):
        return None
    prompt_name = str(raw.get("prompt", DEFAULT_PROMPT)).strip() or DEFAULT_PROMPT
    if not _NAME_RE.match(prompt_name):
        return None
    max_chars = _as_int(
        raw.get("maxChars", raw.get("max_chars", DEFAULT_MAX_CHARS)),
        DEFAULT_MAX_CHARS,
        MIN_CHARS_FLOOR,
        MAX_CHARS_CAP,
    )
    engines_raw = raw.get("engines", [])
    engines: tuple[str, ...] = ()
    if engines_raw:
        if not isinstance(engines_raw, list):
            return None
        engines = tuple(str(e).strip() for e in engines_raw if str(e).strip())
    dimensions = _parse_dimensions(raw.get("dimensions"))
    if dimensions is None:
        return None
    return QualityProfile(
        name=name,
        prompt=prompt_name,
        max_chars=max_chars,
        engines=engines,
        dimensions=dimensions,
    )


def _parse_profiles(raw: object) -> dict[str, QualityProfile]:
    profiles = {DEFAULT_PROFILE_NAME: default_profile()}
    if raw is None or str(raw).strip() == "":
        return profiles
    try:
        parsed = json.loads(str(raw)) if not isinstance(raw, dict) else raw
    except (TypeError, ValueError) as exc:
        logger.warning("invalid quality.profiles, using defaults: %s", exc)
        return profiles
    if not isinstance(parsed, dict):
        logger.warning("quality.profiles must be an object, using defaults")
        return profiles
    for name, payload in parsed.items():
        if not isinstance(name, str) or not _NAME_RE.match(name):
            logger.warning("skip invalid quality profile name: %r", name)
            continue
        profile = _parse_profile(name, payload)
        if profile is None:
            logger.warning("skip invalid quality profile: %s", name)
            continue
        profiles[name] = profile
    return profiles


def load_quality_config(context: TenantContext | None = None) -> QualityConfig:
    context = context if context is not None else current_tenant_context()
    pipeline_raw = get(
        "QUALITY_PIPELINE",
        ",".join(DEFAULT_PIPELINE),
        context=context,
    )
    pipeline = tuple(
        part.strip() for part in str(pipeline_raw).split(",") if part.strip()
    )
    if not pipeline:
        pipeline = DEFAULT_PIPELINE
    db_path = get("QUALITY_DB_PATH", "", context=context).strip()
    if not db_path:
        base = (
            Path(context.root) / "cache"
            if context is not None and context.tenant_id != "local"
            else paths.gateway_cache()
        )
        db_path = str(base / "quality.sqlite")
    else:
        db_path = os.path.expanduser(db_path)
    return QualityConfig(
        enabled=_as_bool(get("QUALITY_ENABLED", "", context=context), True),
        db_path=db_path,
        pipeline=pipeline,
        profiles=_parse_profiles(get("QUALITY_PROFILES", "", context=context)),
        llm=LlmConfig(
            timeout=_as_float(
                get("QUALITY_LLM_TIMEOUT", "", context=context),
                60.0,
                5.0,
                180.0,
            ),
            max_tokens=_as_int(
                get("QUALITY_LLM_MAX_TOKENS", "", context=context),
                1024,
                128,
                2048,
            ),
            concurrency=_as_int(
                get("QUALITY_LLM_CONCURRENCY", "", context=context), 4, 1, 16
            ),
            max_attempts=_as_int(
                get("QUALITY_LLM_MAX_ATTEMPTS", "", context=context), 2, 1, 5
            ),
            circuit_threshold=_as_int(
                get("QUALITY_LLM_CIRCUIT_THRESHOLD", "", context=context),
                5,
                1,
                100,
            ),
            circuit_cooldown=_as_float(
                get("QUALITY_LLM_CIRCUIT_COOLDOWN", "", context=context),
                30.0,
                1.0,
                600.0,
            ),
        ),
        rules=RuleConfig(
            min_chars=_as_int(
                get("QUALITY_RULES_MIN_CHARS", "", context=context),
                200,
                0,
                10000,
            ),
            min_prose_chars=_as_int(
                yaml_value("quality.rules.minProseChars", "", context=context),
                400,
                0,
                100000,
            ),
            min_prose_ratio=_as_float(
                yaml_value("quality.rules.minProseRatio", "", context=context),
                0.30,
                0.0,
                1.0,
            ),
            reference_ratio=_as_float(
                yaml_value("quality.rules.referenceRatio", "", context=context),
                0.45,
                0.0,
                1.0,
            ),
            reference_prose_ceiling=_as_float(
                yaml_value("quality.rules.referenceProseCeiling", "", context=context),
                0.30,
                0.0,
                1.0,
            ),
            non_article_cap=_as_float(
                yaml_value("quality.rules.nonArticleCap", "", context=context),
                45.0,
                0.0,
                100.0,
            ),
            gate_deficient_cap=_as_float(
                yaml_value("quality.rules.gateDeficientCap", "", context=context),
                55.0,
                0.0,
                100.0,
            ),
            link_heavy_ratio=_as_float(
                yaml_value("quality.rules.linkHeavyRatio", "", context=context),
                0.5,
                0.0,
                1.0,
            ),
            low_variety_min_lines=_as_int(
                yaml_value("quality.rules.lowVarietyMinLines", "", context=context),
                5,
                1,
                1000,
            ),
            low_variety_ratio=_as_float(
                yaml_value("quality.rules.lowVarietyRatio", "", context=context),
                0.5,
                0.0,
                1.0,
            ),
        ),
        cache=CacheConfig(
            enabled=_as_bool(get("QUALITY_CACHE_ENABLED", "", context=context), True),
            ttl_days=_as_int(
                get("QUALITY_CACHE_TTL_DAYS", "", context=context), 30, 1, 365
            ),
            max_entries=_as_int(
                get("QUALITY_CACHE_MAX_ENTRIES", "", context=context),
                20000,
                100,
                1000000,
            ),
        ),
        observe=ObserveConfig(
            stats_retention_days=_as_int(
                get("QUALITY_STATS_RETENTION_DAYS", "", context=context),
                30,
                1,
                365,
            )
        ),
    )
