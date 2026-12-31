"""Data types and error codes for content quality scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping, Protocol

from agent_gateway.core.types import JsonValue

from agent_gateway.core.conventions import (
    ERROR_CIRCUIT_OPEN as ERROR_CIRCUIT_OPEN,
    ERROR_DEADLINE_EXCEEDED as ERROR_DEADLINE_EXCEEDED,
    ERROR_DISABLED as ERROR_DISABLED,
    ERROR_EMPTY_ITEMS as ERROR_EMPTY_ITEMS,
    ERROR_EMPTY_TEXT as ERROR_EMPTY_TEXT,
    ERROR_INTERNAL as ERROR_INTERNAL,
    ERROR_INVALID_RESPONSE as ERROR_INVALID_RESPONSE,
    ERROR_LLM_TIMEOUT as ERROR_LLM_TIMEOUT,
    ERROR_LLM_UNAVAILABLE as ERROR_LLM_UNAVAILABLE,
    ERROR_NO_ENGINE as ERROR_NO_ENGINE,
    ERROR_TOO_MANY_CHARS as ERROR_TOO_MANY_CHARS,
    ERROR_TOO_MANY_ITEMS as ERROR_TOO_MANY_ITEMS,
    ERROR_TRUNCATED_RESPONSE as ERROR_TRUNCATED_RESPONSE,
    ERROR_UNKNOWN_PROFILE as ERROR_UNKNOWN_PROFILE,
)

if TYPE_CHECKING:
    from agent_gateway.services.quality.config import QualityConfig

CONTENT_CATEGORIES = ("text", "media", "document", "other")


@dataclass(frozen=True)
class DimensionSpec:
    name: str
    weight: float
    description: str = ""


@dataclass(frozen=True)
class QualityProfile:
    name: str
    prompt: str = "quality_score"
    max_chars: int = 12000
    engines: tuple[str, ...] = ()
    dimensions: tuple[DimensionSpec, ...] = ()

    def resolved_engines(self, default_pipeline: tuple[str, ...]) -> tuple[str, ...]:
        return self.engines or default_pipeline


@dataclass(frozen=True)
class QualityInput:
    item_id: str
    text: str
    title: str = ""
    source: str = ""
    reason_language: str = ""
    signals: tuple[str, ...] = ()
    filter_types: tuple[str, ...] = ()


@dataclass
class EngineResult:
    engine: str
    ok: bool
    score: float | None = None
    dimensions: list[dict[str, JsonValue]] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    deduction: str = ""
    category: str = ""
    kind: str = ""
    form: str = ""
    gates: dict[str, bool] = field(default_factory=dict)
    types: list[str] = field(default_factory=list)
    error_code: str = ""
    degraded: bool = False
    short_circuit: bool = False


class ScorerEngine(Protocol):
    name: str

    def evaluate(
        self,
        inp: QualityInput,
        profile: QualityProfile,
        cfg: QualityConfig,
        *,
        timeout: float,
    ) -> EngineResult: ...


def status_of(result: Mapping[str, object]) -> str:
    if result.get("cached"):
        return "cached"
    if not result.get("ok"):
        return "error"
    if result.get("engine") == "rules":
        return "short_circuit"
    if result.get("degraded"):
        return "degraded"
    return "ok"
