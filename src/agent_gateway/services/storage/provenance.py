"""Mechanical provenance resolution and structural claim splitting for wiki storage."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

from agent_gateway.services.storage.wiki import MAX_PAGE_CHARS

GIT_TIMEOUT_SECONDS = 2.0
GIT_SOURCE_PREFIX = "git:"
MEMORY_SOURCE_PREFIX = "memory:"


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


def memory_source_refs(memory_ids: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Return structured, machine-checkable source refs for upstream memory IDs."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in memory_ids:
        identifier = str(raw or "").strip()
        if identifier.startswith(f"{MEMORY_SOURCE_PREFIX}"):
            identifier = identifier[len(MEMORY_SOURCE_PREFIX) :].strip()
        if not identifier or identifier in seen:
            continue
        seen.add(identifier)
        cleaned.append(f"{MEMORY_SOURCE_PREFIX}{identifier}")
    return tuple(cleaned)


MAX_MEMORY_EVIDENCE = 64


def merge_memory_source_refs(
    current: tuple[str, ...] | list[str],
    historical: tuple[str, ...] | list[str] = (),
    limit: int = MAX_MEMORY_EVIDENCE,
) -> tuple[tuple[str, ...], bool]:
    """Keep current batch refs first, then historical refs, within a bounded budget."""
    current_refs = memory_source_refs(current)
    historical_refs = memory_source_refs(historical)
    current_quota = max(1, limit // 2) if historical_refs else limit
    kept_current = current_refs[:current_quota]
    seen = set(kept_current)
    kept_history: list[str] = []
    for ref in historical_refs:
        if ref in seen:
            continue
        seen.add(ref)
        kept_history.append(ref)
        if len(kept_current) + len(kept_history) >= limit:
            break
    merged = kept_current + tuple(kept_history)
    truncated = len(set(current_refs + historical_refs)) > len(merged)
    return merged, truncated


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
