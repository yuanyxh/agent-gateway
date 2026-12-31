"""Git-backed provenance resolution and fabrication classification for wiki migration."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

from agent_gateway.services.storage.wiki import MAX_PAGE_CHARS

GIT_TIMEOUT_SECONDS = 2.0
GIT_SOURCE_PREFIX = "git:"
FABRICATED_MARKERS = ("编造", "部分编造", "fabricated", "partial_fabricated")
MARKER_PATTERN = r"(?:部分编造|编造|partial_fabricated|fabricated)"
NEGATION_RE = re.compile(
    r"(?:不|没|无|非|别|禁止|避免|防止|杜绝|拒绝|防|诱导)(?:要|可|能|会)?\s*"
    + MARKER_PATTERN
    + r"|"
    + MARKER_PATTERN
    + r".{0,10}(?:禁止|避免|杜绝|风险|问题|残留|闭环|纪律|检测|识别)",
    re.IGNORECASE,
)
HISTORY_RE = re.compile(
    r"(?:已|已经|曾|曾经|原为|原稿|原版|原本|此前|历史|经.{0,16}核查|依据.{0,16}重写|核查|剔除|重写|修复|更正|清理)"
    r".{0,24}"
    + MARKER_PATTERN
    + r"|"
    + MARKER_PATTERN
    + r".{0,24}(?:已修复|已重写|已更正|已删除|已移除|已替换|已闭环|闭环|修复|重写|解决|清理)",
    re.IGNORECASE,
)
THIRD_PARTY_RE = re.compile(
    r"(?:模型|LLM|Agent|自动|总结|生成|上文|原文件|工具|管线|系统|他人|自行|被误当作|被误判)"
    r".{0,16}"
    + MARKER_PATTERN
    + r"|"
    + MARKER_PATTERN
    + r".{0,16}(?:污染|残留|问题|现象|检测|识别|纪律|风险|根因|闭环)",
    re.IGNORECASE,
)
SELF_DECLARATION_RE = re.compile(
    r"(?:本条|本段|本文件|以下内容|此条|此文|该条目|该段|该内容).{0,12}"
    r"(?:为|是|属于|系|含|包含)\s*(?:部分)?" + MARKER_PATTERN,
    re.IGNORECASE,
)
PENDING_RE = re.compile(r"(?:待|未|需|尚)(?:修复|重写|更正|核实|清理|处理)")
CURRENT_SUBJECT_RE = re.compile(
    r"本条|本段|本文件|当前内容|此条|此文|以下内容|该条目|该段|该内容"
)
STRONG_INVALID_RE = re.compile(r"不可信|无根据|禁止采信|应删除")
WEAK_INVALID_RE = re.compile(r"待核实|未证实|疑似编造")


def resolve_git_provenance(notes_root: Path, rel_path: str) -> tuple[str, str, str]:
    """Return (source, commit_sha12, reason); empty source means no provenance."""
    if not notes_root.is_dir() or not (notes_root / ".git").exists():
        return "", "", "not_a_git_repo"
    candidate = PurePosixPath(rel_path)
    if (
        candidate.is_absolute()
        or ".." in candidate.parts
        or "\\" in rel_path
        or not rel_path.strip()
    ):
        return "", "", "invalid_rel_path"
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(notes_root),
                "-c",
                "core.quotePath=false",
                "log",
                "-1",
                "--format=%H",
                "--",
                f":(literal){rel_path}",
            ],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "", "", "git_timeout"
    except (OSError, ValueError):
        return "", "", "git_error"
    if result.returncode != 0:
        if "does not have any commits yet" in result.stderr.lower():
            return "", "", "not_tracked"
        return "", "", "git_error"
    sha = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    if len(sha) < 12:
        return "", "", "not_tracked"
    short = sha[:12]
    return f"{GIT_SOURCE_PREFIX}{short}:{rel_path}", short, ""


def classify_fabrication(text: str) -> tuple[str, str]:
    """Return (current_fabrication|historical_marker|'', reason)."""
    lowered = text.lower()
    if not any(marker in lowered for marker in FABRICATED_MARKERS):
        return "", ""
    current = ""
    historical = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not any(marker in line.lower() for marker in FABRICATED_MARKERS):
            continue
        if PENDING_RE.search(line) and not re.search(
            r"已修复|已重写|已剔除|已更正", line
        ):
            current = "explicit"
            continue
        if HISTORY_RE.search(line):
            if (
                STRONG_INVALID_RE.search(line)
                and CURRENT_SUBJECT_RE.search(line)
                and not re.search(r"原文|原稿|原文件|此前|曾", line)
            ):
                current = "explicit"
            elif SELF_DECLARATION_RE.search(line) and not re.search(
                r"已|曾|原|重写|修复|核查", line
            ):
                current = "explicit"
            else:
                historical = "resolved"
            continue
        if NEGATION_RE.search(line) or THIRD_PARTY_RE.search(line):
            continue
        if (
            STRONG_INVALID_RE.search(line)
            or SELF_DECLARATION_RE.search(line)
            or WEAK_INVALID_RE.search(line)
        ):
            current = "explicit"
        elif raw.lstrip().startswith(">"):
            historical = "quote"
        elif not any(word in line for word in ("已", "曾", "原", "修复", "重写")):
            current = "bare"
    if current:
        return "current_fabrication", current
    if historical:
        return "historical_marker", historical
    return "", ""


MAX_CLAIM_UNITS = 64
CLAIM_PAGE_CHARS = int(MAX_PAGE_CHARS * 0.8)
MIN_UNIT_CHARS = 80
MAX_UNIT_CHARS = 2000
EXCERPT_CHARS = 400
_H2_RE = re.compile(r"^##\s+")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|\s*$")
_SENTENCE_RE = re.compile(r"(?<=[。！？；.!?])\s+")


def _atomic_spans(lines: list[str]) -> dict[int, int]:
    spans: dict[int, int] = {}
    count = len(lines)
    index = 0
    while index < count:
        stripped = lines[index].strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            end = index + 1
            while end < count and not lines[end].strip().startswith(fence):
                end += 1
            spans[index] = min(end + 1, count)
            index = end + 1
            continue
        if (
            "|" in stripped
            and index + 1 < count
            and _TABLE_SEP_RE.match(lines[index + 1])
        ):
            end = index + 2
            while end < count and "|" in lines[end] and lines[end].strip():
                end += 1
            spans[index] = end
            index = end
            continue
        if _LIST_RE.match(lines[index]):
            end = index + 1
            while end < count and (
                _LIST_RE.match(lines[end])
                or (
                    not lines[end].strip()
                    and end + 1 < count
                    and _LIST_RE.match(lines[end + 1])
                )
            ):
                end += 1
            spans[index] = end
            index = end
            continue
        index += 1
    return spans


def _raw_units(text: str) -> list[tuple[str, bool]]:
    lines = text.splitlines()
    spans = _atomic_spans(lines)
    if any(_H2_RE.match(line) for line in lines):
        boundaries: list[int] = []
        index = 0
        while index < len(lines):
            end = spans.get(index)
            if end is not None:
                index = end
                continue
            if _H2_RE.match(lines[index]):
                boundaries.append(index)
            index += 1
        chunks: list[list[str]] = []
        if boundaries and boundaries[0] > 0:
            chunks.append(lines[: boundaries[0]])
        for position, start in enumerate(boundaries):
            end = (
                boundaries[position + 1]
                if position + 1 < len(boundaries)
                else len(lines)
            )
            chunks.append(lines[start:end])
    else:
        chunks = []
        current: list[str] = []
        index = 0
        while index < len(lines):
            end = spans.get(index)
            if end is not None:
                if current:
                    chunks.append(current)
                    current = []
                chunks.append(lines[index:end])
                index = end
                continue
            if not lines[index].strip():
                if current:
                    chunks.append(current)
                    current = []
            else:
                current.append(lines[index])
            index += 1
        if current:
            chunks.append(current)
    return [(body, False) for chunk in chunks if (body := "\n".join(chunk).strip())]


def _merge_short(units: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    changing = True
    while changing and len(units) > 1:
        changing = False
        merged: list[tuple[str, bool]] = []
        for body, truncated in units:
            if merged and (
                len(merged[-1][0]) < MIN_UNIT_CHARS or len(body) < MIN_UNIT_CHARS
            ):
                previous, previous_truncated = merged[-1]
                merged[-1] = (
                    previous.rstrip() + "\n\n" + body.lstrip(),
                    previous_truncated or truncated,
                )
                changing = True
            else:
                merged.append((body, truncated))
        units = merged
    return units


def _split_long(body: str) -> list[tuple[str, bool]]:
    pieces: list[tuple[str, bool]] = []
    for segment in _SENTENCE_RE.split(body):
        piece = segment.strip()
        if not piece:
            continue
        truncated = False
        while len(piece) > MAX_UNIT_CHARS:
            pieces.append((piece[:MAX_UNIT_CHARS], True))
            piece = piece[MAX_UNIT_CHARS:]
            truncated = True
        pieces.append((piece, truncated))
    return pieces or [(body[:MAX_UNIT_CHARS], True)]


def split_claim_units(text: str) -> tuple[tuple[str, bool], ...]:
    """Split Markdown into claim units with H2 priority and paragraph fallback."""
    if not text.strip():
        return ()
    units = _merge_short(_raw_units(text))
    expanded: list[tuple[str, bool]] = []
    for body, truncated in units:
        expanded.extend(
            _split_long(body) if len(body) > MAX_UNIT_CHARS else [(body, truncated)]
        )
    if len(expanded) > MAX_CLAIM_UNITS:
        head = expanded[: MAX_CLAIM_UNITS - 1]
        tail = "\n\n".join(item[0] for item in expanded[MAX_CLAIM_UNITS - 1 :])
        head.append((tail, True))
        expanded = head
    if sum(len(item[0]) for item in expanded) > CLAIM_PAGE_CHARS:
        kept: list[tuple[str, bool]] = []
        used = 0
        for index, (body, truncated) in enumerate(expanded):
            if index >= 1 and used + len(body) > CLAIM_PAGE_CHARS:
                rest = "\n\n".join(item[0] for item in expanded[index:])
                kept[-1] = (kept[-1][0] + "\n\n" + rest, True)
                break
            kept.append((body, truncated))
            used += len(body)
        expanded = kept
    return tuple(expanded)
