#!/usr/bin/env python3
"""Resident graph indexer: JSON Lines over stdin/stdout.

Requests: {"op": "ping"}, {"op": "index_file", ...}, {"op": "index_batch", ...}
Every response is one JSON object; failures are ok:false with a stable reason.
"""

from __future__ import annotations
from agent_gateway.core.conventions import format_utc_timestamp

import json
import os
import sys
import time
import traceback
import uuid
from types import FrameType
from typing import Any

from agent_gateway.core import project_paths
from agent_gateway.core.observability import Event
from agent_gateway.core.platform import (
    is_absolute_path,
    normalize_separators,
    path_within,
)
from agent_gateway.core.signals import capture_stop_handlers, ignore_stop_signals
from agent_gateway.core.conventions import (
    ERROR_BAD_REQUEST,
    ERROR_CONTENT_HASH_MISMATCH,
    ERROR_FILE_NOT_FOUND,
    ERROR_INTERNAL,
    ERROR_PARSE_FAILED,
    ERROR_PATH_OUTSIDE_ROOT,
    ERROR_ROOT_NOT_FOUND,
    ERROR_SKIPPED_LARGE,
    ERROR_UNKNOWN_OP,
    ERROR_UNSUPPORTED_LANGUAGE,
)
from agent_gateway.services.graph import (
    indexer_marker,
    project_scan,
    resolver,
    store,
)
from agent_gateway.services.graph.analysis import (
    MAX_FILE_BYTES,
    ProjectIndex,
    line_count,
    sha1,
    skip_dir,
)
from agent_gateway.services.graph.logging_setup import graph_logger, registered_root
from agent_gateway.services.graph.constants import (
    ENGINE_VERSION as ENGINE_VERSION,
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from agent_gateway.services.graph.model import FileAnalysis, ParseError, SymbolDef
from agent_gateway.services.graph.parsers import EXTENSIONS, PARSERS

logger = graph_logger()
_INDEXES: dict[str, "ProjectIndex"] = {}


class ProtocolError(Exception):
    """A request-level failure that maps to a stable reason string."""

    def __init__(self, reason: str, detail: str = "", path: str | None = None) -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason
        self.path = path


def _index_for(req: dict[str, Any]) -> ProjectIndex:
    root = req.get("root")
    if not isinstance(root, str) or not root.strip():
        raise ProtocolError(ERROR_BAD_REQUEST, "root is required")
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        raise ProtocolError(ERROR_ROOT_NOT_FOUND, f"not a directory: {root}")
    index = _INDEXES.get(root)
    if index is None:
        index = ProjectIndex(root)
        _INDEXES[root] = index
    return index


def _normalize_path(index: ProjectIndex, raw: object) -> tuple[str, str]:
    if not isinstance(raw, str) or not raw.strip():
        raise ProtocolError(ERROR_BAD_REQUEST, "path is required")
    rel = normalize_separators(raw)
    if is_absolute_path(rel):
        rel = os.path.relpath(rel, index.root)
    rel = os.path.normpath(rel).replace(os.sep, "/")
    if rel == ".." or rel.startswith("../") or is_absolute_path(rel):
        raise ProtocolError(ERROR_PATH_OUTSIDE_ROOT, f"path escapes root: {raw}")
    full = os.path.realpath(os.path.join(index.root, rel))
    if not path_within(index.root, full):
        raise ProtocolError(ERROR_PATH_OUTSIDE_ROOT, f"path escapes root: {raw}")
    return rel, full


def _language(req: dict[str, Any], rel_path: str) -> str:
    explicit = req.get("lang")
    if explicit:
        if explicit not in PARSERS:
            raise ProtocolError(
                ERROR_UNSUPPORTED_LANGUAGE, f"unsupported language: {explicit}"
            )
        return str(explicit)
    ext = os.path.splitext(rel_path)[1].lower()
    lang = EXTENSIONS.get(ext)
    if lang is None:
        raise ProtocolError(
            ERROR_UNSUPPORTED_LANGUAGE,
            f"no parser for extension: {ext or '(none)'}",
        )
    return lang


def _read_source(
    index: ProjectIndex, rel_path: str, full: str, req: dict[str, Any]
) -> bytes:
    if not os.path.isfile(full):
        raise ProtocolError(
            ERROR_FILE_NOT_FOUND, f"not a file: {rel_path}", path=rel_path
        )
    with open(full, "rb") as handle:
        data = handle.read()
    expected = req.get("content_hash")
    if isinstance(expected, str) and expected:
        if sha1(data) != expected:
            raise ProtocolError(
                ERROR_CONTENT_HASH_MISMATCH,
                f"content hash differs for {rel_path}",
                path=rel_path,
            )
    return data


def _analyze(
    index: ProjectIndex, rel_path: str, lang: str, data: bytes
) -> tuple[FileAnalysis, str]:
    try:
        return index.analyze_bytes(rel_path, lang, data)
    except ParseError as exc:
        raise ProtocolError(exc.reason, exc.detail, path=rel_path) from exc
    except Exception as exc:  # noqa: BLE001 - normalize parser crashes per file
        raise ProtocolError(ERROR_PARSE_FAILED, str(exc), path=rel_path) from exc


def _symbol_dict(symbol: SymbolDef) -> dict[str, Any]:
    return {
        "name": symbol.name,
        "kind": symbol.kind,
        "signature": symbol.signature,
        "start_line": symbol.start_line,
        "end_line": symbol.end_line,
    }


def _result(index: ProjectIndex, analysis: FileAnalysis) -> dict[str, Any]:
    edges, unresolved = resolver.resolve_file(analysis, index)
    return {
        "ok": True,
        "path": analysis.path,
        "lang": analysis.lang,
        "symbols": [_symbol_dict(symbol) for symbol in analysis.symbols],
        "edges": edges,
        "unresolved": unresolved,
    }


def _store_path(index: ProjectIndex) -> str:
    path = str(
        project_paths.graph_db_path(index.root, project_paths.context_or_default())
    )
    if os.path.isfile(path):
        with store.GraphStore(path, readonly=True) as db:
            if db.is_up_to_date(index.root, ENGINE_VERSION, SCHEMA_VERSION):
                return path
    project_scan.sync(index.root, ENGINE_VERSION, SCHEMA_VERSION)
    return path


def _write_file(
    index: ProjectIndex,
    rel_path: str,
    lang: str,
    data: bytes,
    analysis: FileAnalysis,
    result: dict[str, Any],
    db: store.GraphStore | None = None,
) -> None:
    full = os.path.join(index.root, rel_path)
    try:
        mtime = os.stat(full).st_mtime
    except OSError:
        mtime = 0.0
    symbols = [
        store.SymbolRow(
            sym_key=store.sym_key(
                rel_path, item.name, item.kind, item.signature, item.start_line
            ),
            path=rel_path,
            name=item.name,
            kind=item.kind,
            signature=item.signature,
            start_line=item.start_line,
            end_line=item.end_line,
        )
        for item in analysis.symbols
    ]
    file_row = store.FileRow(
        path=rel_path,
        lang=lang,
        size=len(data),
        mtime=mtime,
        content_hash=store.sha1(data),
        line_count=line_count(data),
    )
    edges = project_scan._edge_rows(analysis, result.get("edges") or [])
    unresolved = project_scan._unresolved_rows(analysis, result.get("unresolved") or [])
    if db is not None:
        db.replace_file(file_row, symbols, edges, unresolved)
        return
    with store.GraphStore(_store_path(index)) as store_db:
        store_db.replace_file(file_row, symbols, edges, unresolved)


def _skip_path(rel_path: str) -> bool:
    dirs = rel_path.split("/")[:-1]
    return any(skip_dir(name) for name in dirs)


def _skipped_large(rel_path: str, size: int) -> dict[str, Any]:
    logger.warning(
        json.dumps(
            {
                "ts": format_utc_timestamp(),
                "msg": Event.SKIPPED_LARGE,
                "event": Event.SKIPPED_LARGE,
                "file": rel_path,
                "size": size,
            }
        )
    )
    return {
        "ok": True,
        "path": rel_path,
        "skipped": True,
        "reason": ERROR_SKIPPED_LARGE,
    }


def _file_size(full: str) -> int:
    try:
        return os.path.getsize(full)
    except OSError:
        return 0


def _index_file(req: dict[str, Any]) -> dict[str, Any]:
    index = _index_for(req)
    rel_path, full = _normalize_path(index, req.get("path"))
    filter_ = project_scan.project_filter(
        index.root, context=project_paths.context_or_default()
    )
    if _skip_path(rel_path) or not filter_.allows_path(rel_path):
        return {"ok": True, "path": rel_path, "skipped": True}
    size = _file_size(full)
    if size > MAX_FILE_BYTES:
        return _skipped_large(rel_path, size)
    lang = _language(req, rel_path)
    if not filter_.allows(rel_path, lang):
        return {"ok": True, "path": rel_path, "skipped": True}
    data = _read_source(index, rel_path, full, req)
    digest = store.sha1(data)
    db_path = str(
        project_paths.graph_db_path(index.root, project_paths.context_or_default())
    )
    if req.get("force") is False and os.path.isfile(db_path):
        with store.GraphStore(db_path, readonly=True) as db:
            if db.file_hash(rel_path) == digest:
                return {"ok": True, "path": rel_path, "unchanged": True}
    index.ensure_loaded()
    analysis, digest = _analyze(index, rel_path, lang, data)
    index.apply(analysis, digest, line_count(data))
    result = _result(index, analysis)
    with store.GraphStore(_store_path(index)) as db:
        _write_file(index, rel_path, lang, data, analysis, result, db=db)
        project_scan.stamp_freshness(db, index.root)
    return result


def _index_batch(req: dict[str, Any]) -> dict[str, Any]:
    files = req.get("files")
    if not isinstance(files, list) or not files:
        raise ProtocolError(ERROR_BAD_REQUEST, "files must be a non-empty list")
    index = _index_for(req)
    index.ensure_loaded()
    filter_ = project_scan.project_filter(
        index.root, context=project_paths.context_or_default()
    )
    results: list[dict[str, Any] | None] = [None] * len(files)
    parsed: list[tuple[int, FileAnalysis, str, str, bytes]] = []
    for position, item in enumerate(files):
        path = item.get("path") if isinstance(item, dict) else None
        try:
            if not isinstance(item, dict):
                raise ProtocolError(
                    ERROR_BAD_REQUEST, "each file entry must be an object"
                )
            rel_path, full = _normalize_path(index, item.get("path"))
            if _skip_path(rel_path) or not filter_.allows_path(rel_path):
                results[position] = {"ok": True, "path": rel_path, "skipped": True}
                continue
            size = _file_size(full)
            if size > MAX_FILE_BYTES:
                results[position] = _skipped_large(rel_path, size)
                continue
            lang = _language(item, rel_path)
            if not filter_.allows(rel_path, lang):
                results[position] = {"ok": True, "path": rel_path, "skipped": True}
                continue
            data = _read_source(index, rel_path, full, item)
            analysis, digest = _analyze(index, rel_path, lang, data)
            parsed.append((position, analysis, digest, lang, data))
        except ProtocolError as exc:
            results[position] = {
                "ok": False,
                "path": path,
                "error": exc.detail,
                "reason": exc.reason,
            }
        except Exception as exc:
            results[position] = {
                "ok": False,
                "path": path,
                "error": str(exc),
                "reason": ERROR_PARSE_FAILED,
            }
    # Apply the whole batch before resolving: bindings must not depend on input order.
    for _, analysis, digest, _, data in parsed:
        index.apply(analysis, digest, line_count(data))
    with store.GraphStore(_store_path(index)) as db:
        for position, analysis, _, lang, data in parsed:
            result = _result(index, analysis)
            _write_file(index, analysis.path, lang, data, analysis, result, db=db)
            results[position] = result
        if parsed:
            project_scan.stamp_freshness(db, index.root)
    return {"ok": True, "op": "index_batch", "results": results}


def _prepare(req: dict[str, Any]) -> dict[str, Any]:
    index = _index_for(req)
    raw = req.get("paths")
    if not isinstance(raw, list):
        raise ProtocolError(ERROR_BAD_REQUEST, "paths must be a list")
    filter_ = project_scan.project_filter(
        index.root, context=project_paths.context_or_default()
    )
    paths: set[str] = set()
    for item in raw:
        rel_path, _ = _normalize_path(index, item)
        lang = EXTENSIONS.get(os.path.splitext(rel_path)[1].lower())
        if not _skip_path(rel_path) and filter_.allows(rel_path, lang):
            paths.add(rel_path)
    return {"ok": True, "op": "prepare", "count": index.prepare(paths)}


def _remove_file(req: dict[str, Any]) -> dict[str, Any]:
    index = _index_for(req)
    rel_path, _ = _normalize_path(index, req.get("path"))
    index.remove(rel_path)
    db_path = str(
        project_paths.graph_db_path(index.root, project_paths.context_or_default())
    )
    if os.path.isfile(db_path):
        with store.GraphStore(db_path) as db:
            db.delete_path_subtree(rel_path)
            project_scan.stamp_freshness(db, index.root)
    return {"ok": True, "op": "remove_file", "path": rel_path}


def _root(req: dict[str, Any]) -> str:
    root = req.get("root")
    if not isinstance(root, str) or not root.strip():
        raise ProtocolError(ERROR_BAD_REQUEST, "root is required")
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        raise ProtocolError(ERROR_ROOT_NOT_FOUND, f"not a directory: {root}")
    return root


def _sync(req: dict[str, Any]) -> dict[str, Any]:
    root = _root(req)
    result = project_scan.sync(root, ENGINE_VERSION, SCHEMA_VERSION)
    return {"ok": True, "op": "sync", **result}


def _status(req: dict[str, Any]) -> dict[str, Any]:
    root = _root(req)
    db_path = str(project_paths.graph_db_path(root, project_paths.context_or_default()))
    if not os.path.isfile(db_path):
        return {
            "ok": True,
            "op": "status",
            "up_to_date": False,
            "db_path": db_path,
            "stats": {
                "nodes": 0,
                "edges": 0,
                "stale": 0,
                "files": 0,
                "symbols": 0,
                "unresolved": 0,
            },
        }
    with store.GraphStore(db_path, readonly=True) as db:
        return {
            "ok": True,
            "op": "status",
            "up_to_date": db.is_up_to_date(root, ENGINE_VERSION, SCHEMA_VERSION),
            "db_path": db_path,
            "stats": db.stats(),
            "meta": db.meta(),
        }


def _dispatch(req: dict[str, Any]) -> dict[str, Any]:
    op = req.get("op")
    if op == "ping":
        return {
            "ok": True,
            "op": "ping",
            "engine_version": ENGINE_VERSION,
            "schema_version": SCHEMA_VERSION,
            "languages": sorted(PARSERS),
            "pid": os.getpid(),
        }
    if op == "index_file":
        return _index_file(req)
    if op == "index_batch":
        return _index_batch(req)
    if op == "prepare":
        return _prepare(req)
    if op == "remove_file":
        return _remove_file(req)
    if op == "sync":
        return _sync(req)
    if op == "status":
        return _status(req)
    raise ProtocolError(ERROR_UNKNOWN_OP, f"unknown op: {op!r}")


def _log(
    trace_id: str, req: dict[str, Any], response: dict[str, Any], elapsed_ms: float
) -> None:
    edge_count = len(response.get("edges", ()))
    unresolved_count = len(response.get("unresolved", ()))
    for item in response.get("results", ()):
        edge_count += len(item.get("edges", ()))
        unresolved_count += len(item.get("unresolved", ()))
    stats = response.get("stats")
    if req.get("op") == "sync" and isinstance(stats, dict):
        edge_count = int(stats.get("edges") or 0)
        unresolved_count = int(stats.get("unresolved") or 0)
    logger.info(
        json.dumps(
            {
                "ts": format_utc_timestamp(),
                "msg": Event.GRAPH_INDEXER,
                "trace_id": trace_id,
                "op": req.get("op"),
                "project": req.get("root"),
                "file": req.get("path"),
                "elapsed_ms": round(elapsed_ms, 2),
                "edge_count": edge_count,
                "unresolved_count": unresolved_count,
            }
        )
    )


def handle_line(raw: str) -> dict[str, Any]:
    trace_id = uuid.uuid4().hex[:16]
    started = time.perf_counter()
    req: dict[str, Any] = {}
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ProtocolError(ERROR_BAD_REQUEST, "request must be a JSON object")
        req = parsed
        response = _dispatch(req)
    except ProtocolError as exc:
        response = {
            "ok": False,
            "op": req.get("op"),
            "error": exc.detail,
            "reason": exc.reason,
        }
        path = exc.path or req.get("path")
        if path:
            response["path"] = path
    except json.JSONDecodeError as exc:
        response = {
            "ok": False,
            "error": f"invalid json: {exc}",
            "reason": ERROR_BAD_REQUEST,
        }
    except Exception as exc:
        logger.error(
            json.dumps(
                {
                    "ts": format_utc_timestamp(),
                    "msg": Event.GRAPH_INTERNAL_ERROR,
                    "error": traceback.format_exc(),
                },
                ensure_ascii=False,
            )
        )
        response = {
            "ok": False,
            "op": req.get("op"),
            "error": str(exc),
            "reason": ERROR_INTERNAL,
        }
    _log(trace_id, req, response, (time.perf_counter() - started) * 1000)
    return response


def _log_marker_error(phase: str, exc: BaseException) -> None:
    logger.warning(
        json.dumps(
            {
                "ts": format_utc_timestamp(),
                "msg": Event.GRAPH_MARKER_ERROR,
                "phase": phase,
                "error": str(exc),
            },
            ensure_ascii=False,
        )
    )


def _install_stop_handlers() -> None:
    def _stop(_signum: int, _frame: FrameType | None) -> None:
        raise SystemExit(0)

    capture_stop_handlers(_stop)


def main() -> int:
    """Read requests until stdin closes; stdout carries protocol lines only."""
    root = registered_root()
    registered = False
    if root:
        try:
            indexer_marker.register(root)
            registered = True
        except OSError as exc:
            _log_marker_error("register", exc)
    _install_stop_handlers()
    try:
        for raw in sys.stdin.buffer:
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            response = handle_line(text)
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        ignore_stop_signals()
        if registered:
            try:
                indexer_marker.unregister(root)
            except OSError as exc:
                _log_marker_error("cleanup", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
