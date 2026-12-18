"""Scoring engines, prompt rendering, and the engine registry."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterable

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.prompt_loader import missing_json_keys, prompt
from agent_gateway.llm import client as llm_client
from agent_gateway.services.quality.types import (
    CONTENT_CATEGORIES,
    ERROR_INTERNAL,
    ERROR_INVALID_RESPONSE,
    ERROR_LLM_TIMEOUT,
    ERROR_LLM_UNAVAILABLE,
    ERROR_TRUNCATED_RESPONSE,
    EngineResult,
    QualityInput,
    QualityProfile,
    ScorerEngine,
)

logger = setup_logging("quality_engines")

_URL_RE = re.compile(r"https?://\S+")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")


def _link_ratio(text: str) -> float:
    if not text:
        return 0.0
    link_chars = sum(len(m.group(0)) for m in _MD_LINK_RE.finditer(text))
    rest = _MD_LINK_RE.sub("", text)
    link_chars += sum(len(m.group(0)) for m in _URL_RE.finditer(rest))
    return link_chars / len(text)


class RuleEngine:
    name = "rules"

    def evaluate(
        self,
        inp: QualityInput,
        profile: QualityProfile,
        cfg,
        *,
        timeout: float,
    ) -> EngineResult:
        text = inp.text.strip()
        if len(text) < cfg.rules.min_chars:
            return EngineResult(
                engine=self.name,
                ok=True,
                score=0.0,
                signals=["too_short"],
                short_circuit=True,
            )
        signals: list[str] = []
        if _link_ratio(text) >= cfg.rules.link_heavy_ratio:
            signals.append("link_heavy")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if (
            len(lines) >= cfg.rules.low_variety_min_lines
            and len(set(lines)) / len(lines) < cfg.rules.low_variety_ratio
        ):
            signals.append("low_line_variety")
        return EngineResult(engine=self.name, ok=True, score=None, signals=signals)


def _dimensions_text(profile: QualityProfile) -> str:
    return "\n".join(
        f"- {spec.name} (weight={spec.weight}): {spec.description}"
        for spec in profile.dimensions
    )


def _error_code(exc: llm_client.LLMClientError) -> str:
    if exc.kind == "unconfigured":
        return ERROR_LLM_UNAVAILABLE
    if exc.kind == "truncated":
        return ERROR_TRUNCATED_RESPONSE
    if exc.kind == "network" and "timeout" in str(exc).lower():
        return ERROR_LLM_TIMEOUT
    if exc.kind in ("http", "network"):
        return ERROR_LLM_UNAVAILABLE
    return ERROR_INVALID_RESPONSE


def _parse_dimensions(
    parsed: dict, profile: QualityProfile
) -> tuple[list[dict], float] | None:
    raw = parsed.get("dimensions")
    if not isinstance(raw, dict):
        return None
    dimensions: list[dict] = []
    weighted = 0.0
    total_weight = 0.0
    for spec in profile.dimensions:
        value = raw.get(spec.name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        value = float(value)
        if math.isnan(value) or math.isinf(value) or value < 0 or value > 100:
            return None
        dimensions.append(
            {"name": spec.name, "score": round(value, 1), "weight": spec.weight}
        )
        weighted += value * spec.weight
        total_weight += spec.weight
    if total_weight <= 0:
        return None
    return dimensions, round(weighted / total_weight, 1)


def _parse_reasons(parsed: dict) -> list[str] | None:
    raw = parsed.get("reasons")
    if not isinstance(raw, list):
        return None
    reasons = [str(item).strip() for item in raw if str(item).strip()]
    return reasons


def _parse_category(parsed: dict) -> str | None:
    raw = parsed.get("category")
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    return value if value in CONTENT_CATEGORIES else "other"


def _parse_deduction(parsed: dict) -> str | None:
    raw = parsed.get("deduction")
    if not isinstance(raw, str):
        return None
    return raw.strip()


def _parse_types(parsed: dict) -> list[str] | None:
    raw = parsed.get("types")
    if not isinstance(raw, list):
        return None
    types: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        value = " ".join(item.split())
        if not value or len(value) > 80:
            continue
        if value not in types:
            types.append(value)
    return types


def _parse_kind(parsed: dict) -> str:
    raw = parsed.get("kind")
    return "digest" if str(raw or "").strip().lower() == "digest" else "article"


class LLMEngine:
    name = "llm"

    def evaluate(
        self,
        inp: QualityInput,
        profile: QualityProfile,
        cfg,
        *,
        timeout: float,
    ) -> EngineResult:
        deadline = time.monotonic() + max(0.1, timeout)
        signals_text = ", ".join(inp.signals) if inp.signals else "none"
        last = EngineResult(
            engine=self.name, ok=False, error_code=ERROR_LLM_UNAVAILABLE
        )
        attempts = max(1, cfg.llm.max_attempts)
        for attempt in range(attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return EngineResult(
                    engine=self.name,
                    ok=False,
                    error_code=ERROR_LLM_TIMEOUT,
                    degraded=True,
                )
            try:
                filter_types = "\n".join(f"- {item}" for item in inp.filter_types)
                rendered = prompt(
                    profile.prompt,
                    title=inp.title or "",
                    source=inp.source or "",
                    dimensions_text=_dimensions_text(profile),
                    signals_text=signals_text,
                    reason_language=inp.reason_language or "",
                    filter_types=filter_types or "(none)",
                    content=inp.text,
                )
            except Exception as exc:  # noqa: BLE001 - prompt failure must not crash
                logger.error("quality prompt render failed: %s", exc)
                return EngineResult(
                    engine=self.name,
                    ok=False,
                    error_code=ERROR_INTERNAL,
                    degraded=True,
                )
            try:
                raw = llm_client.chat(
                    rendered,
                    temperature=0.0,
                    max_tokens=cfg.llm.max_tokens,
                    timeout=min(remaining, cfg.llm.timeout),
                    disable_thinking=True,
                    extra_body={"thinking": {"type": "disabled"}},
                    label="quality_score",
                    raise_on_error=True,
                    retry_503=0,
                )
            except llm_client.LLMClientError as exc:
                code = _error_code(exc)
                last = EngineResult(
                    engine=self.name, ok=False, error_code=code, degraded=True
                )
                if code in (ERROR_LLM_UNAVAILABLE,) and exc.kind == "unconfigured":
                    return last
                if code == ERROR_TRUNCATED_RESPONSE:
                    return last
                last = self._backoff(attempt, attempts, deadline, last)
                continue
            except Exception as exc:  # noqa: BLE001 - engine error isolation
                logger.warning("quality llm call failed: %s", exc)
                last = EngineResult(
                    engine=self.name,
                    ok=False,
                    error_code=ERROR_INTERNAL,
                    degraded=True,
                )
                last = self._backoff(attempt, attempts, deadline, last)
                continue

            parsed = llm_client.parse_json(raw)
            invalid = EngineResult(
                engine=self.name,
                ok=False,
                error_code=ERROR_INVALID_RESPONSE,
                degraded=True,
            )
            if not isinstance(parsed, dict):
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            if missing_json_keys(profile.prompt, parsed):
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            dimensions = _parse_dimensions(parsed, profile)
            reasons = _parse_reasons(parsed)
            deduction = _parse_deduction(parsed)
            category = _parse_category(parsed)
            kind = _parse_kind(parsed)
            types = _parse_types(parsed)
            if (
                dimensions is None
                or reasons is None
                or deduction is None
                or category is None
                or types is None
            ):
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            dims, score = dimensions
            if "shallow" in types and score >= cfg.rules.shallow_contradiction_score:
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            return EngineResult(
                engine=self.name,
                ok=True,
                score=score,
                dimensions=dims,
                reasons=reasons,
                deduction=deduction,
                category=category,
                kind=kind,
                types=types,
            )
        return last

    @staticmethod
    def _backoff(
        attempt: int, attempts: int, deadline: float, result: EngineResult
    ) -> EngineResult:
        if attempt < attempts - 1:
            remaining = deadline - time.monotonic()
            if remaining > 0.5:
                time.sleep(0.5)
        return result


ENGINE_REGISTRY: dict[str, Callable[[], ScorerEngine]] = {}


def register_engine(name: str, factory: Callable[[], ScorerEngine]) -> None:
    ENGINE_REGISTRY[name] = factory


def resolve_engines(names: Iterable[str]) -> list[ScorerEngine]:
    engines: list[ScorerEngine] = []
    for name in names:
        factory = ENGINE_REGISTRY.get(name)
        if factory is None:
            logger.warning("unknown quality engine skipped: %s", name)
            continue
        engines.append(factory())
    return engines


register_engine("rules", RuleEngine)
register_engine("llm", LLMEngine)
