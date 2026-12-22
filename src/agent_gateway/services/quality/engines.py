"""Scoring engines, prompt rendering, and the engine registry."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.types import JsonValue
from agent_gateway.core.prompt_loader import missing_json_keys, prompt
from agent_gateway.llm import client as llm_client
from agent_gateway.services.quality.structure import analyze_structure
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

if TYPE_CHECKING:
    from agent_gateway.services.quality.config import QualityConfig

logger = setup_logging("quality_engines")

_URL_RE = re.compile(r"https?://\S+")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_PLAIN_MARKUP_RE = re.compile(r"[#>*_~`|]+")

CONTENT_FORMS = (
    "article",
    "announcement",
    "reference",
    "news_brief",
    "aggregation",
    "other",
)
GATE_NAMES = ("analysis", "mechanism", "evidence", "value")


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
        cfg: QualityConfig,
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
        prose_lines: list[str] = []
        in_fence = False
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if not in_fence and stripped:
                prose_lines.append(stripped)
        if (
            len(prose_lines) >= cfg.rules.low_variety_min_lines
            and len(set(prose_lines)) / len(prose_lines) < cfg.rules.low_variety_ratio
        ):
            signals.append("low_line_variety")
        metrics = analyze_structure(text)
        if (
            metrics.reference_ratio >= cfg.rules.reference_ratio
            and metrics.prose_ratio < cfg.rules.reference_prose_ceiling
        ):
            signals.append("reference_like")
            return EngineResult(
                engine=self.name,
                ok=True,
                score=0.0,
                signals=signals,
                short_circuit=True,
            )
        if (
            metrics.prose_chars < cfg.rules.min_prose_chars
            or metrics.prose_ratio < cfg.rules.min_prose_ratio
        ):
            signals.append("little_prose")
            return EngineResult(
                engine=self.name,
                ok=True,
                score=0.0,
                signals=signals,
                short_circuit=True,
            )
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
    if exc.kind in (
        "timeout_read",
        "timeout_connect",
        "timeout_write",
        "timeout_pool",
    ):
        return ERROR_LLM_TIMEOUT
    if exc.kind in (
        "connection",
        "protocol",
        "http_auth",
        "http_quota",
        "http_rate_limit",
        "http_client",
        "http_server",
    ):
        return ERROR_LLM_UNAVAILABLE
    return ERROR_INVALID_RESPONSE


def _log_invalid_response(
    reason: str, attempt: int, attempts: int, **details: str
) -> None:
    extra = " ".join(f"{key}={value}" for key, value in details.items() if value)
    suffix = f" {extra}" if extra else ""
    logger.warning(
        "quality invalid_response reason=%s attempt=%d/%d%s",
        reason,
        attempt + 1,
        attempts,
        suffix,
    )


def _parse_dimensions(
    parsed: Mapping[str, JsonValue], profile: QualityProfile
) -> tuple[list[dict[str, JsonValue]], float] | None:
    raw = parsed.get("dimensions")
    if not isinstance(raw, dict):
        return None
    dimensions: list[dict[str, JsonValue]] = []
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


def _parse_reasons(parsed: Mapping[str, JsonValue]) -> list[str] | None:
    raw = parsed.get("reasons")
    if not isinstance(raw, list):
        return None
    reasons = [str(item).strip() for item in raw if str(item).strip()]
    return reasons


def _parse_category(parsed: Mapping[str, JsonValue]) -> str | None:
    raw = parsed.get("category")
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    return value if value in CONTENT_CATEGORIES else "other"


def _parse_deduction(parsed: Mapping[str, JsonValue]) -> str | None:
    raw = parsed.get("deduction")
    if not isinstance(raw, str):
        return None
    return raw.strip()


def _parse_kind(parsed: Mapping[str, JsonValue]) -> str:
    raw = parsed.get("kind")
    return "digest" if str(raw or "").strip().lower() == "digest" else "article"


def _parse_form(parsed: Mapping[str, JsonValue]) -> str | None:
    raw = parsed.get("form")
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    return value if value in CONTENT_FORMS else "other"


def _parse_gates(parsed: Mapping[str, JsonValue]) -> dict[str, bool] | None:
    raw = parsed.get("gates")
    if not isinstance(raw, dict):
        return None
    gates: dict[str, bool] = {}
    for name in GATE_NAMES:
        value = raw.get(name)
        if not isinstance(value, bool):
            return None
        gates[name] = value
    return gates


def _parse_evidence(parsed: Mapping[str, JsonValue]) -> list[tuple[str, str]] | None:
    raw = parsed.get("evidence")
    if not isinstance(raw, list):
        return None
    items: list[tuple[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        gate = entry.get("gate")
        quote = entry.get("quote")
        if isinstance(gate, str) and isinstance(quote, str):
            items.append((gate.strip().lower(), quote.strip()))
    return items


def _normalize_quote(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _grounded(quote: str, content: str) -> bool:
    normalized = _normalize_quote(quote)
    if len(normalized) < 8:
        return False
    if normalized in _normalize_quote(content):
        return True
    plain = _MD_LINK_RE.sub(r"\1", content)
    plain = _URL_RE.sub("", plain)
    plain = _PLAIN_MARKUP_RE.sub("", plain)
    return normalized in _normalize_quote(plain)


def _verified_gates(
    gates: dict[str, bool], evidence: list[tuple[str, str]], content: str
) -> dict[str, bool]:
    verified: dict[str, bool] = {}
    for name, passed in gates.items():
        if passed and not any(
            gate == name and _grounded(quote, content) for gate, quote in evidence
        ):
            passed = False
        verified[name] = passed
    return verified


def _normalize_type(value: str) -> str:
    return " ".join(value.split()).lower()


def _parse_type_checks(
    parsed: Mapping[str, JsonValue], configured: tuple[str, ...], content: str
) -> list[str] | None:
    raw_checks = parsed.get("type_checks")
    raw_hits = parsed.get("type_hits")
    if not isinstance(raw_checks, dict) or not isinstance(raw_hits, list):
        return None
    lookup: dict[str, str] = {}
    for item in configured:
        key = _normalize_type(item)
        if key:
            lookup.setdefault(key, item)
    if not lookup:
        return []
    checks: dict[str, bool] = {}
    for raw_type, value in raw_checks.items():
        if not isinstance(raw_type, str) or not isinstance(value, bool):
            return None
        key = _normalize_type(raw_type)
        canonical = lookup.get(key)
        if canonical is None:
            return None
        checks[key] = value
    if set(checks) != set(lookup):
        return None
    matched = {key for key, value in checks.items() if value}
    grounded: set[str] = set()
    for entry in raw_hits:
        if not isinstance(entry, dict):
            return None
        entry_type = entry.get("type")
        quote = entry.get("quote")
        if not isinstance(entry_type, str) or not isinstance(quote, str):
            return None
        key = _normalize_type(entry_type)
        if key not in matched or not _grounded(quote, content):
            return None
        grounded.add(key)
    if grounded != matched:
        return None
    return [lookup[key] for key in lookup if key in matched]


@dataclass(frozen=True)
class ParsedQuality:
    dimensions: list[dict[str, JsonValue]]
    raw_score: float
    reasons: list[str]
    deduction: str
    category: str
    kind: str
    form: str
    gates: dict[str, bool]
    evidence: list[tuple[str, str]]
    types: list[str]

    @classmethod
    def from_parsed(
        cls,
        parsed: Mapping[str, JsonValue],
        profile: QualityProfile,
        filter_types: tuple[str, ...],
        content: str,
    ) -> tuple["ParsedQuality | None", list[str]]:
        dimensions = _parse_dimensions(parsed, profile)
        reasons = _parse_reasons(parsed)
        deduction = _parse_deduction(parsed)
        category = _parse_category(parsed)
        kind = _parse_kind(parsed)
        form = _parse_form(parsed)
        gates = _parse_gates(parsed)
        evidence = _parse_evidence(parsed)
        types = _parse_type_checks(parsed, filter_types, content)
        invalid_fields = [
            name
            for name, value in (
                ("dimensions", dimensions),
                ("reasons", reasons),
                ("deduction", deduction),
                ("category", category),
                ("form", form),
                ("gates", gates),
                ("evidence", evidence),
                ("type_checks", types),
            )
            if value is None
        ]
        if invalid_fields:
            return None, invalid_fields
        if (
            dimensions is None
            or reasons is None
            or deduction is None
            or category is None
            or form is None
            or gates is None
            or evidence is None
            or types is None
        ):
            return None, invalid_fields
        return (
            cls(
                dimensions=dimensions[0],
                raw_score=dimensions[1],
                reasons=reasons,
                deduction=deduction,
                category=category,
                kind=kind,
                form=form,
                gates=gates,
                evidence=evidence,
                types=types,
            ),
            [],
        )


class LLMEngine:
    name = "llm"

    def evaluate(
        self,
        inp: QualityInput,
        profile: QualityProfile,
        cfg: QualityConfig,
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
            if parsed is None:
                _log_invalid_response("json_not_object", attempt, attempts)
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            missing_keys = missing_json_keys(profile.prompt, parsed)
            if missing_keys:
                _log_invalid_response(
                    "missing_json_keys",
                    attempt,
                    attempts,
                    missing_keys=",".join(missing_keys),
                )
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            payload, invalid_fields = ParsedQuality.from_parsed(
                parsed, profile, inp.filter_types, inp.text
            )
            if payload is None:
                _log_invalid_response(
                    "invalid_fields",
                    attempt,
                    attempts,
                    fields=",".join(invalid_fields),
                )
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            dims = payload.dimensions
            raw_score = payload.raw_score
            kind = payload.kind
            form = payload.form
            verified = _verified_gates(payload.gates, payload.evidence, inp.text)
            unverified_gates = [
                name
                for name in GATE_NAMES
                if payload.gates[name] and not verified[name]
            ]
            if unverified_gates and attempt < attempts - 1:
                _log_invalid_response(
                    "evidence_unverified",
                    attempt,
                    attempts,
                    gates=",".join(unverified_gates),
                )
                last = self._backoff(attempt, attempts, deadline, invalid)
                continue
            passed = sum(1 for value in verified.values() if value)
            signals: list[str] = []
            if form != "article":
                signals.append("non_article_form")
                score = round(min(raw_score, cfg.rules.non_article_cap), 1)
            elif passed >= len(GATE_NAMES) - 1:
                score = round(raw_score, 1)
            else:
                score = round(min(raw_score, cfg.rules.gate_deficient_cap), 1)
            if passed < len(GATE_NAMES):
                signals.append("gate_incomplete")
            return EngineResult(
                engine=self.name,
                ok=True,
                score=score,
                dimensions=dims,
                reasons=payload.reasons,
                deduction=payload.deduction,
                category=payload.category,
                kind=kind,
                form=form,
                gates=verified,
                types=payload.types,
                signals=signals,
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
