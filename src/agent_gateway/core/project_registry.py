"""Tenant project registry and project-path whitelist."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from agent_gateway.core import config as gateway_config
from agent_gateway.core import db as gateway_db
from agent_gateway.core.conventions import (
    ERROR_PROJECT_PATH_DENIED,
    format_utc_timestamp,
)
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import ScopeError
from agent_gateway.core.tenant import TenantContext, current_tenant_context

logger = logging.getLogger("graph")
REGISTRY_FILE = "projects.json"
LOCK_FILE = "projects.lock"


@dataclass(frozen=True)
class ProjectEntry:
    project_id: str
    root: str
    tenant_id: str


class ProjectPathDenied(ScopeError):
    code = ERROR_PROJECT_PATH_DENIED
    error_code = ERROR_PROJECT_PATH_DENIED

    def __init__(self, message: str, *, reason: str = "") -> None:
        self.reason = reason or "denied"
        super().__init__(message, code=ERROR_PROJECT_PATH_DENIED)


def _log_denied(
    reason: str, context: TenantContext | None, request_id: str = ""
) -> None:
    payload: dict[str, Any] = {
        "ts": format_utc_timestamp(),
        "msg": str(Event.PROJECT_PATH_DENIED),
        "event": str(Event.PROJECT_PATH_DENIED),
        "reason": reason,
    }
    if context is not None:
        payload["tenant_id"] = context.tenant_id
    if request_id:
        payload["request_id"] = request_id
    logger.warning(json.dumps(payload, ensure_ascii=False))


def _context(
    context: TenantContext | None = None,
) -> TenantContext:
    ctx = context if context is not None else current_tenant_context()
    if ctx is None:
        raise ProjectPathDenied("tenant context is required", reason="context_missing")
    return ctx


def registry_path(context: TenantContext) -> Path:
    return Path(context.root) / REGISTRY_FILE


def _lock_path(context: TenantContext) -> Path:
    return Path(context.root) / LOCK_FILE


@contextmanager
def _registry_lock(context: TenantContext, *, exclusive: bool) -> Iterator[None]:
    Path(context.root).mkdir(parents=True, exist_ok=True)
    with open(_lock_path(context), "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _absolute_root(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("project root must be a non-empty string")
    if "\x00" in raw:
        raise ValueError("project root contains NUL")
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded):
        raise ValueError("project root must be absolute")
    return os.path.abspath(os.path.normpath(expanded))


def _canonical_root(raw: object) -> str:
    return os.path.realpath(_absolute_root(raw))


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    index = 1
    while True:
        candidate = path.with_name(f"{path.name}-{index}")
        if not candidate.exists():
            return candidate
        index += 1


def _quarantine_registry(path: Path, context: TenantContext) -> None:
    if not path.exists():
        return
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target_dir = gateway_db.trash_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_path(
        target_dir / f"{path.name}.{context.tenant_id}.corrupt-{stamp}"
    )
    shutil.move(str(path), str(target))


def _parse_entries(
    raw: Any, context: TenantContext, *, canonicalize: bool = False
) -> list[ProjectEntry]:
    if isinstance(raw, dict):
        raw_items = raw.get("projects")
        if raw_items is None:
            raw_items = [
                {**value, "project_id": key}
                for key, value in raw.items()
                if isinstance(value, dict)
            ]
    elif isinstance(raw, list):
        raw_items = raw
    else:
        raise ValueError("project registry must be a list or object")
    if not isinstance(raw_items, list):
        raise ValueError("project registry projects must be a list")
    entries: list[ProjectEntry] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        project_id = str(item.get("project_id") or item.get("id") or "").strip()
        if not project_id:
            continue
        tenant_id = str(item.get("tenant_id") or context.tenant_id).strip()
        if tenant_id != context.tenant_id:
            continue
        try:
            raw_root = item.get("root") or item.get("path")
            root = (
                _canonical_root(raw_root) if canonicalize else _absolute_root(raw_root)
            )
        except ValueError:
            continue
        entries.append(
            ProjectEntry(
                project_id=project_id,
                root=root,
                tenant_id=context.tenant_id,
            )
        )
    return entries


def _config_entries(context: TenantContext) -> list[ProjectEntry]:
    raw = gateway_config.raw("projects", None, context=context)
    if raw is None:
        return []
    try:
        return _parse_entries(raw, context, canonicalize=True)
    except ValueError:
        _log_denied("registry_invalid", context)
        return []


def _dedupe(entries: list[ProjectEntry]) -> tuple[ProjectEntry, ...]:
    seen: set[str] = set()
    deduped: list[ProjectEntry] = []
    for entry in entries:
        if entry.project_id in seen:
            continue
        seen.add(entry.project_id)
        deduped.append(entry)
    return tuple(deduped)


def _read_file_entries_unlocked(ctx: TenantContext) -> list[ProjectEntry]:
    path = registry_path(ctx)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _parse_entries(raw, ctx)
    except (OSError, ValueError, TypeError) as exc:
        _quarantine_registry(path, ctx)
        _log_denied("registry_corrupt", ctx)
        raise ProjectPathDenied(
            "project registry is invalid", reason="registry_corrupt"
        ) from exc


def _read_entries_unlocked(ctx: TenantContext) -> list[ProjectEntry]:
    return _read_file_entries_unlocked(ctx) + _config_entries(ctx)


def _write_entries_unlocked(ctx: TenantContext, entries: list[ProjectEntry]) -> Path:
    path = registry_path(ctx)
    payload = {
        "tenant_id": ctx.tenant_id,
        "projects": [
            {
                "project_id": entry.project_id,
                "root": entry.root,
                "tenant_id": entry.tenant_id,
            }
            for entry in entries
            if entry.tenant_id == ctx.tenant_id
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=".projects-", suffix=".json", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return path


def list_projects(context: TenantContext | None = None) -> tuple[ProjectEntry, ...]:
    ctx = _context(context)
    with _registry_lock(ctx, exclusive=False):
        return _dedupe(_read_entries_unlocked(ctx))


def write_projects(
    entries: list[ProjectEntry], context: TenantContext | None = None
) -> Path:
    ctx = _context(context)
    with _registry_lock(ctx, exclusive=True):
        return _write_entries_unlocked(ctx, entries)


def register_project(
    context: TenantContext | None,
    project_id: str,
    root: str,
) -> ProjectEntry:
    ctx = _context(context)
    pid = str(project_id or "").strip()
    if not pid:
        raise ScopeError("project_id must not be empty", code="scope_invalid")
    canonical = _canonical_root(root)
    entry = ProjectEntry(
        project_id=pid,
        root=canonical,
        tenant_id=ctx.tenant_id,
    )
    with _registry_lock(ctx, exclusive=True):
        existing = [
            item
            for item in _dedupe(_read_file_entries_unlocked(ctx))
            if item.project_id != pid
        ]
        existing.append(entry)
        _write_entries_unlocked(ctx, existing)
    return entry


def _validate_ownership(ctx: TenantContext, entry: ProjectEntry) -> None:
    if ctx.tenant_id == "local":
        return
    from agent_gateway.core import project_config

    try:
        project_config.load_project_config(entry.root, ctx)
    except ScopeError as exc:
        _log_denied("tenant_mismatch", ctx)
        raise ProjectPathDenied(
            "project ownership.tenant does not match tenant",
            reason="tenant_mismatch",
        ) from exc


def _matches_root(candidate: str, root: str) -> bool:
    try:
        return os.path.commonpath([candidate, root]) == root
    except ValueError:
        return False


def _root_still_contained(entry: ProjectEntry) -> bool:
    return os.path.realpath(entry.root) == entry.root


def resolve_project_path(
    context: TenantContext | None,
    raw_path: str,
) -> ProjectEntry:
    ctx = _context(context)
    raw = str(raw_path or "").strip()
    if not raw:
        _log_denied("path_empty", ctx)
        raise ProjectPathDenied("project path must not be empty", reason="path_empty")
    entries = list_projects(ctx)
    for entry in entries:
        if entry.project_id == raw:
            if not _root_still_contained(entry):
                _log_denied("path_escape", ctx)
                raise ProjectPathDenied(
                    "project root was replaced by a symlink", reason="path_escape"
                )
            _validate_ownership(ctx, entry)
            return entry
    if "\x00" in raw:
        _log_denied("path_invalid", ctx)
        raise ProjectPathDenied("project path is invalid", reason="path_invalid")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        _log_denied("path_not_absolute", ctx)
        raise ProjectPathDenied(
            "project path must be absolute", reason="path_not_absolute"
        )
    normalized = os.path.abspath(os.path.normpath(expanded))
    real = os.path.realpath(normalized)
    lexical_match: ProjectEntry | None = None
    for entry in entries:
        if not _root_still_contained(entry):
            continue
        if _matches_root(real, entry.root):
            _validate_ownership(ctx, entry)
            return entry
        if lexical_match is None and _matches_root(normalized, entry.root):
            lexical_match = entry
    if lexical_match is not None:
        _log_denied("path_escape", ctx)
        raise ProjectPathDenied(
            "project path escapes registered root", reason="path_escape"
        )
    ancestor = os.path.dirname(normalized)
    while ancestor and ancestor != os.path.dirname(ancestor):
        ancestor_real = os.path.realpath(ancestor)
        for entry in entries:
            if _matches_root(ancestor_real, entry.root):
                _log_denied("path_escape", ctx)
                raise ProjectPathDenied(
                    "project path escapes registered root", reason="path_escape"
                )
        ancestor = os.path.dirname(ancestor)
    _log_denied("path_not_registered", ctx)
    raise ProjectPathDenied(
        "project path is not registered", reason="path_not_registered"
    )
