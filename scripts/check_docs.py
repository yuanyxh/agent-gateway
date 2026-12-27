#!/usr/bin/env python3
"""Validate documentation structure, links, bilingual symmetry and contract coverage."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
LANGUAGES = ("zh", "en")
ROOT_DOCS = ("README.md", "README.zh.md", "CLAUDE.md")

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
FENCE_RE = re.compile(r"^\s*```(.*)$")

ALLOWED_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")


def _strip_fragment(target: str) -> str:
    return target.split("#", 1)[0].strip()


def _doc_files() -> list[Path]:
    files: list[Path] = []
    for name in ROOT_DOCS:
        path = ROOT / name
        if path.is_file():
            files.append(path)
    for path in sorted(DOCS.rglob("*.md")):
        files.append(path)
    return files


def _check_markdown(path: Path, errors: list[str]) -> int:
    rel = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        errors.append(f"{rel}: missing trailing newline")
    lines = text.splitlines()
    headings: dict[str, int] = {}
    in_fence = False
    fence_lang = ""
    fence_start = 0
    h1_count = 0
    previous_level = 0
    previous_kind = "start"
    checked = 0
    for index, line in enumerate(lines, start=1):
        if line.rstrip() != line:
            errors.append(f"{rel}:{index}: trailing whitespace")
        fence_match = FENCE_RE.match(line)
        if fence_match:
            if not in_fence:
                in_fence = True
                fence_lang = fence_match.group(1).strip()
                fence_start = index
                if not fence_lang:
                    errors.append(f"{rel}:{index}: fenced code block has no language")
                if previous_kind not in ("start", "blank", "list", "text"):
                    errors.append(
                        f"{rel}:{index}: code fence needs a blank line before it"
                    )
                previous_kind = "fence"
            else:
                in_fence = False
                fence_lang = ""
            previous_level = 0
            continue
        if in_fence:
            continue
        if not line.strip():
            previous_kind = "blank"
            continue
        heading = HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            if level == 1:
                h1_count += 1
            if previous_level and level > previous_level + 1:
                errors.append(
                    f"{rel}:{index}: heading level skips from {previous_level} to {level}"
                )
            if title in headings:
                errors.append(
                    f"{rel}:{index}: duplicate heading '{title}' (first at {headings[title]})"
                )
            else:
                headings[title] = index
            if index > 1 and previous_kind != "blank":
                errors.append(f"{rel}:{index}: heading needs a blank line before it")
            previous_level = level
            previous_kind = "heading"
            continue
        if line.lstrip().startswith("|") and line.rstrip().endswith("|"):
            if previous_kind in ("heading", "text", "fence"):
                errors.append(f"{rel}:{index}: table needs a blank line before it")
            previous_kind = "table"
            continue
        if line.lstrip().startswith(("- ", "* ", "+ ")) or re.match(
            r"^\s*\d+\.\s", line
        ):
            if previous_kind in ("heading", "text", "fence", "table"):
                errors.append(f"{rel}:{index}: list needs a blank line before it")
            previous_kind = "list"
        else:
            if previous_kind in ("heading", "table") and line.strip():
                errors.append(
                    f"{rel}:{index}: content needs a blank line after heading or table"
                )
            previous_kind = "text"
        for match in LINK_RE.finditer(line):
            target = match.group(1).strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            if not target or target.startswith(ALLOWED_LINK_PREFIXES):
                continue
            clean = _strip_fragment(target)
            if not clean:
                continue
            resolved = (path.parent / clean).resolve()
            if not resolved.exists():
                errors.append(f"{rel}:{index}: broken link '{target}'")
        checked += 1
    if in_fence:
        errors.append(f"{rel}:{fence_start}: unclosed fenced code block ({fence_lang})")
    if h1_count != 1:
        errors.append(f"{rel}: expected exactly one H1, found {h1_count}")
    return checked


def _check_symmetry(errors: list[str]) -> None:
    zh = {p.relative_to(DOCS / "zh").as_posix() for p in (DOCS / "zh").rglob("*.md")}
    en = {p.relative_to(DOCS / "en").as_posix() for p in (DOCS / "en").rglob("*.md")}
    for name in sorted(zh - en):
        errors.append(f"docs/zh/{name}: missing English counterpart docs/en/{name}")
    for name in sorted(en - zh):
        errors.append(f"docs/en/{name}: missing Chinese counterpart docs/zh/{name}")


def _contains_all(path: Path, values: list[str], label: str, errors: list[str]) -> None:
    if not path.is_file():
        errors.append(f"{path.relative_to(ROOT).as_posix()}: missing required document")
        return
    text = path.read_text(encoding="utf-8")
    missing = [value for value in values if value not in text]
    if missing:
        sample = ", ".join(missing[:8])
        suffix = "" if len(missing) <= 8 else f" (+{len(missing) - 8} more)"
        errors.append(
            f"{path.relative_to(ROOT).as_posix()}: missing {label}: {sample}{suffix}"
        )


def _check_contract_coverage(errors: list[str]) -> None:
    tools = sorted(
        t["name"]
        for t in json.loads((ROOT / "contracts/tools.json").read_text())["tools"]
    )
    routes = sorted(
        {
            r["path"]
            for r in json.loads((ROOT / "contracts/api.json").read_text())["routes"]
        }
    )
    for lang in LANGUAGES:
        _contains_all(
            DOCS / lang / "reference/mcp-tools.md", tools, "MCP tool names", errors
        )
        _contains_all(
            DOCS / lang / "reference/rest-api.md", routes, "REST route paths", errors
        )


def _check_hub_links(errors: list[str]) -> None:
    for lang in LANGUAGES:
        hub = DOCS / lang / "README.md"
        if not hub.is_file():
            errors.append(
                f"{hub.relative_to(ROOT).as_posix()}: missing required document"
            )
            continue
        text = hub.read_text(encoding="utf-8")
        linked: set[Path] = set()
        for match in LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target or target.startswith(ALLOWED_LINK_PREFIXES):
                continue
            clean = _strip_fragment(target)
            if clean:
                linked.add((hub.parent / clean).resolve())
        for path in sorted((DOCS / lang).rglob("*.md")):
            if path != hub and path.resolve() not in linked:
                errors.append(
                    f"{path.relative_to(ROOT).as_posix()}: not linked from "
                    f"{hub.relative_to(ROOT).as_posix()}"
                )


def _check_readme_cross_links(errors: list[str]) -> None:
    cases = {
        "README.md": "docs/en/README.md",
        "README.zh.md": "docs/zh/README.md",
    }
    for name, expected in cases.items():
        path = ROOT / name
        if not path.is_file():
            errors.append(f"{name}: missing README")
            continue
        if expected not in path.read_text(encoding="utf-8"):
            errors.append(f"{name}: must link to {expected}")


def main() -> int:
    errors: list[str] = []
    _check_symmetry(errors)
    files = _doc_files()
    total_lines = 0
    for path in files:
        total_lines += _check_markdown(path, errors)
    _check_contract_coverage(errors)
    _check_hub_links(errors)
    _check_readme_cross_links(errors)
    if errors:
        print(f"[docs] {len(errors)} issue(s):")
        for item in errors:
            print(f"  - {item}")
        return 1
    print(
        f"[docs] ok: {len(files)} markdown files, {total_lines} content lines, "
        f"bilingual trees and contract coverage verified"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
