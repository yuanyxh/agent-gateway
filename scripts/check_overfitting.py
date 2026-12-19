#!/usr/bin/env python3
"""Detect overfitting patterns in source, prompts, tests, scripts and docs.

Checks are deterministic: personal paths, private terms and fitted numbers are
detected structurally or from local configuration, never from hardcoded user
data in this file.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

ALLOW_RE = re.compile(r"overfit-allow:\s*\S+")
PERSONAL_PATH_RE = re.compile(
    r"(?:/Users/(?!user\b|example\b|shared\b|runner\b|demo\b|yourname\b)[A-Za-z0-9._-]+/"
    r"|[A-Za-z]:\\\\Users\\\\[^\\\s]+"
    r"|(?:~|\$HOME)/Documents/(?!demo-workspace(?:/|\b))"
    r"|(?:~|\$HOME)/\.config/utility)"
)
MODEL_RE = re.compile(
    r"\b(?:gpt-[0-9][A-Za-z0-9._-]*|claude-(?:sonnet|opus|haiku|fable|3|4|5)"
    r"[A-Za-z0-9._-]*|deepseek-[a-z0-9._-]+|gemini-[0-9][A-Za-z0-9._-]*"
    r"|qwen[0-9A-Za-z._-]*|llama[0-9A-Za-z._-]*|MiniLM|bge-reranker|Xenova"
    r"|jinaai/[A-Za-z0-9._-]+|sentence-transformers/[A-Za-z0-9._-]+)\b"
)
PROMPT_ENUM_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(category|slot|polarity|types?|kind)\s*[:：]\s*[^\n]*\|[^\n]*$",
    re.M,
)
PROMPT_INLINE_ENUM_RE = re.compile(
    r'"(?:type|category|slot|polarity|kind)"\s*:\s*"[^"\n]*\|[^"\n]*"'
)
FITTED_NUMBER_RE = re.compile(
    r"(?:默认|默认值|阈值|门槛|floor|threshold|minScore|min_score|maxChars|max_chars)"
    r"[^\n]{0,24}\b0?\.\d{2,}\b",
    re.I,
)
TRUNCATION_RE = re.compile(
    r"(?:\[\s*:[A-Za-z_0-9]+\s*\]|\.prefix\(\s*\d|\[:\s*\d+\s*\])"
)
SLICE_RE = re.compile(r"\[\s*:\s*([A-Za-z_][A-Za-z_0-9.]*|\d+)\s*\]")
LIMIT_BOUND_RE = re.compile(
    r"limit|max|cap|budget|top|keep|count|size|chars|bytes|tokens|days|members|"
    r"facts|related|candidates|items|results|rows|entries|rules|preview|snippet|"
    r"head|width|window|page|ceil",
    re.I,
)
DATA_TARGET_RE = re.compile(
    r"\b(?:items|results|rows|entries|facts|memories|related|candidates|pairs|"
    r"sequences|ordered|rest|out|kept|samples|groups|matches|records|content|"
    r"body|text|data|line|lines|head)\b",
    re.I,
)
SKIP_SLICE_LINE_RE = re.compile(
    r"logger\.|write_error_log|print\(|strftime|isoformat|uuid|\.hex|digest|hash|"
    r"encode\(|status_code|resp\.text|\berr\[|\bout\[",
    re.I,
)
CONTINUATION_RE = re.compile(
    r"truncat|next_cursor|cursor|continu|has_more|remaining|next_page|offset|"
    r"batch|chunk|resume|budget_exhausted|剩余|续",
    re.I,
)
HISTORICAL_PATHS = (
    ".agent/plans/",
    ".agent/decisions.md",
    ".agent/lessons.md",
    ".agent/memory/",
)
MODEL_WHITELIST_CONTRACT = "scripts/overfitting-whitelist.json"
CONFIG_EXT = {".json", ".yaml", ".yml", ".toml"}

TEXT_EXT = {
    ".py",
    ".swift",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".sh",
    ".txt",
    ".toml",
    ".jsonl",
    ".mjs",
    ".js",
    ".ts",
}
SKIP_DIRS = {".git", ".build", "node_modules", "__pycache__", ".venv", "dist"}
TEST_MARKERS = ("/tests/", "/test/", "/examples/")
SOURCE_MARKERS = ("/src/", "/scripts/")
SCRIPT_MARKERS = ("/scripts/",)
SELF_NAME = "check_overfitting.py"


@dataclass
class Finding:
    severity: str
    kind: str
    path: str
    line: int
    message: str


@dataclass
class ScanReport:
    findings: list[Finding] = field(default_factory=list)
    files: int = 0

    def add(self, severity: str, kind: str, path: str, line: int, message: str) -> None:
        self.findings.append(Finding(severity, kind, path, line, message))


def load_private_terms() -> list[str]:
    path = os.environ.get(
        "GATEWAY_OVERFITTING_DENYLIST",
        os.path.expanduser("/Users/demo-user/.config/utility/overfitting-denylist.txt"),
    )
    terms: list[str] = []
    env_terms = os.environ.get("GATEWAY_OVERFITTING_TERMS", "")
    if env_terms:
        terms.extend(t.strip() for t in env_terms.split(",") if t.strip())
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as handle:
            for raw in handle:
                term = raw.strip()
                if term and not term.startswith("#"):
                    terms.append(term)
    return sorted(set(terms), key=len, reverse=True)


def tracked_files(repo: str) -> list[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", repo, "ls-files", "-co", "--exclude-standard"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        out = ""
    if out:
        files = [os.path.join(repo, f) for f in out.splitlines() if f]
    else:
        files = []
        for root, dirs, names in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            files.extend(os.path.join(root, n) for n in names)
    result = []
    for path in files:
        if not os.path.isfile(path):
            continue
        if any(part in SKIP_DIRS for part in path.split(os.sep)):
            continue
        if os.path.splitext(path)[1].lower() not in TEXT_EXT:
            continue
        result.append(path)
    return sorted(result)


def is_prompt(path: str) -> bool:
    norm = path.replace(os.sep, "/")
    return "/prompts/" in norm or "/prompt/" in norm


def is_test_or_example(path: str) -> bool:
    norm = path.replace(os.sep, "/")
    return any(m in norm for m in TEST_MARKERS)


def is_script(path: str) -> bool:
    norm = path.replace(os.sep, "/")
    return any(m in norm for m in SCRIPT_MARKERS)


def is_source(path: str) -> bool:
    norm = path.replace(os.sep, "/")
    return any(m in norm for m in SOURCE_MARKERS)


def allow_prev_or_same(lines: list[str], idx: int) -> bool:
    return 0 <= idx < len(lines) and bool(ALLOW_RE.search(lines[idx]))


def load_model_whitelist(repo: str) -> dict[str, str]:
    path = os.path.join(repo, MODEL_WHITELIST_CONTRACT)
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return {}
    paths = loaded.get("paths") if isinstance(loaded, dict) else None
    if not isinstance(paths, dict):
        return {}
    result = {}
    for key, value in paths.items():
        norm = str(key).replace(os.sep, "/")
        while norm.startswith("./"):
            norm = norm[2:]
        result[norm] = str(value or "")
    return result


def _strip_comment(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("#"):
        return ""
    if " #" in line:
        return line.split(" #", 1)[0]
    return line


def scan_file(repo: str, path: str, terms: list[str], report: ScanReport) -> None:
    rel = os.path.relpath(path, repo)
    if os.path.basename(path) == SELF_NAME:
        return
    norm = rel.replace(os.sep, "/")
    if any(norm.startswith(prefix) for prefix in HISTORICAL_PATHS):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (UnicodeDecodeError, OSError):
        return
    report.files += 1
    lines = text.splitlines()
    prompt = is_prompt(path)
    testish = is_test_or_example(path)
    script = is_script(path)
    source = is_source(path) and not script and not testish
    configish = (
        not prompt
        and not testish
        and not script
        and os.path.splitext(path)[1].lower() in CONFIG_EXT
    )
    whitelist = load_model_whitelist(repo)
    for idx, line in enumerate(lines, start=1):
        if PERSONAL_PATH_RE.search(line):
            report.add(
                "P0",
                "personal-path",
                rel,
                idx,
                "personal absolute or legacy host path in tracked file",
            )
        for term in terms:
            if term in line:
                report.add(
                    "P0",
                    "private-term",
                    rel,
                    idx,
                    f"private term from local denylist: {term}",
                )
        model_text = _strip_comment(line) if (source or configish) else line
        model_match = MODEL_RE.search(model_text)
        if model_match and prompt:
            report.add(
                "P0",
                "model-in-prompt",
                rel,
                idx,
                "model/vendor name hardcoded in prompt",
            )
        if allow_prev_or_same(lines, idx - 1):
            continue
        if model_match:
            if testish:
                report.add(
                    "P1",
                    "model-in-test",
                    rel,
                    idx,
                    "model/vendor name hardcoded in test/example",
                )
            elif script:
                report.add(
                    "P2",
                    "model-in-script",
                    rel,
                    idx,
                    "model/vendor name hardcoded in script default",
                )
            elif source or configish:
                if norm not in whitelist:
                    kind = "model-in-source" if source else "model-in-config"
                    report.add(
                        "P2",
                        kind,
                        rel,
                        idx,
                        "model/vendor name hardcoded outside whitelist contract",
                    )
    if prompt:
        for match in PROMPT_ENUM_RE.finditer(text):
            line_no = text[: match.start()].count("\n") + 1
            if allow_prev_or_same(lines, line_no - 1):
                continue
            report.add(
                "P1",
                "closed-enum-prompt",
                rel,
                line_no,
                "closed category/slot/type enum in prompt",
            )
        for match in PROMPT_INLINE_ENUM_RE.finditer(text):
            line_no = text[: match.start()].count("\n") + 1
            if allow_prev_or_same(lines, line_no - 1):
                continue
            report.add(
                "P1",
                "closed-enum-prompt",
                rel,
                line_no,
                "inline closed enum in prompt",
            )
        for match in re.finditer(r"^\s*[^\n]*?\b(0?\.\d{2,})\b[^\n]*$", text, re.M):
            line_no = text[: match.start()].count("\n") + 1
            if FITTED_NUMBER_RE.search(match.group(0)):
                if allow_prev_or_same(lines, line_no - 1):
                    continue
                report.add(
                    "P2",
                    "fitted-number-prompt",
                    rel,
                    line_no,
                    "numeric threshold baked into prompt",
                )
    if rel.endswith((".md",)) and not prompt:
        for idx, line in enumerate(lines, start=1):
            if FITTED_NUMBER_RE.search(line) and not allow_prev_or_same(lines, idx - 1):
                if "标定" in line or "calibrat" in line.lower():
                    continue
                report.add(
                    "P2",
                    "fitted-number-doc",
                    rel,
                    idx,
                    "fitted numeric threshold written into doc",
                )
    if source and path.endswith(".py"):
        scan_truncation(rel, text, lines, report)


def scan_truncation(rel: str, text: str, lines: list[str], report: ScanReport) -> None:
    suspicious = ("summarize", "retrieval", "memory", "mcp", "read", "search")
    if not any(part in rel for part in suspicious):
        return
    func_re = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\(")
    starts = [i for i, line in enumerate(lines) if func_re.match(line)]
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        block_lines = lines[start:end]
        block = "\n".join(block_lines)
        if not TRUNCATION_RE.search(block):
            continue
        if CONTINUATION_RE.search(block):
            continue
        sig_text = "\n".join(block_lines[:8])
        explicit_params = set(
            re.findall(r"\b(limit|cap|width|max_[A-Za-z_0-9]+|top_k)\b", sig_text)
        )
        suspicious = False
        for offset, line in enumerate(block_lines):
            if allow_prev_or_same(block_lines, offset):
                continue
            if SKIP_SLICE_LINE_RE.search(line):
                continue
            match = SLICE_RE.search(line)
            if not match:
                continue
            bound = match.group(1).split(".")[-1]
            if bound in explicit_params:
                continue
            before = line[: match.start()]
            if re.search(r"\brow\s*$", before) and bound.isdigit():
                continue
            if LIMIT_BOUND_RE.search(bound) or (
                DATA_TARGET_RE.search(before)
                and (bound.isdigit() or LIMIT_BOUND_RE.search(line))
            ):
                suspicious = True
                break
        if not suspicious:
            continue
        name = func_re.match(lines[start]).group(2)
        report.add(
            "P2",
            "truncation-no-continuation",
            rel,
            start + 1,
            f"function {name} slices/truncates without continuation marker",
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", action="append", default=[])
    parser.add_argument("--max-print", type=int, default=200)
    args = parser.parse_args()
    repos = args.repo or [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
    terms = load_private_terms()
    if not terms:
        print("[overfitting] note: no private denylist configured", file=sys.stderr)
    failed = False
    for repo in repos:
        repo = os.path.abspath(repo)
        report = ScanReport()
        for path in tracked_files(repo):
            scan_file(repo, path, terms, report)
        counts: dict[str, int] = {}
        for finding in report.findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        for finding in report.findings[: args.max_print]:
            print(
                f"[overfitting] {finding.severity} {finding.kind} "
                f"{finding.path}:{finding.line} — {finding.message}",
                file=sys.stderr,
            )
        if len(report.findings) > args.max_print:
            print(
                f"[overfitting] ... {len(report.findings) - args.max_print} more",
                file=sys.stderr,
            )
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "clean"
        print(
            f"[overfitting] {repo}: {report.files} files, "
            f"{len(report.findings)} findings ({summary})"
        )
        if report.findings:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
