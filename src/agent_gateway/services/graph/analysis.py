"""In-memory symbol table used by the graph indexer."""

from __future__ import annotations
from agent_gateway.core.conventions import format_utc_timestamp

import hashlib
import json
import os
from collections.abc import Iterator
from fnmatch import fnmatchcase

from agent_gateway.core.observability import Event
from agent_gateway.services.graph.logging_setup import graph_logger
from agent_gateway.services.graph.model import FileAnalysis, ParseError, SymbolDef
from agent_gateway.services.graph.parsers import EXTENSIONS, PARSERS

logger = graph_logger()

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".build",
        ".gradle",
        ".next",
        ".nuxt",
        ".agent-gateway",
        ".venv",
        "DerivedData",
        "Pods",
        "__pycache__",
        "build",
        "build-output",
        "coverage",
        "dist",
        "node_modules",
        "out",
        "target",
        "Utility.app",
        "vendor",
        "*.app",
        "*.xcarchive",
    }
)
MAX_FILE_BYTES = 1024 * 1024


def skip_dir(name: str) -> bool:
    """True for hidden directories, build output and app bundles."""
    if name.startswith("."):
        return True
    return any(fnmatchcase(name, pattern) for pattern in SKIP_DIRS)


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def line_count(data: bytes) -> int:
    """Physical line count used for file-level lookup locators."""
    if not data:
        return 1
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


#: Directory names skipped for every project. A project that keeps sources
#: under one of them would be indexed silently short, so each hit is reported.
GENERIC_SKIP_DIRS = frozenset({"out", "target", "vendor"})


def walk_files(root: str) -> Iterator[str]:
    reported: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept = []
        for name in dirnames:
            if not skip_dir(name):
                kept.append(name)
                continue
            if name in GENERIC_SKIP_DIRS and name not in reported:
                reported.add(name)
                rel_dir = os.path.relpath(os.path.join(dirpath, name), root)
                logger.info(
                    json.dumps(
                        {
                            "ts": format_utc_timestamp(),
                            "msg": Event.SKIPPED_DIR,
                            "event": Event.SKIPPED_DIR,
                            "dir": rel_dir.replace(os.sep, "/"),
                        }
                    )
                )
        dirnames[:] = sorted(kept)
        for name in sorted(filenames):
            if os.path.splitext(name)[1].lower() in EXTENSIONS:
                yield os.path.join(dirpath, name)


class ProjectIndex:
    """In-memory symbol table for one project root."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.analyses: dict[str, FileAnalysis] = {}
        self.by_name: dict[str, list[SymbolDef]] = {}
        self.file_paths: set[str] = set()
        self.exports: dict[str, list[str]] = {}
        self.failed_files: list[str] = []
        self._hashes: dict[str, str] = {}
        self._langs: dict[str, str] = {}
        self._line_counts: dict[str, int] = {}
        self._loaded = False

    def prepare(self, paths: set[str]) -> int:
        """Load exactly the host's file set; drop files the host no longer has."""
        for path in list(self.analyses):
            if path not in paths:
                self.remove(path)
        self._loaded = True
        for rel in sorted(paths):
            if rel in self.analyses:
                continue
            self._load(rel)
        return len(self.analyses)

    def remove(self, path: str) -> None:
        """Removes a file, or every file under a directory path."""
        prefix = path.rstrip("/") + "/"
        for rel in [
            item for item in self.analyses if item == path or item.startswith(prefix)
        ]:
            analysis = self.analyses.pop(rel)
            self._drop_symbols(analysis)
            self._hashes.pop(rel, None)
            self._langs.pop(rel, None)
            self._line_counts.pop(rel, None)
            self.file_paths.discard(rel)
        self._hashes.pop(path, None)
        self._langs.pop(path, None)
        self._line_counts.pop(path, None)
        self.file_paths.discard(path)

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        for full in walk_files(self.root):
            rel = os.path.relpath(full, self.root).replace(os.sep, "/")
            self._load(rel)
        self._loaded = True

    def _load(self, rel: str) -> None:
        lang = EXTENSIONS.get(os.path.splitext(rel)[1].lower())
        if lang is None or lang not in PARSERS:
            return
        full = os.path.join(self.root, rel)
        try:
            size = os.path.getsize(full)
        except OSError:
            size = 0
        if size > MAX_FILE_BYTES:
            logger.warning(
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": Event.SKIPPED_LARGE,
                        "event": Event.SKIPPED_LARGE,
                        "file": rel,
                        "size": size,
                    }
                )
            )
            return
        try:
            with open(full, "rb") as handle:
                data = handle.read()
            analysis = PARSERS[lang](data, rel)
        except Exception as exc:  # noqa: BLE001 - one file must not abort the scan
            self.failed_files.append(rel)
            logger.warning(
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": Event.INDEX_FAILED,
                        "event": Event.INDEX_FAILED,
                        "file": rel,
                        "error": str(exc),
                    }
                )
            )
            return
        self.analyses[rel] = analysis
        self._hashes[rel] = sha1(data)
        self._langs[rel] = lang
        self._line_counts[rel] = line_count(data)
        self._add_symbols(analysis)

    def _add_symbols(self, analysis: FileAnalysis) -> None:
        self.file_paths.add(analysis.path)
        for symbol in analysis.symbols:
            self.by_name.setdefault(symbol.name, []).append(symbol)
        exported = [
            item.raw_name for item in analysis.references if item.kind == "export"
        ]
        if exported:
            self.exports[analysis.path] = exported

    def _drop_symbols(self, analysis: FileAnalysis) -> None:
        self.exports.pop(analysis.path, None)
        for name in {symbol.name for symbol in analysis.symbols}:
            remaining = [
                item
                for item in self.by_name.get(name, ())
                if item.path != analysis.path
            ]
            if remaining:
                self.by_name[name] = remaining
            else:
                self.by_name.pop(name, None)

    def content_hash(self, path: str) -> str | None:
        return self._hashes.get(path)

    def file_line_count(self, path: str) -> int | None:
        return self._line_counts.get(path)

    def apply(
        self,
        analysis: FileAnalysis,
        digest: str,
        line_count_value: int | None = None,
    ) -> None:
        previous = self.analyses.get(analysis.path)
        if previous is not None:
            self._drop_symbols(previous)
        self.analyses[analysis.path] = analysis
        self._hashes[analysis.path] = digest
        if line_count_value is None:
            self._line_counts.pop(analysis.path, None)
        else:
            self._line_counts[analysis.path] = line_count_value
        self._add_symbols(analysis)

    def analyze_bytes(
        self, rel_path: str, lang: str, data: bytes
    ) -> tuple[FileAnalysis, str]:
        digest = sha1(data)
        self._line_counts[rel_path] = line_count(data)
        cached = self.analyses.get(rel_path)
        if (
            cached is not None
            and self._hashes.get(rel_path) == digest
            and self._langs.get(rel_path) == lang
        ):
            return cached, digest
        analysis = PARSERS[lang](data, rel_path)
        self._langs[rel_path] = lang
        return analysis, digest


__all__ = [
    "MAX_FILE_BYTES",
    "ProjectIndex",
    "SKIP_DIRS",
    "ParseError",
    "sha1",
    "skip_dir",
    "walk_files",
]
