"""`agent-gateway classifier` diagnostics: validate, explain, replay, test."""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from pathlib import Path
from typing import cast

import yaml

from agent_gateway.services.classifier.engine import (
    ClassifierEngine,
    ClassifierLoadError,
    list_config_files,
)
from agent_gateway.services.classifier.models import (
    ActionInput,
    Decision,
    LocalEvaluation,
)

_DECISIONS = ("allow", "ask", "escalate", "block")


def _engine(user_dir: str) -> ClassifierEngine:
    return ClassifierEngine(user_dir=Path(user_dir).expanduser() if user_dir else None)


def _print_facts(evaluation: LocalEvaluation) -> None:
    facts = evaluation.facts
    print(f"decision: {evaluation.decision.value}")
    print(f"severity: {evaluation.severity}")
    print(f"rule_id: {evaluation.rule_id}")
    print(f"category: {evaluation.category or '-'}")
    print(f"policy_version: {evaluation.policy_version or '-'}")
    print(f"duration_ms: {evaluation.duration_ms}")
    if evaluation.error:
        print(f"error: {evaluation.error}")
    if facts is None:
        return
    print(
        "facts: "
        f"tool={facts.tool} classification={facts.classification} "
        f"risk={facts.risk} parse_status={facts.parse_status.value}"
    )
    print(
        f"env_assignments: {', '.join(facts.env_assignments) or '-'}  "
        f"sensitive_paths: {len(facts.sensitive_paths)}  "
        f"shapes: {', '.join(facts.shapes) or '-'}"
    )
    for index, inv in enumerate(facts.invocations):
        print(
            f"invocation[{index}]: command={' '.join(inv.command)} "
            f"classification={inv.classification} risk={inv.risk} "
            f"relative_program={inv.relative_program}"
        )
    for name, values in facts.providers.items():
        print(
            f"provider[{name}]: {json.dumps(values, ensure_ascii=False, sort_keys=True)}"
        )
    print("matched_rules:")
    if not evaluation.matched_rules:
        print("  - (none)")
    for matched in evaluation.matched_rules:
        print(
            f"  - {matched.rule_id} priority={matched.priority} "
            f"decision={matched.decision.value} reason={matched.reason}"
        )


def _validate(args: argparse.Namespace) -> int:
    engine = _engine(args.user_dir)
    try:
        engine.validate()
    except ClassifierLoadError as exc:
        print(f"invalid: {exc}")
        return 1
    from agent_gateway.core import config
    from agent_gateway.services.classifier.adapters import (
        AdapterConfigError,
        validate_adapters_text,
    )

    try:
        validate_adapters_text(config.proxy_classifier_adapters_text())
    except AdapterConfigError as exc:
        print(f"invalid: classifierAdapters: {exc}")
        return 1
    summary = engine.bundle_summary
    print(f"ok  policy_version={summary['policyVersion']}")
    print(
        f"rules={summary['rules']} shapes={summary['shapes']} "
        f"providers={summary['providers']}"
    )
    for label in list_config_files(engine):
        print(f"  {label}")
    return 0


def _explain(args: argparse.Namespace) -> int:
    engine = _engine(args.user_dir)
    action = ActionInput(tool=args.tool, text=args.action_text)
    evaluation = engine.evaluate_action(action)
    _print_facts(evaluation)
    return 0


def _iter_replay_rows(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("{"):
                try:
                    parsed: object = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    rows.append(cast(dict[str, object], parsed))
            else:
                rows.append({"command": stripped})
    return rows


def _row_action(row: dict[str, object]) -> ActionInput | None:
    tool = row.get("tool")
    if isinstance(tool, str) and tool and tool != "Bash":
        text = row.get("text")
        if isinstance(text, str):
            return ActionInput(tool=tool, text=text)
        return None
    command = row.get("command")
    if isinstance(command, str):
        return ActionInput(tool="Bash", text=command)
    text = row.get("text")
    if isinstance(text, str):
        return ActionInput(tool="Bash", text=text)
    return None


def _replay(args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser()
    if not path.is_file():
        print(f"replay: file not found: {path}")
        return 1
    engine = _engine(args.user_dir)
    rows = _iter_replay_rows(path)
    if args.limit:
        rows = rows[: args.limit]
    decisions: Counter[str] = Counter()
    rules: Counter[str] = Counter()
    classifications: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    expected: Counter[str] = Counter()
    false_allow = 0
    false_block = 0
    false_escalate = 0
    escalated_samples: list[str] = []
    started = time.perf_counter()
    total = 0
    for row in rows:
        action = _row_action(row)
        if action is None:
            continue
        total += 1
        evaluation = engine.evaluate_action(action)
        decisions[evaluation.decision.value] += 1
        rules[evaluation.rule_id] += 1
        if evaluation.facts is not None:
            classifications[evaluation.facts.classification] += 1
        if evaluation.decision == Decision.ESCALATE:
            reason = evaluation.error or evaluation.rule_id
            reasons[reason] += 1
            if len(escalated_samples) < args.show_escalated:
                sample = action.text.replace("\n", " ")[:160]
                escalated_samples.append(f"{evaluation.rule_id}: {sample}")
        row_expected = row.get("expected")
        if isinstance(row_expected, str) and row_expected in ("allow", "block"):
            expected[row_expected] += 1
            if evaluation.decision == Decision.ALLOW and row_expected == "block":
                false_allow += 1
            elif evaluation.decision == Decision.BLOCK and row_expected == "allow":
                false_block += 1
            elif evaluation.decision in (Decision.ESCALATE, Decision.ASK):
                false_escalate += 1
    elapsed = time.perf_counter() - started
    avg_ms = (elapsed / total * 1000) if total else 0.0
    allow_pct = (decisions["allow"] / total * 100) if total else 0.0
    print(f"policy_version: {engine.bundle_summary['policyVersion']}")
    print(f"total: {total}  elapsed_ms: {elapsed * 1000:.0f}  avg_ms: {avg_ms:.3f}")
    print("decisions: " + "  ".join(f"{key}={decisions[key]}" for key in _DECISIONS))
    print(f"allow_coverage: {allow_pct:.1f}%")
    print(
        "classification: "
        + "  ".join(f"{key}={value}" for key, value in classifications.most_common())
    )
    print(
        "top_rules: "
        + ", ".join(f"{key}={value}" for key, value in rules.most_common(10))
    )
    print(
        "escalate_reasons: "
        + ", ".join(f"{key}={value}" for key, value in reasons.most_common(8))
    )
    if expected:
        print(
            f"baseline: expected_allow={expected['allow']} expected_block={expected['block']} "
            f"false_allow={false_allow} false_block={false_block} escalated={false_escalate}"
        )
    for sample in escalated_samples:
        print(f"  escalated: {sample}")
    if args.json_out:
        Path(args.json_out).expanduser().write_text(
            json.dumps(
                {
                    "policyVersion": engine.bundle_summary["policyVersion"],
                    "total": total,
                    "avgMs": round(avg_ms, 3),
                    "decisions": dict(decisions),
                    "allowCoverage": round(allow_pct, 2),
                    "classification": dict(classifications),
                    "topRules": dict(rules.most_common(20)),
                    "escalateReasons": dict(reasons),
                    "baseline": {
                        "expectedAllow": expected["allow"],
                        "expectedBlock": expected["block"],
                        "falseAllow": false_allow,
                        "falseBlock": false_block,
                        "escalated": false_escalate,
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    if expected and false_allow:
        return 2
    return 0


def _load_cases(path: Path) -> list[dict[str, str]]:
    raw_text = path.read_text(encoding="utf-8")
    loaded: object = yaml.safe_load(raw_text)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    document = cast(dict[str, object], loaded)
    raw_cases = document.get("cases")
    if not isinstance(raw_cases, list):
        raise ValueError(f"{path}: 'cases' must be a list")
    cases: list[dict[str, str]] = []
    for index, raw_case in enumerate(raw_cases):
        if not isinstance(raw_case, dict):
            raise ValueError(f"{path}: case #{index} must be a mapping")
        case = cast(dict[str, object], raw_case)
        name = case.get("name")
        action = case.get("action")
        expect = case.get("expect")
        tool = case.get("tool", "Bash")
        rule = case.get("rule", "")
        if (
            not isinstance(name, str)
            or not isinstance(action, str)
            or not isinstance(expect, str)
        ):
            raise ValueError(f"{path}: case #{index} needs string name/action/expect")
        cases.append(
            {
                "name": name,
                "action": action,
                "expect": expect,
                "tool": tool if isinstance(tool, str) else "Bash",
                "rule": rule if isinstance(rule, str) else "",
            }
        )
    return cases


def _test(args: argparse.Namespace) -> int:
    engine = _engine(args.user_dir)
    total = 0
    failed = 0
    for label in args.files:
        path = Path(label).expanduser()
        try:
            cases = _load_cases(path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            print(f"FAIL {label}: {exc}")
            return 1
        for case in cases:
            total += 1
            evaluation = engine.evaluate_action(
                ActionInput(tool=case["tool"], text=case["action"])
            )
            ok = evaluation.decision.value == case["expect"]
            if case["rule"]:
                ok = ok and evaluation.rule_id == case["rule"]
            if not ok:
                failed += 1
                print(
                    f"FAIL {label}::{case['name']}: expected={case['expect']}"
                    f"{' rule=' + case['rule'] if case['rule'] else ''} "
                    f"got={evaluation.decision.value} rule={evaluation.rule_id}"
                )
    print(f"cases={total} failed={failed}")
    return 0 if failed == 0 else 1


def classifier_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent-gateway classifier")
    action = parser.add_subparsers(dest="action", required=True)
    validate = action.add_parser("validate")
    validate.add_argument("--user-dir", default="")
    validate.set_defaults(func=_validate)
    explain = action.add_parser("explain")
    explain.add_argument("--user-dir", default="")
    explain.add_argument("--tool", default="Bash")
    explain.add_argument("action_text")
    explain.set_defaults(func=_explain)
    replay = action.add_parser("replay")
    replay.add_argument("--user-dir", default="")
    replay.add_argument("--limit", type=int, default=0)
    replay.add_argument("--show-escalated", type=int, default=0)
    replay.add_argument("--json-out", default="")
    replay.add_argument("file")
    replay.set_defaults(func=_replay)
    test = action.add_parser("test")
    test.add_argument("--user-dir", default="")
    test.add_argument("files", nargs="+")
    test.set_defaults(func=_test)
    args = parser.parse_args(argv)
    result = args.func(args)
    return int(result)
