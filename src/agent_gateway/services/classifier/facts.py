"""Extract typed facts for one action using bash-classify and tree-sitter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from bash_classify import CommandDatabase, classify_expression
from bash_classify.models import CommandResult, InnerCommandResult, SensitiveHit
from bash_classify.rules import Rule, match_expression

from agent_gateway.core.types import JsonValue
from agent_gateway.services.classifier.models import (
    ActionInput,
    Facts,
    InvocationFacts,
    ParseStatus,
)
from agent_gateway.services.classifier.providers import (
    LoadedProvider,
    accept_provider_facts,
)
from agent_gateway.services.classifier.shell_ast import collect_env_assignments


def _sensitive_tokens(hits: Sequence[SensitiveHit]) -> tuple[str, ...]:
    tokens: list[str] = []
    for hit in hits:
        token = hit.token
        if token and token not in tokens:
            tokens.append(token)
    return tuple(tokens)


def _program_name(argv: Sequence[str], command: Sequence[str]) -> str:
    if argv:
        return argv[0]
    if command:
        return command[0]
    return ""


def _relative_program(program: str) -> bool:
    return "/" in program and not program.startswith("/")


def _invocation_facts(
    index: int,
    cmd: CommandResult | InnerCommandResult,
    env_assignments: tuple[str, ...],
) -> InvocationFacts:
    program = _program_name(cmd.argv, cmd.command)
    reason = getattr(cmd, "classification_reason", None) or cmd.matched_rule or ""
    return InvocationFacts(
        index=index,
        command=tuple(cmd.command),
        program=program,
        argv=tuple(cmd.argv),
        classification=cmd.classification.value,
        risk=cmd.risk.value,
        reason=reason,
        env_assignments=env_assignments,
        sensitive_paths=_sensitive_tokens(cmd.sensitive_paths),
        write_paths=tuple(cmd.write_paths or ()),
        read_paths=tuple(getattr(cmd, "read_paths", None) or ()),
        relative_program=_relative_program(program),
    )


def _flatten_invocations(
    cmd: CommandResult | InnerCommandResult,
    env_assignments: tuple[str, ...],
    out: list[InvocationFacts],
    sensitive: list[SensitiveHit],
    depth: int = 0,
) -> None:
    out.append(_invocation_facts(len(out), cmd, env_assignments))
    sensitive.extend(cmd.sensitive_paths)
    if depth >= 16:
        return
    for inner in cmd.inner_commands:
        _flatten_invocations(inner, env_assignments, out, sensitive, depth + 1)


def _run_providers(
    action: ActionInput, providers: Sequence[LoadedProvider]
) -> dict[str, Mapping[str, JsonValue]]:
    results: dict[str, Mapping[str, JsonValue]] = {}
    for provider in providers:
        try:
            raw = provider.extract(action, provider.options)
            results[provider.name] = accept_provider_facts(provider.name, raw)
        except Exception as exc:  # noqa: BLE001 - provider faults must not break the proxy
            results[provider.name] = {
                "error": True,
                "reason": type(exc).__name__,
            }
    return results


class FactsExtractor:
    """Turn an ``ActionInput`` into ``Facts``; never makes a policy decision."""

    def __init__(
        self,
        database: CommandDatabase,
        shapes: Sequence[Rule],
        providers: Sequence[LoadedProvider],
    ):
        self._database = database
        self._shapes = tuple(shapes)
        self._providers = tuple(providers)

    def _match_shapes(self, text: str, parse_warnings: list[str]) -> tuple[str, ...]:
        if not self._shapes:
            return ()
        try:
            matched = match_expression(text, self._shapes, self._database)
        except Exception:  # noqa: BLE001 - shape matching is optional enrichment
            parse_warnings.append("shape_match_failed")
            return ()
        names: list[str] = []
        for match in matched.matches:
            if match.rule not in names:
                names.append(match.rule)
        for warning in matched.parse_warnings:
            if warning not in parse_warnings:
                parse_warnings.append(warning)
        return tuple(names)

    def extract(self, action: ActionInput) -> Facts:
        providers = _run_providers(action, self._providers)
        if action.tool != "Bash":
            return Facts(
                tool=action.tool,
                action_text=action.text,
                classification="TOOL",
                risk="UNKNOWN",
                parse_status=ParseStatus.OK,
                parse_warnings=(),
                invocations=(),
                env_assignments=(),
                sensitive_paths=(),
                write_paths=(),
                read_paths=(),
                shapes=(),
                providers=providers,
            )
        try:
            result = classify_expression(action.text, database=self._database)
        except Exception:  # noqa: BLE001 - parser failures escalate, never allow
            return Facts(
                tool=action.tool,
                action_text=action.text,
                classification="UNKNOWN",
                risk="HIGH",
                parse_status=ParseStatus.UNAVAILABLE,
                parse_warnings=("classify_failed",),
                invocations=(),
                env_assignments=(),
                sensitive_paths=(),
                write_paths=(),
                read_paths=(),
                shapes=(),
                providers=providers,
            )
        parse_warnings = list(result.parse_warnings)
        try:
            env_assignments = collect_env_assignments(action.text)
        except Exception:  # noqa: BLE001 - AST failure downgrades to warning
            env_assignments = ()
            parse_warnings.append("env_ast_failed")
        shapes = self._match_shapes(action.text, parse_warnings)
        invocations_list: list[InvocationFacts] = []
        sensitive_hits: list[SensitiveHit] = list(result.sensitive_paths)
        for cmd in result.commands:
            _flatten_invocations(cmd, env_assignments, invocations_list, sensitive_hits)
        invocations = tuple(invocations_list)
        status = ParseStatus.WARNING if parse_warnings else ParseStatus.OK
        return Facts(
            tool=action.tool,
            action_text=action.text,
            classification=result.classification.value,
            risk=result.risk.value,
            parse_status=status,
            parse_warnings=tuple(parse_warnings),
            invocations=invocations,
            env_assignments=env_assignments,
            sensitive_paths=_sensitive_tokens(sensitive_hits),
            write_paths=tuple(result.write_paths),
            read_paths=tuple(result.read_paths),
            shapes=shapes,
            providers=providers,
        )
