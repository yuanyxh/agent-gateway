"""Deterministic body-structure metrics for content quality gates."""

from __future__ import annotations

import re
from dataclasses import dataclass

_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL_RE = re.compile(r"https?://\S+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MARKUP_RE = re.compile(r"[#>*_~`|]+")
_LIST_ITEM_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+")
_HEADING_RE = re.compile(r"^#{1,6}\s+")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass(frozen=True)
class StructureMetrics:
    total_chars: int
    prose_chars: int
    prose_blocks: int
    code_chars: int
    table_chars: int
    link_chars: int

    @property
    def prose_ratio(self) -> float:
        return self.prose_chars / self.total_chars if self.total_chars else 0.0

    @property
    def reference_ratio(self) -> float:
        if not self.total_chars:
            return 0.0
        return (self.code_chars + self.table_chars + self.link_chars) / self.total_chars


def _chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _visible(text: str) -> str:
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _URL_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _MARKUP_RE.sub("", text)
    return re.sub(r"\s+", "", text)


def _link_chars(text: str) -> int:
    total = sum(len(m.group(0)) for m in _MD_LINK_RE.finditer(text))
    rest = _MD_LINK_RE.sub("", text)
    total += sum(len(m.group(0)) for m in _URL_RE.finditer(rest))
    return total


def analyze_structure(text: str) -> StructureMetrics:
    prose_parts: list[str] = []
    code_parts: list[str] = []
    table_parts: list[str] = []
    current: list[str] = []
    kind = ""

    def flush() -> None:
        nonlocal current, kind
        if current:
            joined = "\n".join(current)
            if kind == "prose":
                prose_parts.append(joined)
            elif kind == "code":
                code_parts.append(joined)
            elif kind == "table":
                table_parts.append(joined)
        current = []
        kind = ""

    fence: str | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if fence is not None:
            if stripped.startswith(fence):
                flush()
                fence = None
            else:
                current.append(line)
            continue
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            flush()
            kind = "code"
            fence = fence_match.group(1)[0] * max(3, len(fence_match.group(1)))
            continue
        if not stripped:
            flush()
            continue
        if _HEADING_RE.match(stripped):
            flush()
            continue
        if stripped.startswith("|"):
            if kind != "table":
                flush()
                kind = "table"
            current.append(stripped)
            continue
        if stripped.startswith(">"):
            flush()
            continue
        if _LIST_ITEM_RE.match(line):
            flush()
            continue
        line_link = _link_chars(stripped)
        line_chars = _chars(stripped)
        if line_chars and line_link / line_chars >= 0.5:
            flush()
            continue
        if kind != "prose":
            flush()
            kind = "prose"
        current.append(stripped)
    flush()

    prose_chars = sum(len(_visible(part)) for part in prose_parts)
    code_chars = sum(_chars(part) for part in code_parts)
    table_chars = sum(len(_visible(part)) for part in table_parts)
    return StructureMetrics(
        total_chars=_chars(text),
        prose_chars=prose_chars,
        prose_blocks=len([p for p in prose_parts if _visible(p)]),
        code_chars=code_chars,
        table_chars=table_chars,
        link_chars=_link_chars(text),
    )
