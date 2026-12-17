"""Data types and error codes for content quality scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from agent_gateway.services.quality.config import QualityConfig

ERROR_DISABLED = "disabled"
ERROR_EMPTY_TEXT = "empty_text"
ERROR_EMPTY_ITEMS = "empty_items"
ERROR_UNKNOWN_PROFILE = "unknown_profile"
ERROR_TOO_MANY_ITEMS = "too_many_items"
ERROR_TOO_MANY_CHARS = "too_many_chars"
ERROR_LLM_UNAVAILABLE = "llm_unavailable"
ERROR_LLM_TIMEOUT = "llm_timeout"
ERROR_INVALID_RESPONSE = "invalid_response"
ERROR_TRUNCATED_RESPONSE = "truncated_response"
ERROR_DEADLINE_EXCEEDED = "deadline_exceeded"
ERROR_CIRCUIT_OPEN = "circuit_open"
ERROR_NO_ENGINE = "no_engine"
ERROR_INTERNAL = "internal_error"

CONTENT_CATEGORIES = ("text", "media", "document", "other")

CONTENT_TYPES = (
    "personal_narrative",
    "statistics_only",
    "release_announcement",
    "advertisement",
    "tool_showcase",
    "duplicate",
    "outdated",
    "shallow",
    "policy_advocacy",
    "institutional_statement",
    "product_launch",
    "podcast_episode",
    "security_roundup",
    "dataset_release",
    "opinion_roundup",
)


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


@dataclass
class EngineResult:
    engine: str
    ok: bool
    score: float | None = None
    dimensions: list[dict] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    deduction: str = ""
    category: str = ""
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
