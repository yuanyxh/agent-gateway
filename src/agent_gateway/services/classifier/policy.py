"""Declarative policy rules and their evaluator."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from agent_gateway.core.types import JsonValue, require_object
from agent_gateway.services.classifier.models import (
    Decision,
    Facts,
    InvocationFacts,
    RuleDecision,
    worst_decision,
)


class PolicyConfigError(ValueError):
    """A policy file is unreadable or invalid."""

    def __init__(self, source: str, file: str, reason: str):
        super().__init__(f"{source}/{file}: {reason}")
        self.source = source
        self.file = file
        self.reason = reason


# ---------------------------------------------------------------------------
# Compiled condition tree
# ---------------------------------------------------------------------------


class _Cond:
    pass


@dataclass(frozen=True)
class _All(_Cond):
    items: tuple[_Cond, ...]


@dataclass(frozen=True)
class _Any(_Cond):
    items: tuple[_Cond, ...]


@dataclass(frozen=True)
class _Not(_Cond):
    item: _Cond


@dataclass(frozen=True)
class _AnyInvocation(_Cond):
    item: _Cond


@dataclass(frozen=True)
class _AllInvocations(_Cond):
    item: _Cond


@dataclass(frozen=True)
class _Tool(_Cond):
    values: tuple[str, ...]


@dataclass(frozen=True)
class _Command(_Cond):
    values: tuple[str, ...]


@dataclass(frozen=True)
class _CommandPrefix(_Cond):
    values: tuple[str, ...]


@dataclass(frozen=True)
class _HasOption(_Cond):
    words: tuple[str, ...]


@dataclass(frozen=True)
class _ArgMatches(_Cond):
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _ActionMatches(_Cond):
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _Classification(_Cond):
    values: tuple[str, ...]


@dataclass(frozen=True)
class _Risk(_Cond):
    values: tuple[str, ...]


@dataclass(frozen=True)
class _HasParseWarning(_Cond):
    expected: bool


@dataclass(frozen=True)
class _HasSensitivePath(_Cond):
    expected: bool


@dataclass(frozen=True)
class _EnvAssignments(_Cond):
    expected: bool


@dataclass(frozen=True)
class _EnvMatches(_Cond):
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _RelativeProgram(_Cond):
    expected: bool


@dataclass(frozen=True)
class _Provider(_Cond):
    expected: Mapping[str, Mapping[str, JsonValue]]


@dataclass(frozen=True)
class _Shapes(_Cond):
    values: tuple[str, ...]


@dataclass(frozen=True)
class _WritePathMatches(_Cond):
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _ReadPathMatches(_Cond):
    patterns: tuple[re.Pattern[str], ...]


# ---------------------------------------------------------------------------
# Compilation
# ---------------------------------------------------------------------------

_CATEGORY_RE = re.compile(r"^[A-Za-z0-9 &_-]{1,64}$")

_INVOCATION_ONLY = frozenset({"command", "command_prefix", "has_option", "arg_matches"})
_ACTION_ONLY = frozenset(
    {
        "tool",
        "action_matches",
        "has_parse_warning",
        "provider",
        "any_invocation",
        "all_invocations",
        "shapes",
        "write_path_matches",
        "read_path_matches",
    }
)


def _string_list(raw: object, where: str) -> tuple[str, ...]:
    if isinstance(raw, str):
        return (raw,)
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{where}: must be a non-empty string or list of strings")
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item == "":
            raise ValueError(f"{where}: entries must be non-empty strings")
        values.append(item)
    return tuple(values)


def _bool_value(raw: object, where: str) -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"{where}: must be a boolean")
    return raw


def _regex_list(raw: object, where: str) -> tuple[re.Pattern[str], ...]:
    values = _string_list(raw, where)
    patterns: list[re.Pattern[str]] = []
    for value in values:
        try:
            patterns.append(re.compile(value))
        except re.error as exc:
            raise ValueError(f"{where}: invalid regex {value!r}: {exc}") from exc
    return tuple(patterns)


def _compile_provider(raw: object, where: str) -> _Provider:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: must map provider name to field expectations")
    expected: dict[str, Mapping[str, JsonValue]] = {}
    for provider_name, fields_raw in cast(dict[str, object], raw).items():
        if not isinstance(provider_name, str) or not provider_name:
            raise ValueError(f"{where}: provider name must be a non-empty string")
        try:
            fields = require_object(fields_raw, f"{where}.{provider_name}")
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        expected[provider_name] = fields
    return _Provider(expected=expected)


def _compile_condition(raw: object, scope: str, where: str) -> _Cond:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: condition must be a mapping")
    data = cast(dict[str, object], raw)
    if len(data) != 1:
        raise ValueError(f"{where}: condition must have exactly one key")
    key, value = next(iter(data.items()))
    child = f"{where}.{key}"
    if key == "all":
        if not isinstance(value, list) or not value:
            raise ValueError(f"{child}: must be a non-empty list")
        return _All(
            items=tuple(
                _compile_condition(item, scope, f"{child}[{index}]")
                for index, item in enumerate(value)
            )
        )
    if key == "any":
        if not isinstance(value, list) or not value:
            raise ValueError(f"{child}: must be a non-empty list")
        return _Any(
            items=tuple(
                _compile_condition(item, scope, f"{child}[{index}]")
                for index, item in enumerate(value)
            )
        )
    if key == "not":
        return _Not(item=_compile_condition(value, scope, child))
    if key in _INVOCATION_ONLY:
        if scope != "invocation":
            raise ValueError(
                f"{child}: only valid inside any_invocation/all_invocations"
            )
    elif key in _ACTION_ONLY:
        if scope != "action":
            raise ValueError(f"{child}: only valid at action scope")
    if key == "any_invocation":
        return _AnyInvocation(item=_compile_condition(value, "invocation", child))
    if key == "all_invocations":
        return _AllInvocations(item=_compile_condition(value, "invocation", child))
    if key == "tool":
        return _Tool(values=_string_list(value, child))
    if key == "command":
        return _Command(values=_string_list(value, child))
    if key == "command_prefix":
        return _CommandPrefix(values=_string_list(value, child))
    if key == "has_option":
        return _HasOption(words=_string_list(value, child))
    if key == "arg_matches":
        return _ArgMatches(patterns=_regex_list(value, child))
    if key == "action_matches":
        return _ActionMatches(patterns=_regex_list(value, child))
    if key == "classification":
        return _Classification(values=_string_list(value, child))
    if key == "risk":
        return _Risk(values=_string_list(value, child))
    if key == "has_parse_warning":
        return _HasParseWarning(expected=_bool_value(value, child))
    if key == "has_sensitive_path":
        return _HasSensitivePath(expected=_bool_value(value, child))
    if key == "env_assignments":
        return _EnvAssignments(expected=_bool_value(value, child))
    if key == "env_matches":
        return _EnvMatches(patterns=_regex_list(value, child))
    if key == "relative_program":
        return _RelativeProgram(expected=_bool_value(value, child))
    if key == "provider":
        return _compile_provider(value, child)
    if key == "shapes":
        return _Shapes(values=_string_list(value, child))
    if key == "write_path_matches":
        return _WritePathMatches(patterns=_regex_list(value, child))
    if key == "read_path_matches":
        return _ReadPathMatches(patterns=_regex_list(value, child))
    raise ValueError(f"{where}: unknown condition {key!r}")


# ---------------------------------------------------------------------------
# Compiled rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyRule:
    rule_id: str
    priority: int
    condition: _Cond
    decision: Decision
    reason: str
    category: str
    source: str
    file: str


@dataclass(frozen=True)
class PolicySet:
    rules: tuple[PolicyRule, ...]


_ALLOWED_RULE_KEYS = frozenset(
    {"id", "priority", "when", "decision", "reason", "category", "disabled"}
)


def _compile_rule(raw: object, source: str, file: str, where: str) -> PolicyRule | None:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: rule must be a mapping")
    data = cast(dict[str, object], raw)
    unknown = sorted(set(data) - _ALLOWED_RULE_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown key(s): {', '.join(unknown)}")
    rule_id = data.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise ValueError(f"{where}: 'id' must be a non-empty string")
    disabled = data.get("disabled", False)
    if not isinstance(disabled, bool):
        raise ValueError(f"{where}: 'disabled' must be a boolean")
    if disabled:
        return None
    priority = data.get("priority", 0)
    if not isinstance(priority, int) or isinstance(priority, bool):
        raise ValueError(f"{where}: 'priority' must be an integer")
    decision_raw = data.get("decision")
    if not isinstance(decision_raw, str):
        raise ValueError(f"{where}: 'decision' must be a string")
    try:
        decision = Decision(decision_raw)
    except ValueError as exc:
        raise ValueError(f"{where}: unknown decision {decision_raw!r}") from exc
    reason = data.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError(f"{where}: 'reason' must be a string")
    category = data.get("category", "")
    if not isinstance(category, str):
        raise ValueError(f"{where}: 'category' must be a string")
    if decision == Decision.BLOCK and not _CATEGORY_RE.match(category):
        raise ValueError(
            f"{where}: block rules require 'category' matching [A-Za-z0-9 &_-]{{1,64}}"
        )
    try:
        condition = _compile_condition(data.get("when"), "action", f"{where}.when")
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc
    return PolicyRule(
        rule_id=rule_id,
        priority=priority,
        condition=condition,
        decision=decision,
        reason=reason or rule_id,
        category=category,
        source=source,
        file=file,
    )


def _disabled_rule_ids(raw: object, where: str) -> list[str]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: rule must be a mapping")
    data = cast(dict[str, object], raw)
    if data.get("disabled") is not True:
        return []
    unknown = sorted(set(data) - _ALLOWED_RULE_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown key(s): {', '.join(unknown)}")
    rule_id = data.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise ValueError(f"{where}: disabled rule needs a non-empty 'id'")
    return [rule_id]


def _policy_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.yaml"))


def load_policy(directories: Sequence[tuple[str, Path]]) -> PolicySet:
    """Load and merge ``policy/*.yaml``; later files replace rules by ``id``."""
    merged: dict[str, PolicyRule] = {}
    for source, directory in directories:
        for path in _policy_files(directory):
            try:
                raw_text = path.read_text(encoding="utf-8")
                loaded: object = yaml.safe_load(raw_text)
            except (OSError, UnicodeError, yaml.YAMLError) as exc:
                raise PolicyConfigError(source, path.name, str(exc)) from exc
            if not isinstance(loaded, dict):
                raise PolicyConfigError(
                    source, path.name, "top level must be a mapping"
                )
            document = cast(dict[str, object], loaded)
            unknown = sorted(set(document) - {"version", "rules"})
            if unknown:
                raise PolicyConfigError(
                    source,
                    path.name,
                    f"unknown top-level key(s): {', '.join(unknown)}",
                )
            rules_raw = document.get("rules")
            if not isinstance(rules_raw, list):
                raise PolicyConfigError(source, path.name, "'rules' must be a list")
            seen_in_file: set[str] = set()
            for index, raw_rule in enumerate(rules_raw):
                where = f"rule #{index}"
                try:
                    disabled_ids = _disabled_rule_ids(raw_rule, where)
                except ValueError as exc:
                    raise PolicyConfigError(source, path.name, str(exc)) from exc
                if disabled_ids:
                    for rule_id in disabled_ids:
                        merged.pop(rule_id, None)
                    continue
                try:
                    rule = _compile_rule(raw_rule, source, path.name, where)
                except ValueError as exc:
                    raise PolicyConfigError(source, path.name, str(exc)) from exc
                if rule is None:
                    continue
                if rule.rule_id in seen_in_file:
                    raise PolicyConfigError(
                        source, path.name, f"duplicate rule id {rule.rule_id!r}"
                    )
                seen_in_file.add(rule.rule_id)
                merged[rule.rule_id] = rule
    rules = sorted(merged.values(), key=lambda item: (-item.priority, item.rule_id))
    return PolicySet(rules=tuple(rules))


def policy_files(directories: Sequence[tuple[str, Path]]) -> list[Path]:
    files: list[Path] = []
    for _, directory in directories:
        files.extend(_policy_files(directory))
    return files


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _has_option(argv: Sequence[str], word: str) -> bool:
    for token in argv:
        if token == word:
            return True
        if word.startswith("--") and token.startswith(word + "="):
            return True
    return False


def _matches_any(text: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def _eval_invocation(cond: _Cond, inv: InvocationFacts, facts: Facts) -> bool:
    if isinstance(cond, _All):
        return all(_eval_invocation(item, inv, facts) for item in cond.items)
    if isinstance(cond, _Any):
        return any(_eval_invocation(item, inv, facts) for item in cond.items)
    if isinstance(cond, _Not):
        return not _eval_invocation(cond.item, inv, facts)
    if isinstance(cond, _Command):
        return bool(inv.command) and inv.command[0] in cond.values
    if isinstance(cond, _CommandPrefix):
        return inv.command[: len(cond.values)] == cond.values
    if isinstance(cond, _HasOption):
        return any(_has_option(inv.argv, word) for word in cond.words)
    if isinstance(cond, _ArgMatches):
        return any(_matches_any(token, cond.patterns) for token in inv.argv)
    if isinstance(cond, _Classification):
        return inv.classification in cond.values
    if isinstance(cond, _Risk):
        return inv.risk in cond.values
    if isinstance(cond, _EnvAssignments):
        return bool(inv.env_assignments) is cond.expected
    if isinstance(cond, _EnvMatches):
        return any(_matches_any(name, cond.patterns) for name in inv.env_assignments)
    if isinstance(cond, _RelativeProgram):
        return inv.relative_program is cond.expected
    if isinstance(cond, _HasSensitivePath):
        return bool(inv.sensitive_paths) is cond.expected
    return False


def _provider_matches(
    expected: Mapping[str, Mapping[str, JsonValue]],
    actual: Mapping[str, Mapping[str, JsonValue]],
) -> bool:
    for name, fields in expected.items():
        found = actual.get(name)
        if found is None:
            return False
        for field, value in fields.items():
            if field not in found or found[field] != value:
                return False
    return True


def eval_condition(cond: _Cond, facts: Facts) -> bool:
    if isinstance(cond, _All):
        return all(eval_condition(item, facts) for item in cond.items)
    if isinstance(cond, _Any):
        return any(eval_condition(item, facts) for item in cond.items)
    if isinstance(cond, _Not):
        return not eval_condition(cond.item, facts)
    if isinstance(cond, _AnyInvocation):
        return any(_eval_invocation(cond.item, inv, facts) for inv in facts.invocations)
    if isinstance(cond, _AllInvocations):
        if not facts.invocations:
            return False
        return all(_eval_invocation(cond.item, inv, facts) for inv in facts.invocations)
    if isinstance(cond, _Tool):
        return facts.tool in cond.values
    if isinstance(cond, _ActionMatches):
        return _matches_any(facts.action_text, cond.patterns)
    if isinstance(cond, _Classification):
        return facts.classification in cond.values
    if isinstance(cond, _Risk):
        return facts.risk in cond.values
    if isinstance(cond, _HasParseWarning):
        return bool(facts.parse_warnings) is cond.expected
    if isinstance(cond, _HasSensitivePath):
        return facts.has_sensitive_path is cond.expected
    if isinstance(cond, _EnvAssignments):
        return bool(facts.env_assignments) is cond.expected
    if isinstance(cond, _EnvMatches):
        return any(_matches_any(name, cond.patterns) for name in facts.env_assignments)
    if isinstance(cond, _RelativeProgram):
        return facts.relative_program is cond.expected
    if isinstance(cond, _Provider):
        return _provider_matches(cond.expected, facts.providers)
    if isinstance(cond, _Shapes):
        return any(shape in cond.values for shape in facts.shapes)
    if isinstance(cond, _WritePathMatches):
        return any(_matches_any(path, cond.patterns) for path in facts.write_paths)
    if isinstance(cond, _ReadPathMatches):
        return any(_matches_any(path, cond.patterns) for path in facts.read_paths)
    return False


def evaluate_policy(policy: PolicySet, facts: Facts) -> tuple[RuleDecision, ...]:
    """Return every matching rule, ordered by priority (highest first)."""
    matched: list[RuleDecision] = []
    for rule in policy.rules:
        if eval_condition(rule.condition, facts):
            matched.append(
                RuleDecision(
                    rule_id=rule.rule_id,
                    priority=rule.priority,
                    decision=rule.decision,
                    reason=rule.reason,
                    category=rule.category,
                )
            )
    return tuple(matched)


def choose_decision(matched: Sequence[RuleDecision]) -> RuleDecision:
    """Pick the worst matching decision; ties prefer higher priority then id."""
    if not matched:
        return RuleDecision(
            rule_id="default-escalate",
            priority=0,
            decision=Decision.ESCALATE,
            reason="no policy rule matched",
            category="",
        )
    worst = worst_decision(item.decision for item in matched)
    candidates = [item for item in matched if item.decision == worst]
    return sorted(candidates, key=lambda item: (-item.priority, item.rule_id))[0]
