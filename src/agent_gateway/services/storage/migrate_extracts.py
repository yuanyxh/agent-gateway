"""Tenant/scope-confined Extracts migration with backup, cursor and validation report."""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    WikiPage,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import bound_scope_id
from agent_gateway.core.tenant import current_tenant_context
from agent_gateway.core.types import BoundaryError, JsonValue
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage import wiki_tools
from agent_gateway.services.storage.provenance import (
    EXCERPT_CHARS,
    classify_fabrication,
    resolve_git_provenance,
    split_claim_units,
)
from agent_gateway.services.storage.wiki_tools import (
    CACHE_REL,
    CLAIMS_FILE,
    SCOPE_INVALID,
    _notes_dir,
    _trace_id,
    compile_claims,
    wiki_dir,
)

__all__ = [
    "ClaimSplitResult",
    "MigrationResult",
    "ReconcileResult",
    "migrate_extracts",
    "reconcile_claim_granularity",
    "reconcile_wiki_provenance",
    "wiki_dir",
]

BATCH_SIZE = 20
TIMEOUT_SECONDS = 30
GIT_BUDGET_RESERVE_SECONDS = 2.0
MAX_READ_BYTES = 2 * 1024 * 1024
BACKUP_PREFIX = ".bak-extracts-migration-"
PROVENANCE_BACKUP_PREFIX = ".bak-wiki-provenance-"
CLAIM_SPLIT_BACKUP_PREFIX = ".bak-wiki-claim-split-"
REPORT_FILE = "migration-report.json"
CLAIM_SPLIT_REPORT_FILE = "claim-split-report.json"
SOURCE_RE = re.compile(
    r"(?im)^(?:\s*(?:source|出处|来源)\s*[:：]\s*(\S+)|.*?\[[^\]]*\]\((sources/[^)]+)\))"
)
FABRICATED_MARKERS = ("编造", "部分编造", "fabricated", "partial_fabricated")
FRONTMATTER = "---\n"


@dataclass(frozen=True)
class MigrationResult:
    total: int
    migrated: int
    stale: int
    fabricated: int
    partial_fabricated: int
    errors: int
    processed: int
    next_cursor: str
    truncated: bool
    backup_dir: str
    report_path: str
    stale_items: tuple[str, ...]
    fabricated_items: tuple[str, ...]
    reason_code: str = ""
    trace_id: str = ""
    historical_marker_items: tuple[str, ...] = ()
    provenance_counts: dict[str, JsonValue] | None = None


def _scope_error(trace_id: str, message: str) -> BoundaryError:
    from agent_gateway.core.memory_domain import DomainBoundaryError

    return DomainBoundaryError(
        "storage.scope",
        f"{SCOPE_INVALID}: {message}",
        reason_code=SCOPE_INVALID,
        trace_id=trace_id,
        request_id="req-migrate",
    )


def _backup_error(trace_id: str, message: str) -> Exception:
    from agent_gateway.core.memory_domain import DomainBoundaryError

    return DomainBoundaryError(
        "storage.backup",
        message,
        reason_code="invalid_request",
        trace_id=trace_id,
        request_id="req-migrate",
    )


def _notes_root(context: Any) -> Path:
    return Path(_notes_dir(context)).resolve()


def _source_path(source: Path, context: Any, trace_id: str) -> tuple[Path, Path, Path]:
    notes = _notes_root(context)
    expected = wiki_layout.require_inside(notes, notes / "Extracts")
    try:
        resolved = wiki_layout.require_inside(notes, source)
    except BoundaryError as exc:
        raise _scope_error(trace_id, str(exc)) from exc
    if resolved != expected and expected not in resolved.parents:
        raise _scope_error(trace_id, "source outside current tenant/scope Extracts")
    target = wiki_dir(context)
    return resolved, target, notes


def _backup(source: Path, notes: Path, trace_id: str) -> Path:
    name = f"{BACKUP_PREFIX}{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    try:
        backup = wiki_layout.require_inside(notes, notes / name)
        shutil.copytree(source, backup)
        source_hashes = {
            path.relative_to(source).as_posix(): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in sorted(source.rglob("*"))
            if path.is_file()
        }
        backup_hashes = {
            path.relative_to(backup).as_posix(): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in sorted(backup.rglob("*"))
            if path.is_file()
        }
        if source_hashes != backup_hashes:
            raise OSError("migration backup hash mismatch")
    except (BoundaryError, OSError) as exc:
        raise _backup_error(trace_id, f"migration backup failed: {exc}") from exc
    return backup


def _extract_source(text: str) -> str:
    match = SOURCE_RE.search(text)
    if match:
        return str(match.group(1) or match.group(2) or "").strip()
    return ""


def _title_from(path: Path, text: str) -> str:
    heading = re.search(r"(?m)^#\s+(.+)$", text)
    if heading:
        return heading.group(1).strip()[:200]
    return path.stem


def _body_from(text: str) -> str:
    if text.startswith(FRONTMATTER):
        end = text.find("\n" + FRONTMATTER, len(FRONTMATTER))
        if end >= 0:
            return text[end + len(FRONTMATTER) + 1 :].strip()
    return text.strip()


def _scope_for(context: Any) -> ScopeRef:
    ctx = context if context is not None else current_tenant_context()
    tenant_id = str(getattr(ctx, "tenant_id", "local") or "local")
    return ScopeRef(
        tenant_id=tenant_id,
        scope_id=bound_scope_id(context) or tenant_public_scope_id(tenant_id),
    )


def _access_for(scope: ScopeRef, diag: Diagnostics) -> AccessPolicy:
    principal = Principal(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id or "migration",
        readable_scope_ids=(scope.scope_id,),
    )
    return AccessPolicy(
        principal=principal,
        scope_filter=ScopeFilter(
            tenant_id=scope.tenant_id,
            readable_scope_ids=(scope.scope_id,),
            active_scope_id=scope.scope_id,
        ),
        mode="personal",
        diagnostics=diag,
    )


def _page_for(
    path: Path,
    rel: str,
    text: str,
    scope: ScopeRef,
    diag: Diagnostics,
    notes_root: Path,
    provenance_rel: str = "",
    truncated: bool = False,
) -> tuple[WikiPage, str, str, str, str, str, bool, str]:
    body = _body_from(text)
    source_ref = _extract_source(text)
    title = _title_from(path, text)
    digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^a-zA-Z0-9一-鿿_-]+", "-", path.stem).strip("-") or "note"
    page_id = f"migrated-{digest}"
    marker = (
        "partial_fabricated"
        if "部分编造" in text or "partial_fabricated" in text
        else ("fabricated" if any(item in text for item in FABRICATED_MARKERS) else "")
    )
    fabrication, fabrication_reason = classify_fabrication(text)
    history_reason = fabrication_reason if fabrication == "historical_marker" else ""
    effective_source = ""
    confidence = 0.0
    git_reason = ""
    if source_ref:
        provenance_kind = "explicit"
        effective_source = source_ref
        confidence = 0.8
    elif fabrication != "current_fabrication":
        effective_rel = provenance_rel
        if not effective_rel:
            try:
                effective_rel = (
                    path.resolve().relative_to(notes_root.resolve()).as_posix()
                )
            except ValueError:
                effective_rel = ""
        git_source, _sha, git_reason = (
            resolve_git_provenance(notes_root, effective_rel)
            if effective_rel
            else ("", "", "outside_notes_root")
        )
        if git_source:
            provenance_kind = "git"
            effective_source = git_source
            confidence = 0.6
        else:
            provenance_kind = "none"
    else:
        provenance_kind = "none"
    stale = fabrication == "current_fabrication" or not effective_source
    status = ClaimStatus.STALE if stale else ClaimStatus.ACTIVE
    evidence = (
        (
            Evidence(
                id=f"ev-{digest}",
                excerpt=body[:400],
                source_ref=effective_source,
                status=status.value,
                diagnostics=diag,
            ),
        )
        if not stale
        else ()
    )
    claim = Claim(
        id=f"claim-{digest}",
        claim=body or title,
        confidence=0.0 if stale else confidence,
        source=effective_source,
        updated=time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
        status=status,
        evidence=evidence,
        diagnostics=diag,
    )
    page = WikiPage(
        id=page_id,
        path=f"syntheses/{slug}-{digest}.md",
        title=title,
        scope=scope,
        owner="migration",
        acl=(scope.tenant_id,),
        version=1,
        content_hash="",
        claims=(claim,),
        status="stale" if stale else "active",
        diagnostics=diag,
    )
    return (
        page,
        marker,
        "stale" if stale else "",
        provenance_kind,
        history_reason,
        git_reason,
        truncated,
        fabrication,
    )


def migrate_extracts(
    source: Path,
    *,
    context: Any = None,
    cursor: str = "",
    batch_size: int = BATCH_SIZE,
    trace_id: str = "",
) -> MigrationResult:
    """Migrate one batch of Extracts into the tenant/scope wiki with backup and report."""
    tid = _trace_id(trace_id)
    if cursor and not (cursor.isascii() and cursor.isdigit()):
        raise _backup_error(tid, "invalid_cursor")
    resolved_source, target, notes = _source_path(source, context, tid)
    report_path = wiki_layout.require_inside(notes, notes / CACHE_REL / REPORT_FILE)
    offset = int(cursor) if cursor else 0
    previous = _load_report(report_path) if offset > 0 else {}
    backup_raw = str(previous.get("backup_dir") or "")
    backup = (
        Path(backup_raw)
        if backup_raw and Path(backup_raw).is_dir()
        else _backup(resolved_source, notes, tid)
    )
    diag = Diagnostics(
        trace_id=tid, request_id="req-migrate", reason_code="", negotiation=()
    )
    scope = _scope_for(context)
    access = _access_for(scope, diag)
    store = LocalDocumentStore(context)
    files = sorted(path for path in resolved_source.rglob("*.md") if path.is_file())
    size = min(max(1, batch_size), BATCH_SIZE)
    batch = files[offset : offset + size]
    deadline = time.monotonic() + TIMEOUT_SECONDS
    items: list[dict[str, JsonValue]] = []
    stale_items: list[str] = []
    fabricated_items: list[str] = []
    historical_marker_items: list[str] = []
    truncated_items: list[str] = []
    error_items: list[dict[str, JsonValue]] = []
    git_reasons: dict[str, int] = {}
    provenance_counts = {"explicit": 0, "git": 0, "none": 0}
    migrated = stale = fabricated = partial = errors = 0
    processed = 0
    timed_out = False
    for path in batch:
        if time.monotonic() + GIT_BUDGET_RESERVE_SECONDS >= deadline:
            timed_out = True
            break
        rel = path.relative_to(resolved_source).as_posix()
        try:
            raw = path.read_bytes()
            truncated = len(raw) > MAX_READ_BYTES
            text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
            (
                page,
                marker,
                stale_flag,
                provenance_kind,
                history_reason,
                git_reason,
                _truncated,
                fabrication,
            ) = _page_for(path, rel, text, scope, diag, notes, truncated=truncated)
            put = store.put(page, access=access, diagnostics=diag)
            if not put.ok:
                errors += 1
                error_items.append(
                    {"rel_path": rel, "status": "error", "reason": put.reason_code}
                )
                items.append(
                    {"rel_path": rel, "status": "error", "reason": put.reason_code}
                )
            else:
                migrated += 1
                provenance_counts[provenance_kind] += 1
                if git_reason:
                    git_reasons[git_reason] = git_reasons.get(git_reason, 0) + 1
                if history_reason:
                    historical_marker_items.append(rel)
                if truncated:
                    truncated_items.append(rel)
                if stale_flag:
                    stale += 1
                    stale_items.append(rel)
                if fabrication == "current_fabrication" and marker:
                    if marker == "partial_fabricated":
                        partial += 1
                    else:
                        fabricated += 1
                    fabricated_items.append(rel)
                items.append(
                    {
                        "rel_path": rel,
                        "target_path": page.path,
                        "status": page.status,
                        "stale": bool(stale_flag),
                        "marker": marker
                        if fabrication == "current_fabrication"
                        else "",
                        "source": page.claims[0].source,
                        "provenance": provenance_kind,
                        "truncated": truncated,
                    }
                )
        except (OSError, BoundaryError, ValueError) as exc:
            errors += 1
            error_items.append({"rel_path": rel, "status": "error", "reason": str(exc)})
            items.append({"rel_path": rel, "status": "error", "reason": str(exc)})
        processed += 1
    cumulative_items = [*previous.get("items", []), *items]
    cumulative_stale = [*previous.get("stale_items", []), *stale_items]
    cumulative_fabricated = [
        *previous.get("fabricated_items", []),
        *fabricated_items,
    ]
    cumulative_historical = [
        *previous.get("historical_marker_items", []),
        *historical_marker_items,
    ]
    cumulative_truncated = [
        *previous.get("truncated_items", []),
        *truncated_items,
    ]
    cumulative_errors = [*previous.get("error_items", []), *error_items]
    previous_counts = previous.get("provenance_counts") or {}
    total_provenance: dict[str, JsonValue] = {
        kind: int(previous_counts.get(kind, 0)) + provenance_counts[kind]
        for kind in provenance_counts
    }
    previous_reasons = previous.get("git_reasons") or {}
    total_reasons: dict[str, JsonValue] = {
        key: int(previous_reasons.get(key, 0)) + value
        for key, value in git_reasons.items()
    }
    for key, value in previous_reasons.items():
        total_reasons.setdefault(str(key), int(value))
    next_offset = offset + processed
    next_cursor = str(next_offset) if next_offset < len(files) else ""
    if timed_out:
        next_cursor = str(next_offset)
    report: dict[str, JsonValue] = {
        "total": len(files),
        "processed": next_offset,
        "migrated": int(previous.get("migrated", 0)) + migrated,
        "stale": int(previous.get("stale", 0)) + stale,
        "fabricated": int(previous.get("fabricated", 0)) + fabricated,
        "partial_fabricated": int(previous.get("partial_fabricated", 0)) + partial,
        "errors": int(previous.get("errors", 0)) + errors,
        "backup_dir": str(backup),
        "next_cursor": next_cursor,
        "stale_items": cumulative_stale,
        "fabricated_items": cumulative_fabricated,
        "historical_marker_items": cumulative_historical,
        "truncated_items": cumulative_truncated,
        "error_items": cumulative_errors,
        "git_reasons": total_reasons,
        "provenance_counts": total_provenance,
        "items": cumulative_items,
        "trace_id": tid,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not next_cursor:
        cursor = ""
        while True:
            compiled = compile_claims(
                target, context=context, cursor=cursor, trace_id=tid
            )
            cursor = compiled.next_cursor
            if not cursor:
                break
        cache_lines = (
            report_path.parent.joinpath(CLAIMS_FILE)
            .read_text(encoding="utf-8")
            .splitlines()
        )
        expected_claims = sum(
            len(page.claims) for page in wiki_tools._valid_pages(target)
        )
        if len(cache_lines) != expected_claims or compiled.claims != expected_claims:
            raise _backup_error(tid, "compiled claims count mismatch")
    return MigrationResult(
        total=len(files),
        migrated=migrated,
        stale=stale,
        fabricated=fabricated,
        partial_fabricated=partial,
        errors=errors,
        processed=next_offset,
        next_cursor=next_cursor,
        truncated=bool(next_cursor),
        backup_dir=str(backup),
        report_path=str(report_path),
        stale_items=tuple(cumulative_stale),
        fabricated_items=tuple(cumulative_fabricated),
        reason_code=ERROR_BUDGET_EXCEEDED if timed_out else "",
        trace_id=tid,
        historical_marker_items=tuple(cumulative_historical),
        provenance_counts=total_provenance,
    )


def _load_report(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class ReconcileResult:
    total: int
    processed: int
    upgraded: int
    unchanged: int
    still_stale: int
    errors: int
    historical_marker_items: tuple[str, ...]
    still_stale_items: tuple[str, ...]
    report_path: str
    truncated_items: tuple[str, ...] = ()
    error_items: tuple[dict[str, JsonValue], ...] = ()
    git_reasons: dict[str, JsonValue] | None = None
    provenance_counts: dict[str, JsonValue] | None = None
    backup_dir: str = ""
    next_cursor: str = ""
    trace_id: str = ""


def _default_backup_dir(notes: Path) -> Path:
    candidates = sorted(
        (p for p in notes.glob(f"{BACKUP_PREFIX}*") if p.is_dir()),
        key=lambda p: p.name,
    )
    if not candidates:
        raise FileNotFoundError("no extracts migration backup found")
    return candidates[-1]


def reconcile_wiki_provenance(
    *,
    context: Any = None,
    source_backup: Path | None = None,
    dry_run: bool = True,
    cursor: str = "",
    batch_size: int = BATCH_SIZE,
    trace_id: str = "",
) -> ReconcileResult:
    """Reconcile wiki provenance from the original Extracts backup and notes git."""
    tid = _trace_id(trace_id)
    if cursor and not (cursor.isascii() and cursor.isdigit()):
        raise _backup_error(tid, "invalid_cursor")
    notes = _notes_root(context)
    target = wiki_dir(context)
    backup = Path(source_backup) if source_backup else _default_backup_dir(notes)
    report_path = wiki_layout.require_inside(
        notes, notes / CACHE_REL / "provenance-reconcile-report.json"
    )
    offset = int(cursor) if cursor else 0
    previous = _load_report(report_path) if offset > 0 else {}
    if offset > 0:
        try:
            previous_processed = int(previous.get("processed", -1))
        except (TypeError, ValueError):
            previous_processed = -1
        if previous_processed != offset or bool(previous.get("dry_run")) != dry_run:
            raise _backup_error(tid, "cursor_report_mismatch")
    migration_report = _load_report(notes / CACHE_REL / "migration-report.json")
    entries = [
        item
        for item in migration_report.get("items", [])
        if isinstance(item, dict) and "rel_path" in item and "target_path" in item
    ]
    size = min(max(1, batch_size), BATCH_SIZE)
    batch = entries[offset : offset + size]
    diag = Diagnostics(
        trace_id=tid, request_id="req-reconcile", reason_code="", negotiation=()
    )
    scope = _scope_for(context)
    access = _access_for(scope, diag)
    store = LocalDocumentStore(context)
    backup_snapshot = str(previous.get("backup_dir") or "")
    if offset == 0:
        backup_snapshot = str(_load_report(report_path).get("backup_dir") or "")
    if (
        not dry_run
        and offset == 0
        and not (backup_snapshot and Path(backup_snapshot).is_dir())
    ):
        backup_snapshot = str(_snapshot_wiki(notes, target, tid))
    deadline = time.monotonic() + TIMEOUT_SECONDS
    upgraded = unchanged = still_stale = errors = 0
    historical: list[str] = []
    stale_items: list[str] = []
    truncated_items: list[str] = []
    error_items: list[dict[str, JsonValue]] = []
    git_reasons: dict[str, int] = {}
    counts = {"explicit": 0, "git": 0, "none": 0}
    processed = 0
    timed_out = False
    for entry in batch:
        if time.monotonic() + GIT_BUDGET_RESERVE_SECONDS >= deadline:
            timed_out = True
            break
        rel = str(entry["rel_path"])
        target_path = str(entry["target_path"])
        src = backup / rel
        try:
            raw = src.read_bytes()
            truncated = len(raw) > MAX_READ_BYTES
            text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
            (
                page,
                _marker,
                stale_flag,
                provenance_kind,
                history_reason,
                git_reason,
                _truncated,
                _fabrication,
            ) = _page_for(
                src,
                rel,
                text,
                scope,
                diag,
                notes,
                provenance_rel=f"Extracts/{rel}",
                truncated=truncated,
            )
            current = wiki_tools.wiki_get(target_path)
            changed = (
                page.claims[0].source != current.claims[0].source
                or page.status != current.status
                or page.claims[0].confidence != current.claims[0].confidence
            )
            if not dry_run and changed:
                updated = replace(
                    page, path=target_path, version=current.version, content_hash=""
                )
                put = store.put(
                    updated,
                    access=access,
                    diagnostics=diag,
                    expected_version=current.version,
                )
                if not put.ok:
                    errors += 1
                    error_items.append(
                        {"rel_path": rel, "status": "error", "reason": put.reason_code}
                    )
                    processed += 1
                    continue
            counts[provenance_kind] += 1
            if git_reason:
                git_reasons[git_reason] = git_reasons.get(git_reason, 0) + 1
            if history_reason:
                historical.append(rel)
            if truncated:
                truncated_items.append(rel)
            if stale_flag:
                still_stale += 1
                stale_items.append(rel)
            elif current.status == "stale":
                upgraded += 1
            else:
                unchanged += 1
        except (OSError, BoundaryError, ValueError, KeyError) as exc:
            errors += 1
            error_items.append({"rel_path": rel, "status": "error", "reason": str(exc)})
        processed += 1
    next_offset = offset + processed
    next_cursor = str(next_offset) if next_offset < len(entries) else ""
    if timed_out:
        next_cursor = str(next_offset)
    previous_counts = previous.get("provenance_counts") or {}
    total_counts: dict[str, JsonValue] = {
        kind: int(previous_counts.get(kind, 0)) + counts[kind] for kind in counts
    }
    previous_reasons = previous.get("git_reasons") or {}
    total_reasons: dict[str, JsonValue] = {
        key: int(previous_reasons.get(key, 0)) + value
        for key, value in git_reasons.items()
    }
    for key, value in previous_reasons.items():
        total_reasons.setdefault(str(key), int(value))
    cumulative_historical = [*previous.get("historical_marker_items", []), *historical]
    cumulative_stale = [*previous.get("still_stale_items", []), *stale_items]
    cumulative_truncated = [*previous.get("truncated_items", []), *truncated_items]
    cumulative_errors = [*previous.get("error_items", []), *error_items]
    result_report: dict[str, JsonValue] = {
        "total": len(entries),
        "processed": next_offset,
        "dry_run": dry_run,
        "upgraded": int(previous.get("upgraded", 0)) + upgraded,
        "unchanged": int(previous.get("unchanged", 0)) + unchanged,
        "still_stale": int(previous.get("still_stale", 0)) + still_stale,
        "errors": int(previous.get("errors", 0)) + errors,
        "historical_marker_items": cumulative_historical,
        "still_stale_items": cumulative_stale,
        "truncated_items": cumulative_truncated,
        "error_items": cumulative_errors,
        "git_reasons": total_reasons,
        "provenance_counts": total_counts,
        "backup_dir": backup_snapshot,
        "next_cursor": next_cursor,
        "trace_id": tid,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(result_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not dry_run and not next_cursor:
        cursor_value = ""
        while True:
            compiled = compile_claims(
                target, context=context, cursor=cursor_value, trace_id=tid
            )
            cursor_value = compiled.next_cursor
            if not cursor_value:
                break
        cache_lines = (
            report_path.parent.joinpath(CLAIMS_FILE)
            .read_text(encoding="utf-8")
            .splitlines()
        )
        expected_claims = sum(
            len(page.claims) for page in wiki_tools._valid_pages(target)
        )
        if len(cache_lines) != expected_claims or compiled.claims != expected_claims:
            raise _backup_error(tid, "compiled claims count mismatch")
    return ReconcileResult(
        total=len(entries),
        processed=next_offset,
        upgraded=int(previous.get("upgraded", 0)) + upgraded,
        unchanged=int(previous.get("unchanged", 0)) + unchanged,
        still_stale=int(previous.get("still_stale", 0)) + still_stale,
        errors=int(previous.get("errors", 0)) + errors,
        historical_marker_items=tuple(cumulative_historical),
        still_stale_items=tuple(cumulative_stale),
        truncated_items=tuple(cumulative_truncated),
        error_items=tuple(cumulative_errors),
        git_reasons=total_reasons,
        provenance_counts=total_counts,
        report_path=str(report_path),
        backup_dir=backup_snapshot,
        next_cursor=next_cursor,
        trace_id=tid,
    )


def _snapshot_wiki(
    notes: Path,
    target: Path,
    tid: str,
    prefix: str = PROVENANCE_BACKUP_PREFIX,
) -> Path:
    snapshot = notes / (
        f"{prefix}{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    )
    wiki_layout.require_inside(notes, snapshot)
    staging = notes / f".staging-{snapshot.name}"
    wiki_layout.require_inside(notes, staging)
    try:
        shutil.copytree(target, staging / "wiki")
        cache_dir = notes / CACHE_REL
        if cache_dir.is_dir():
            shutil.copytree(cache_dir, staging / CACHE_REL.name)
        os.replace(staging, snapshot)
    except (OSError, BoundaryError) as exc:
        if staging.exists():
            try:
                trash = Path.home() / ".Trash" / staging.name
                trash.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(staging), str(trash))
            except (OSError, RuntimeError):
                partial = notes / f".bak-wiki-provenance-partial-{uuid.uuid4().hex[:8]}"
                try:
                    os.replace(staging, partial)
                except OSError:
                    pass
        raise _backup_error(tid, f"wiki snapshot failed: {exc}") from exc
    return snapshot


@dataclass(frozen=True)
class ClaimSplitResult:
    total: int
    processed: int
    dry_run: bool
    pages_changed: int
    claims_before: int
    claims_after: int
    dropped: int
    errors: int
    truncated_items: tuple[str, ...]
    dropped_items: tuple[str, ...]
    error_items: tuple[dict[str, JsonValue], ...]
    backup_dir: str
    report_path: str
    next_cursor: str
    trace_id: str


def reconcile_claim_granularity(
    *,
    context: Any = None,
    dry_run: bool = True,
    cursor: str = "",
    batch_size: int = BATCH_SIZE,
    trace_id: str = "",
) -> ClaimSplitResult:
    """Split wiki pages into H2/paragraph claims from the original Extracts backup."""
    tid = _trace_id(trace_id)
    if cursor and not (cursor.isascii() and cursor.isdigit()):
        raise _backup_error(tid, "invalid_cursor")
    notes = _notes_root(context)
    target = wiki_dir(context)
    report_path = wiki_layout.require_inside(
        notes, notes / CACHE_REL / CLAIM_SPLIT_REPORT_FILE
    )
    offset = int(cursor) if cursor else 0
    previous = _load_report(report_path) if offset > 0 else {}
    if offset > 0:
        try:
            previous_processed = int(previous.get("processed", -1))
        except (TypeError, ValueError):
            previous_processed = -1
        if previous_processed != offset or bool(previous.get("dry_run")) != dry_run:
            raise _backup_error(tid, "cursor_report_mismatch")
    source_backup = _default_backup_dir(notes)
    migration_report = _load_report(notes / CACHE_REL / REPORT_FILE)
    entries = [
        item
        for item in migration_report.get("items", [])
        if isinstance(item, dict) and "rel_path" in item and "target_path" in item
    ]
    size = min(max(1, batch_size), BATCH_SIZE)
    batch = entries[offset : offset + size]
    backup_snapshot = str(
        (
            _load_report(report_path).get("backup_dir")
            if offset == 0
            else previous.get("backup_dir")
        )
        or ""
    )
    if (
        not dry_run
        and offset == 0
        and not (backup_snapshot and Path(backup_snapshot).is_dir())
    ):
        backup_snapshot = str(
            _snapshot_wiki(notes, target, tid, prefix=CLAIM_SPLIT_BACKUP_PREFIX)
        )
    diag = Diagnostics(
        trace_id=tid, request_id="req-claim-split", reason_code="", negotiation=()
    )
    scope = _scope_for(context)
    access = _access_for(scope, diag)
    store = LocalDocumentStore(context)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    pages_changed = claims_before = claims_after = dropped = errors = processed = 0
    truncated_items: list[str] = []
    dropped_items: list[str] = []
    error_items: list[dict[str, JsonValue]] = []
    timed_out = False
    for entry in batch:
        if time.monotonic() + GIT_BUDGET_RESERVE_SECONDS >= deadline:
            timed_out = True
            break
        rel = str(entry["rel_path"])
        rel_target = str(entry["target_path"])
        try:
            raw = (source_backup / rel).read_bytes()
            text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
            current = wiki_tools.wiki_get(rel_target)
            primary = current.claims[0]
            units = split_claim_units(text)
            source_chars = collections.Counter(re.sub(r"\s+", "", text))
            unit_chars = collections.Counter(
                re.sub(r"\s+", "", "".join(unit for unit, _ in units))
            )
            missing = sum((source_chars - unit_chars).values())
            if missing:
                dropped += missing
                dropped_items.append(rel)
                errors += 1
                error_items.append(
                    {"rel_path": rel, "status": "error", "reason": "dropped_content"}
                )
                processed += 1
                continue
            claims_before += len(current.claims)
            updated = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
            digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
            unit_source = primary.source
            unit_confidence = primary.confidence
            if (
                not unit_source
                and classify_fabrication(text)[0] == "current_fabrication"
            ):
                git_source, _sha, _reason = resolve_git_provenance(
                    notes, f"Extracts/{rel}"
                )
                if git_source:
                    unit_source = git_source
                    unit_confidence = 0.6
            claims: list[Claim] = []
            for index, (unit, _unit_truncated) in enumerate(units):
                fabrication, _reason = classify_fabrication(unit)
                stale_unit = fabrication == "current_fabrication" or not unit_source
                status = ClaimStatus.STALE if stale_unit else ClaimStatus.ACTIVE
                claims.append(
                    Claim(
                        id=f"claim-{digest}-{index:02d}",
                        claim=unit,
                        confidence=0.0 if stale_unit else unit_confidence,
                        source=unit_source,
                        updated=updated,
                        status=status,
                        evidence=(
                            (
                                Evidence(
                                    id=f"ev-{digest}-{index:02d}",
                                    excerpt=unit[:EXCERPT_CHARS],
                                    source_ref=unit_source,
                                    status=status.value,
                                    diagnostics=diag,
                                ),
                            )
                            if not stale_unit
                            else ()
                        ),
                        diagnostics=diag,
                    )
                )
            page_truncated = any(unit_truncated for _, unit_truncated in units)
            rendered_budget = int(wiki_layout.MAX_PAGE_CHARS * 0.8)
            page_status = (
                "active"
                if any(item.status == ClaimStatus.ACTIVE for item in claims)
                else "stale"
            )
            while len(claims) > 1:
                candidate = replace(
                    current, claims=tuple(claims), status=page_status, content_hash=""
                )
                if len(wiki_layout.render_wiki_page(candidate)) <= rendered_budget:
                    break
                left, right = claims[-2], claims[-1]
                joined = left.claim.rstrip() + "\n\n" + right.claim.lstrip()
                stale_pair = (
                    left.status == ClaimStatus.STALE
                    or right.status == ClaimStatus.STALE
                )
                pair_status = ClaimStatus.STALE if stale_pair else ClaimStatus.ACTIVE
                claims = [
                    *claims[:-2],
                    replace(
                        left,
                        claim=joined,
                        status=pair_status,
                        confidence=0.0 if stale_pair else left.confidence,
                        evidence=(
                            (
                                Evidence(
                                    id=(
                                        left.evidence[0].id
                                        if left.evidence
                                        else f"ev-{digest}-merged"
                                    ),
                                    excerpt=joined[:EXCERPT_CHARS],
                                    source_ref=unit_source,
                                    status=pair_status.value,
                                    diagnostics=diag,
                                ),
                            )
                            if not stale_pair
                            else ()
                        ),
                    ),
                ]
                page_truncated = True
                page_status = (
                    "active"
                    if any(item.status == ClaimStatus.ACTIVE for item in claims)
                    else "stale"
                )
            candidate = replace(
                current, claims=tuple(claims), status=page_status, content_hash=""
            )
            claims_after += len(claims)
            if page_truncated:
                truncated_items.append(rel)
            changed = [item.claim for item in candidate.claims] != [
                item.claim for item in current.claims
            ] or candidate.status != current.status
            if not dry_run and changed:
                put = store.put(
                    candidate,
                    access=access,
                    diagnostics=diag,
                    expected_version=current.version,
                )
                if not put.ok:
                    errors += 1
                    error_items.append(
                        {"rel_path": rel, "status": "error", "reason": put.reason_code}
                    )
                    processed += 1
                    continue
                pages_changed += 1
        except (OSError, BoundaryError, ValueError, KeyError) as exc:
            errors += 1
            error_items.append({"rel_path": rel, "status": "error", "reason": str(exc)})
        processed += 1
    next_offset = offset + processed
    next_cursor = str(next_offset) if (timed_out or next_offset < len(entries)) else ""
    cumulative_truncated = [*previous.get("truncated_items", []), *truncated_items]
    cumulative_dropped = [*previous.get("dropped_items", []), *dropped_items]
    cumulative_errors = [*previous.get("error_items", []), *error_items]
    report: dict[str, JsonValue] = {
        "total": len(entries),
        "processed": next_offset,
        "dry_run": dry_run,
        "pages_changed": int(previous.get("pages_changed", 0)) + pages_changed,
        "claims_before": int(previous.get("claims_before", 0)) + claims_before,
        "claims_after": int(previous.get("claims_after", 0)) + claims_after,
        "dropped": int(previous.get("dropped", 0)) + dropped,
        "errors": int(previous.get("errors", 0)) + errors,
        "truncated_items": cumulative_truncated,
        "dropped_items": cumulative_dropped,
        "error_items": cumulative_errors,
        "backup_dir": backup_snapshot,
        "next_cursor": next_cursor,
        "trace_id": tid,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not dry_run and not next_cursor:
        cursor_value = ""
        while True:
            compiled = compile_claims(
                target, context=context, cursor=cursor_value, trace_id=tid
            )
            cursor_value = compiled.next_cursor
            if not cursor_value:
                break
        cache_lines = (
            report_path.parent.joinpath(CLAIMS_FILE)
            .read_text(encoding="utf-8")
            .splitlines()
        )
        expected_claims = sum(
            len(page.claims) for page in wiki_tools._valid_pages(target)
        )
        if len(cache_lines) != expected_claims or compiled.claims != expected_claims:
            raise _backup_error(tid, "compiled claims count mismatch")
    return ClaimSplitResult(
        total=len(entries),
        processed=next_offset,
        dry_run=dry_run,
        pages_changed=int(previous.get("pages_changed", 0)) + pages_changed,
        claims_before=int(previous.get("claims_before", 0)) + claims_before,
        claims_after=int(previous.get("claims_after", 0)) + claims_after,
        dropped=int(previous.get("dropped", 0)) + dropped,
        errors=int(previous.get("errors", 0)) + errors,
        truncated_items=tuple(cumulative_truncated),
        dropped_items=tuple(cumulative_dropped),
        error_items=tuple(cumulative_errors),
        backup_dir=backup_snapshot,
        report_path=str(report_path),
        next_cursor=next_cursor,
        trace_id=tid,
    )
