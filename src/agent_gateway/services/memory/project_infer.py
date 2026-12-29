"""Infer a memory's project from the file paths it was recorded from."""

from __future__ import annotations

import re
from pathlib import Path

from agent_gateway.core import config

_SEGMENT_SPLIT = re.compile(r"[\\/]+")
_GENERIC_ROOTS = frozenset({"projects", "repos", "workspace"})


def _segment_project(segment: str, names: tuple[str, ...]) -> str:
    """A segment names a project when it equals or extends it by a non-ASCII-alnum."""
    lowered = segment.lower()
    for name in names:
        needle = name.strip().lower()
        if not needle or not lowered.startswith(needle):
            continue
        rest = lowered[len(needle) :]
        if rest and rest[0].isascii() and rest[0].isalnum():
            continue
        return name.strip()
    return ""


def _git_root_project(raw: str) -> str:
    try:
        path = Path(raw).expanduser()
        start = path if path.is_dir() else path.parent
        for parent in (start, *start.parents):
            if (parent / ".git").exists():
                return parent.name
    except OSError:
        return ""
    return ""


def _generic_parent_project(segments: list[str]) -> str:
    for index, segment in enumerate(segments[:-1]):
        if segment.lower() not in _GENERIC_ROOTS:
            continue
        candidate = segments[index + 1]
        if not candidate:
            continue
        is_last = index + 2 == len(segments)
        if is_last and "." in candidate:
            continue
        return candidate
    return ""


def infer_project(
    source_files: list[str],
    *,
    projects: tuple[str, ...] | list[str] | None = None,
) -> str:
    """First configured or filesystem-identified project name found in the paths."""
    names = tuple(projects) if projects is not None else config.memory_projects()
    for raw in source_files or []:
        if not raw:
            continue
        segments = [segment for segment in _SEGMENT_SPLIT.split(str(raw)) if segment]
        for segment in segments:
            project = _segment_project(segment, names)
            if project:
                return project
        project = _git_root_project(str(raw)) or _generic_parent_project(segments)
        if project:
            return project
    return ""


def single_source_project(
    source_files: list[str],
    *,
    projects: tuple[str, ...] | list[str] | None = None,
) -> str:
    """One project only when every non-empty source path names the same one."""
    found: set[str] = set()
    for raw in source_files or []:
        if not str(raw or "").strip():
            continue
        project = infer_project([str(raw)], projects=projects)
        if not project:
            return ""
        found.add(project)
    return next(iter(found)) if len(found) == 1 else ""
