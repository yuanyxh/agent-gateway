"""Scan a project and write its graph through the gateway-owned store."""

from __future__ import annotations
from agent_gateway.core.conventions import format_utc_timestamp

import importlib
import json
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Protocol

from agent_gateway.core import config as gateway_config, project_paths
from agent_gateway.core.project_config import load_project_config
from agent_gateway.core.observability import Event
from agent_gateway.services.graph import resolver, store
from agent_gateway.services.graph.analysis import (
    MAX_FILE_BYTES,
    ProjectIndex,
    line_count,
    sha1,
    walk_files,
)
from agent_gateway.services.graph.constants import EXTENSIONS
from agent_gateway.services.graph.logging_setup import graph_logger
from agent_gateway.services.graph.model import FileAnalysis
from agent_gateway.services.graph.parsers import PARSERS

logger = graph_logger()

try:
    pathspec: Any = importlib.import_module("pathspec")
except ImportError:  # pragma: no cover - declared dependency
    pathspec = None


class _PathSpec(Protocol):
    def match_file(self, path: str) -> bool: ...


@dataclass(frozen=True)
class DiscoveredFile:
    path: str
    full: str
    lang: str
    size: int
    mtime: float


def _spec(patterns: tuple[str, ...]) -> _PathSpec | None:
    if not patterns or pathspec is None:
        return None
    lines = [item for item in patterns if item]
    if not lines:
        return None
    spec: _PathSpec = pathspec.PathSpec.from_lines("gitwildmatch", lines)
    return spec


@dataclass(frozen=True)
class ProjectFilter:
    includes: _PathSpec | None
    excludes: _PathSpec | None
    allowed_langs: frozenset[str]

    def allows_path(self, rel_path: str) -> bool:
        if self.includes is not None and not self.includes.match_file(rel_path):
            return False
        if self.excludes is not None and self.excludes.match_file(rel_path):
            return False
        return True

    def allows_language(self, lang: str | None) -> bool:
        if not self.allowed_langs:
            return True
        if not lang:
            return False
        return lang.lower() in self.allowed_langs

    def allows(self, rel_path: str, lang: str | None = None) -> bool:
        if not self.allows_path(rel_path):
            return False
        if not self.allowed_langs:
            return True
        if lang is None:
            lang = EXTENSIONS.get(os.path.splitext(rel_path)[1].lower())
        return self.allows_language(lang)


def project_filter(root: str, *, context: Any | None = None) -> ProjectFilter:
    ctx = project_paths.context_or_default(context)
    config = load_project_config(root, ctx)
    allowed = config.graph_languages
    if not allowed:
        fallback = gateway_config.raw("graph.languages", [])
        if isinstance(fallback, list):
            allowed = tuple(item for item in fallback if isinstance(item, str))
    return ProjectFilter(
        includes=_spec(config.graph_includes),
        excludes=_spec(config.graph_excludes),
        allowed_langs=frozenset(item.lower() for item in allowed if item),
    )


def _discover(root: str, *, context: Any | None = None) -> dict[str, DiscoveredFile]:
    filter_ = project_filter(root, context=context)
    found: dict[str, DiscoveredFile] = {}
    for full in walk_files(root):
        rel = os.path.relpath(full, root).replace(os.sep, "/")
        lang = EXTENSIONS.get(os.path.splitext(rel)[1].lower())
        if lang is None or lang not in PARSERS:
            continue
        if not filter_.allows(rel, lang):
            continue
        try:
            stat = os.stat(full)
        except OSError:
            continue
        if stat.st_size > MAX_FILE_BYTES:
            logger.warning(
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": Event.SKIPPED_LARGE,
                        "event": Event.SKIPPED_LARGE,
                        "file": rel,
                        "size": stat.st_size,
                    }
                )
            )
            continue
        found[rel] = DiscoveredFile(
            path=rel, full=full, lang=lang, size=stat.st_size, mtime=stat.st_mtime
        )
    return found


def _source_key(analysis: FileAnalysis, edge: resolver.EdgeDict) -> str:
    path = analysis.path
    name = edge.get("from_name")
    if not name:
        return store.file_key(path)
    line = edge.get("from_line")
    candidates = [item for item in analysis.symbols if item.name == name]
    if line is not None:
        for item in candidates:
            if item.start_line <= line <= item.end_line:
                return store.symbol_key(
                    store.sym_key(
                        path, item.name, item.kind, item.signature, item.start_line
                    )
                )
    if candidates:
        item = candidates[0]
        return store.symbol_key(
            store.sym_key(path, item.name, item.kind, item.signature, item.start_line)
        )
    return store.file_key(path)


def _target_key(edge: resolver.EdgeDict) -> str | None:
    path = edge.get("to_path")
    if not path:
        return None
    name = edge.get("to_name")
    if name is None:
        return store.file_key(path)
    line = edge.get("to_start_line")
    if line is None:
        return None
    return store.symbol_key(
        store.sym_key(
            path,
            name,
            str(edge.get("to_kind") or ""),
            edge.get("to_signature"),
            int(line),
        )
    )


def _edge_rows(
    analysis: FileAnalysis, edges: list[resolver.EdgeDict]
) -> list[store.EdgeRow]:
    rows: list[store.EdgeRow] = []
    for edge in edges:
        to_key = _target_key(edge)
        if to_key is None:
            continue
        line = edge.get("line")
        if line is None:
            line = edge.get("from_line")
        rows.append(
            store.EdgeRow(
                from_key=_source_key(analysis, edge),
                to_key=to_key,
                kind=str(edge.get("kind") or ""),
                path=analysis.path,
                start_line=line,
                end_line=line,
                confidence=float(edge.get("confidence") or 0.0),
                resolver=str(edge.get("resolver") or ""),
            )
        )
    return rows


def _unresolved_rows(
    analysis: FileAnalysis, unresolved: list[resolver.UnresolvedDict]
) -> list[store.UnresolvedRow]:
    return [
        store.UnresolvedRow(
            path=analysis.path,
            raw_name=str(item.get("raw_name") or ""),
            kind=str(item.get("kind") or ""),
            line=item.get("line"),
            reason=str(item.get("reason") or ""),
        )
        for item in unresolved
    ]


def _parse(
    index: ProjectIndex, discovered: dict[str, DiscoveredFile]
) -> list[FileAnalysis]:
    analyses: list[FileAnalysis] = []
    for rel in sorted(discovered):
        item = discovered[rel]
        try:
            with open(item.full, "rb") as handle:
                data = handle.read()
            analysis = PARSERS[item.lang](data, rel)
        except Exception:  # noqa: BLE001 - one file must not abort the scan
            index.failed_files.append(rel)
            continue
        index.analyses[rel] = analysis
        index._hashes[rel] = sha1(data)
        index._langs[rel] = item.lang
        index._line_counts[rel] = line_count(data)
        index._add_symbols(analysis)
        analyses.append(analysis)
    index._loaded = True
    return analyses


def _symbol_rows(analyses: list[FileAnalysis]) -> list[store.SymbolRow]:
    rows: list[store.SymbolRow] = []
    for analysis in analyses:
        for symbol in analysis.symbols:
            rows.append(
                store.SymbolRow(
                    sym_key=store.sym_key(
                        analysis.path,
                        symbol.name,
                        symbol.kind,
                        symbol.signature,
                        symbol.start_line,
                    ),
                    path=analysis.path,
                    name=symbol.name,
                    kind=symbol.kind,
                    signature=symbol.signature,
                    start_line=symbol.start_line,
                    end_line=symbol.end_line,
                )
            )
    return rows


def _file_rows(
    discovered: dict[str, DiscoveredFile], index: ProjectIndex
) -> list[store.FileRow]:
    rows: list[store.FileRow] = []
    for item in discovered.values():
        digest = index.content_hash(item.path)
        lines = index.file_line_count(item.path)
        if digest is None or lines is None:
            try:
                with open(item.full, "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            digest = digest or sha1(data)
            lines = line_count(data)
        rows.append(
            store.FileRow(
                path=item.path,
                lang=item.lang,
                size=item.size,
                mtime=item.mtime,
                content_hash=digest,
                line_count=lines,
            )
        )
    return rows


_HEAD_CACHE: dict[str, tuple[tuple[float, float], str]] = {}


def _head_stamp(root: str) -> tuple[float, float]:
    """mtime of .git/HEAD and the ref it points at; zeros when unavailable."""
    git_dir = os.path.join(root, ".git")
    try:
        head_mtime = os.stat(os.path.join(git_dir, "HEAD")).st_mtime
        with open(os.path.join(git_dir, "HEAD"), encoding="utf-8") as handle:
            content = handle.read().strip()
    except OSError:
        return (0.0, 0.0)
    ref_mtime = 0.0
    if content.startswith("ref: "):
        try:
            ref_mtime = os.stat(os.path.join(git_dir, content[5:])).st_mtime
        except OSError:
            ref_mtime = 0.0
    return (head_mtime, ref_mtime)


def _git_head(root: str) -> str:
    """Current HEAD when the project is a git worktree, otherwise an empty string."""
    stamp = _head_stamp(root)
    cached = _HEAD_CACHE.get(root)
    if stamp != (0.0, 0.0) and cached and cached[0] == stamp:
        return cached[1]
    try:
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    head = out.stdout.strip() if out.returncode == 0 else ""
    if stamp != (0.0, 0.0):
        _HEAD_CACHE[root] = (stamp, head)
    return head


_TREE_CACHE: dict[tuple[str, str], str] = {}


def _git_tree(root: str) -> str:
    """Tree object of HEAD; empty outside a git worktree."""
    head = _git_head(root)
    if not head:
        return ""
    key = (root, head)
    if key in _TREE_CACHE:
        return _TREE_CACHE[key]
    try:
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "HEAD^{tree}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    tree = out.stdout.strip() if out.returncode == 0 else ""
    if tree:
        if len(_TREE_CACHE) >= 256:
            _TREE_CACHE.clear()
        _TREE_CACHE[key] = tree
    return tree


def _is_git_worktree(root: str) -> bool:
    try:
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and out.stdout.strip() == "true"


def _worktree_clean(root: str) -> bool:
    """True when the git worktree has no tracked or untracked changes."""
    if not _is_git_worktree(root):
        return True
    try:
        out = subprocess.run(
            ["git", "-C", root, "status", "--porcelain", "--untracked-files=all"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and not out.stdout.strip()


def head_matches(db: store.GraphStore, root: str) -> bool:
    """Prove the graph equals a clean HEAD: same commit/tree and no later writes."""
    meta = db.meta()
    head = _git_head(root)
    if not head or meta.get("git_head") != head:
        return False
    if meta.get("git_tree", "") != _git_tree(root):
        return False
    if meta.get("git_clean") != "1":
        return False
    return _worktree_clean(root)


def stamp_freshness(db: store.GraphStore, root: str) -> None:
    """Record an incremental write; the graph no longer proves a clean HEAD build."""
    db.set_meta("updated_at", format_utc_timestamp())
    db.set_meta("git_clean", "0")


def sync(root: str, engine: str, schema: str) -> dict[str, object]:
    """Reconcile the project graph; a changed project is rebuilt atomically."""
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        raise FileNotFoundError(root)
    started = time.perf_counter()
    ctx = project_paths.context_or_default()
    current_head = _git_head(root)
    db_path = project_paths.graph_db_path(root, ctx)
    db = store.GraphStore(str(db_path))
    try:
        discovered = _discover(root, context=ctx)
        known = db.all_file_meta()
        if db.is_up_to_date(root, engine, schema):
            meta = db.meta()
            known_head = meta.get("git_head", "")
            current_tree = _git_tree(root) if current_head else ""
            head_changed = bool(
                current_head
                and (
                    known_head != current_head
                    or meta.get("git_tree", "") != current_tree
                )
            )
            if not head_changed:
                changed = False
                for rel, item in discovered.items():
                    file_meta = known.get(rel)
                    if (
                        file_meta is not None
                        and file_meta[0] == item.size
                        and abs(file_meta[1] - item.mtime) < 0.001
                    ):
                        continue
                    changed = True
                    break
                removed = set(known) - set(discovered)
                if not changed and not removed:
                    return {"ok": True, "stats": db.stats(), "db_path": str(db_path)}

        index = ProjectIndex(root)
        analyses = _parse(index, discovered)
        symbols = _symbol_rows(analyses)
        files = _file_rows(discovered, index)
        edges: list[store.EdgeRow] = []
        unresolved: list[store.UnresolvedRow] = []
        for analysis in analyses:
            raw_edges, raw_unresolved = resolver.resolve_file(analysis, index)
            edges.extend(_edge_rows(analysis, raw_edges))
            unresolved.extend(_unresolved_rows(analysis, raw_unresolved))

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        meta = {
            "engine_version": engine,
            "schema_version": schema,
            "root": root,
            "git_head": current_head,
            "git_tree": _git_tree(root) if current_head else "",
            "git_clean": "1" if _worktree_clean(root) else "0",
            "built_at": format_utc_timestamp(),
            "full_build_elapsed_ms": str(elapsed_ms),
        }
        partial_files = sorted(
            analysis.path for analysis in analyses if analysis.partial_parse
        )
        diagnostics = {
            "engine_version": engine,
            "schema_version": schema,
            "last_full_elapsed_ms": str(elapsed_ms),
            "failed_files": json.dumps(index.failed_files[:50], ensure_ascii=False),
            # Parsed with error nodes: symbols exist but may be incomplete.
            "partial_parse_files": json.dumps(partial_files[:50], ensure_ascii=False),
            "unresolved_top": json.dumps(
                [
                    f"{item.path}:{item.line or 0} {item.raw_name} {item.kind} {item.reason}"
                    for item in unresolved[:20]
                ],
                ensure_ascii=False,
            ),
        }
        db.replace_graph(meta, files, symbols, edges, unresolved, diagnostics)
        return {
            "ok": True,
            "stats": db.stats(),
            "db_path": str(db_path),
            "elapsed_ms": elapsed_ms,
            "failed_files": len(index.failed_files),
            "partial_parse_files": len(partial_files),
        }
    finally:
        db.close()
