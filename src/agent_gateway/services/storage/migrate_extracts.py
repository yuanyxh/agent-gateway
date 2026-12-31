"""Tenant/scope-confined Extracts migration with backup, cursor and validation report."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import uuid
from dataclasses import dataclass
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
from agent_gateway.services.storage.wiki_tools import (
    CACHE_REL,
    CLAIMS_FILE,
    SCOPE_INVALID,
    _notes_dir,
    _trace_id,
    compile_claims,
    wiki_dir,
)

__all__ = ["MigrationResult", "migrate_extracts", "wiki_dir"]

BATCH_SIZE = 20
TIMEOUT_SECONDS = 30
BACKUP_PREFIX = ".bak-extracts-migration-"
REPORT_FILE = "migration-report.json"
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
    path: Path, rel: str, text: str, scope: ScopeRef, diag: Diagnostics
) -> tuple[WikiPage, str, str]:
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
    stale = not source_ref or bool(marker)
    status = ClaimStatus.STALE if stale else ClaimStatus.ACTIVE
    evidence = (
        (
            Evidence(
                id=f"ev-{digest}",
                excerpt=body[:400],
                source_ref=source_ref,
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
        confidence=0.0 if stale else 0.8,
        source=source_ref,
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
    return page, marker, "stale" if stale else ""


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
    resolved_source, target, notes = _source_path(source, context, tid)
    report_path = wiki_layout.require_inside(notes, notes / CACHE_REL / REPORT_FILE)
    previous = _load_report(report_path) if cursor else {}
    backup_raw = str(previous.get("backup_dir") or "") if cursor else ""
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
    offset = int(cursor) if cursor.isdigit() else 0
    size = min(max(1, batch_size), BATCH_SIZE)
    batch = files[offset : offset + size]
    deadline = time.monotonic() + TIMEOUT_SECONDS
    items: list[dict[str, JsonValue]] = []
    stale_items: list[str] = []
    fabricated_items: list[str] = []
    migrated = stale = fabricated = partial = errors = 0
    processed = 0
    timed_out = False
    for path in batch:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        rel = path.relative_to(resolved_source).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            page, marker, stale_flag = _page_for(path, rel, text, scope, diag)
            put = store.put(page, access=access, diagnostics=diag)
            if not put.ok:
                errors += 1
                items.append(
                    {"rel_path": rel, "status": "error", "reason": put.reason_code}
                )
            else:
                migrated += 1
                if stale_flag:
                    stale += 1
                    stale_items.append(rel)
                if marker:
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
                        "marker": marker,
                        "source": page.claims[0].source,
                    }
                )
        except (OSError, BoundaryError, ValueError) as exc:
            errors += 1
            items.append({"rel_path": rel, "status": "error", "reason": str(exc)})
        processed += 1
    cumulative_items = [*previous.get("items", []), *items]
    cumulative_stale = [*previous.get("stale_items", []), *stale_items]
    cumulative_fabricated = [
        *previous.get("fabricated_items", []),
        *fabricated_items,
    ]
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
    )


def _load_report(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
