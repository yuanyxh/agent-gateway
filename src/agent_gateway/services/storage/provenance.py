"""Git-backed provenance resolution and fabrication classification for wiki migration."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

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
