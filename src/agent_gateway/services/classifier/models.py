"""Typed data models for the local classifier rule engine."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from agent_gateway.core.types import JsonValue

LOCAL_CLASSIFIER_MODEL = "local-classifier"
LOCAL_CLASSIFIER_ROUTE_REASON = "local_classifier"


class Decision(StrEnum):
    """Policy decision. The worst decision across matching rules wins."""

    ALLOW = "allow"
    ASK = "ask"
    ESCALATE = "escalate"
    BLOCK = "block"

    def rank(self) -> int:
        return _DECISION_RANK[self]


_DECISION_RANK: Mapping[Decision, int] = {
    Decision.ALLOW: 0,
    Decision.ASK: 1,
    Decision.ESCALATE: 2,
    Decision.BLOCK: 3,
}


def worst_decision(decisions: Iterable[Decision]) -> Decision:
    ordered = list(decisions)
    if not ordered:
        return Decision.ESCALATE
    return max(ordered, key=lambda item: item.rank())


class ParseStatus(StrEnum):
    OK = "ok"
    WARNING = "warning"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ActionInput:
    """The action under review extracted from the classifier transcript."""

    tool: str
    text: str


@dataclass(frozen=True)
class InvocationFacts:
    """Facts for one top-level shell invocation."""

    index: int
    command: tuple[str, ...]
    program: str
    argv: tuple[str, ...]
    classification: str
    risk: str
    reason: str
    env_assignments: tuple[str, ...]
    sensitive_paths: tuple[str, ...]
    write_paths: tuple[str, ...]
    read_paths: tuple[str, ...]
    relative_program: bool


@dataclass(frozen=True)
class Facts:
    """Facts extracted from one action; policy rules match against these only."""

    tool: str
    action_text: str
    classification: str
    risk: str
    parse_status: ParseStatus
    parse_warnings: tuple[str, ...]
    invocations: tuple[InvocationFacts, ...]
    env_assignments: tuple[str, ...]
    sensitive_paths: tuple[str, ...]
    write_paths: tuple[str, ...]
    read_paths: tuple[str, ...]
    shapes: tuple[str, ...]
    providers: Mapping[str, Mapping[str, JsonValue]]

    @property
    def relative_program(self) -> bool:
        return any(inv.relative_program for inv in self.invocations)

    @property
    def has_sensitive_path(self) -> bool:
        return bool(self.sensitive_paths)


@dataclass(frozen=True)
class RuleDecision:
    """One policy rule that matched."""

    rule_id: str
    priority: int
    decision: Decision
    reason: str
    category: str


@dataclass(frozen=True)
class LocalEvaluation:
    """Result of evaluating one action against the policy bundle."""

    decision: Decision
    severity: int | None
    category: str
    rule_id: str
    matched_rules: tuple[RuleDecision, ...]
    layer: str
    policy_version: str
    action: ActionInput | None
    facts: Facts | None
    duration_ms: float
    error: str
