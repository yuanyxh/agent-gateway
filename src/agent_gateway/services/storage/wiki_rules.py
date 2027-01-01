"""Compile layered rule files into versioned wiki rule pages and claims."""

from __future__ import annotations

import hashlib
import re
import shutil
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.memory_domain import (
    AUTHORITY_PATTERN,
    Claim,
    ClaimStatus,
    Diagnostics,
    DomainBoundaryError,
    Evidence,
    WikiPage,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import bind_identity, current_principal
from agent_gateway.core.tenant import current_tenant_context
from agent_gateway.core.types import BoundaryError
from agent_gateway.services.storage import claim_authority, wiki as wiki_layout
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event
from agent_gateway.services.storage.wiki_tools import (
    _diag,
    _trace_id,
    log_failure_context,
)
from agent_gateway.services.summarize.summary_rules import (
    RULES_SOURCE_SUFFIX,
    RuleLevel,
    _parse_rules_entries,
)

MAX_RULES_FILE_BYTES = 5 * 1024 * 1024
MAX_CLAIMS_PER_PAGE = 64
RULES_WIKI_SUBDIR = "Rules"


@dataclass(frozen=True)
class CompileResult:
    pages: int
    claims: int
    compiled_pages: int
    next_cursor: str
    truncated: bool
    cache_path: str
    reason_code: str = ""
    trace_id: str = ""
    remaining: int = 0
    remaining_bytes: int = 0


@dataclass(frozen=True)
class _RuleItem:
    level: RuleLevel
    entry: dict[str, Any]
    source: str
    updated: str


def _scope_for(level: RuleLevel, context: Any) -> ScopeRef | None:
    ctx = context if context is not None else current_tenant_context()
    tenant_id = str(getattr(ctx, "tenant_id", "local") or "local")
    source = str(level.source_scope or "")
    if source and source not in ("config", "default"):
        return ScopeRef(tenant_id=tenant_id, scope_id=source)
    if level.scope_type == "personal" or level.id == "user":
        principal = current_principal()
        user_id = (principal.user_id if principal else "") or str(
            getattr(ctx, "user_id", "") or ""
        )
        if not user_id:
            return None
        return ScopeRef(
            tenant_id=tenant_id,
            scope_id=personal_scope_id(tenant_id, user_id),
            user_id=user_id,
        )
    return ScopeRef(tenant_id=tenant_id, scope_id=tenant_public_scope_id(tenant_id))


def _utc_stamp(entry_date: str, mtime: float) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry_date):
        return f"{entry_date}T00:00:00.000Z"
    stamp = datetime.fromtimestamp(mtime, timezone.utc)
    return (
        stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(stamp.microsecond / 1000):03d}Z"
    )


def _resolve_rules_root(rules_root: Path, context: Any) -> Path:
    if rules_root.is_absolute():
        return rules_root.resolve()
    notes = str(getattr(wiki_layout, "notes_dir")(context) or "")
    return (Path(notes) / rules_root).resolve() if notes else rules_root.resolve()


def _collect_items(
    rules_root: Path,
    context: Any,
    levels: tuple[RuleLevel, ...],
) -> tuple[list[_RuleItem], int, int, int, int]:
    items: list[_RuleItem] = []
    oversize_bytes = 0
    oversize_files = 0
    parsed_pages = 0
    skipped_levels = 0
    for level in levels:
        if not re.fullmatch(AUTHORITY_PATTERN, level.id):
            continue
        path = rules_root / f"norms_{level.id}{RULES_SOURCE_SUFFIX}"
        if not path.is_file():
            continue
        size = path.stat().st_size
        if size > MAX_RULES_FILE_BYTES:
            oversize_bytes += size - MAX_RULES_FILE_BYTES
            oversize_files += 1
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            oversize_files += 1
            oversize_bytes += size
            continue
        if _scope_for(level, context) is None:
            skipped_levels += 1
            continue
        parsed_pages += 1
        source = f"wiki/Rules/{path.name}"
        updated = _utc_stamp("", path.stat().st_mtime)
        for entry in _parse_rules_entries(text):
            items.append(
                _RuleItem(
                    level=level,
                    entry=entry,
                    source=source,
                    updated=_utc_stamp(
                        str(entry.get("date") or ""), path.stat().st_mtime
                    )
                    if entry.get("date")
                    else updated,
                )
            )
    return items, parsed_pages, oversize_bytes, oversize_files, skipped_levels


def _claim_for(item: _RuleItem, diag: Diagnostics) -> Claim | None:
    title = str(item.entry.get("title") or "").strip()
    norm = str(item.entry.get("norm") or "").strip()
    if not title and not norm:
        return None
    text = f"{title}: {norm}" if title and norm else (title or norm)
    digest = hashlib.sha256(f"{item.level.id}|{title}".encode("utf-8")).hexdigest()[:12]
    claim_id = f"rule-{item.level.id}-{digest}"
    return Claim(
        id=claim_id,
        claim=text,
        confidence=1.0,
        source=item.source,
        updated=item.updated,
        status=ClaimStatus.ACTIVE,
        evidence=(
            Evidence(
                id=f"ev-{claim_id}",
                excerpt=norm or title,
                source_ref=item.source,
                status="active",
                diagnostics=diag,
            ),
        ),
        diagnostics=diag,
        authority=item.level.id,
        valid_from="",
        valid_until="",
    )


def _shard_path(wiki_root: Path, level_id: str, shard: int) -> Path:
    name = f"norms_{level_id}.md" if shard == 0 else f"norms_{level_id}-{shard}.md"
    return wiki_root / RULES_WIKI_SUBDIR / name


def _existing_shards(wiki_root: Path, level_id: str) -> list[list[Claim]]:
    shards: list[list[Claim]] = []
    index = 0
    while True:
        path = _shard_path(wiki_root, level_id, index)
        if not path.is_file():
            break
        try:
            shards.append(list(wiki_layout.parse_wiki_page(path).claims))
        except (BoundaryError, OSError, ValueError):
            shards.append([])
        index += 1
    return shards


def _write_rule_page(
    wiki_root: Path,
    level: RuleLevel,
    shard: int,
    claims: list[Claim],
    scope: ScopeRef,
    diag: Diagnostics,
) -> bool:
    if not claims:
        return False
    target = _shard_path(wiki_root, level.id, shard)
    rel = target.relative_to(wiki_root).as_posix()
    target.parent.mkdir(parents=True, exist_ok=True)
    page = WikiPage(
        id=f"rule-page-{level.id}" if shard == 0 else f"rule-page-{level.id}-{shard}",
        path=rel,
        title=f"Rules / {level.label or level.id}",
        scope=scope,
        owner="rules-compiler",
        acl=(scope.scope_id,),
        version=1,
        content_hash="",
        claims=tuple(claims[:MAX_CLAIMS_PER_PAGE]),
        status="active",
        diagnostics=diag,
    )
    rendered = wiki_layout.render_wiki_page(page)
    if target.is_file() and target.read_text(encoding="utf-8") == rendered:
        return False
    target.write_text(rendered, encoding="utf-8")
    return True


def _trash_extra_shards(
    wiki_root: Path,
    levels: tuple[RuleLevel, ...],
    shards: dict[str, list[list[Claim]]],
    tid: str,
) -> None:
    trash_root = wiki_root.parent / ".trash" / "rules" / tid
    for level in levels:
        index = len(shards.get(level.id) or ())
        while True:
            target = _shard_path(wiki_root, level.id, index)
            if not target.is_file():
                break
            dest = trash_root / target.relative_to(wiki_root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest = dest.with_name(
                    f"{dest.stem}-{uuid.uuid4().hex[:6]}{dest.suffix}"
                )
            shutil.move(str(target), str(dest))
            index += 1


def _reconcile_final_shards(
    resolved_wiki: Path,
    levels: tuple[RuleLevel, ...],
    items: list[_RuleItem],
    context: Any,
    diag: Diagnostics,
    tid: str,
) -> tuple[int, int]:
    rebuilt: dict[str, list[list[Claim]]] = {}
    for item in items:
        claim = _claim_for(item, diag)
        if claim is None:
            continue
        level_shards = rebuilt.setdefault(item.level.id, [[]])
        if len(level_shards[-1]) >= MAX_CLAIMS_PER_PAGE:
            level_shards.append([])
        target = level_shards[-1]
        if any(row.id == claim.id for row in target):
            continue
        target.append(claim)
    for level in levels:
        page_shards = rebuilt.get(level.id)
        if page_shards is None:
            continue
        scope = _scope_for(level, context)
        if scope is None:
            continue
        for index, claims in enumerate(page_shards):
            _write_rule_page(resolved_wiki, level, index, claims, scope, diag)
    _trash_extra_shards(resolved_wiki, levels, rebuilt, tid)
    pages = sum(len(shards) for shards in rebuilt.values())
    total_claims = sum(len(rows) for shards in rebuilt.values() for rows in shards)
    return pages, total_claims


def compile_rules_to_wiki(
    rules_root: Path,
    wiki_root: Path,
    *,
    context: Any = None,
    cursor: str = "",
    batch_size: int = 32,
    trace_id: str = "",
) -> CompileResult:
    """Compile `norms_<level>.md` entries into wiki rule pages with authority claims."""
    tid = _trace_id(trace_id)
    start = time.monotonic()
    budget = calibrated_budget("DocumentStore", trace_id=tid)
    resolved_rules = _resolve_rules_root(rules_root, context)
    resolved_wiki = wiki_root.resolve()
    ctx = context if context is not None else current_tenant_context()
    tenant_id = str(getattr(ctx, "tenant_id", "local") or "local")
    bound = current_principal()
    user_id = (
        (bound.user_id if bound is not None else "")
        or str(getattr(ctx, "user_id", "") or "")
        or "local"
    )
    identity_cm = (
        nullcontext()
        if bound is not None
        else bind_identity(Principal.local(tenant_id, user_id))
    )
    with identity_cm:
        return _compile_rules(
            resolved_rules,
            resolved_wiki,
            context=context,
            cursor=cursor,
            batch_size=batch_size,
            tid=tid,
            budget=budget,
            start=start,
        )


def _compile_rules(
    resolved_rules: Path,
    resolved_wiki: Path,
    *,
    context: Any,
    cursor: str,
    batch_size: int,
    tid: str,
    budget: Any,
    start: float,
) -> CompileResult:
    levels = claim_authority.resolve_levels(context)
    (
        items,
        parsed_pages,
        oversize_bytes,
        oversize_files,
        skipped_levels,
    ) = _collect_items(resolved_rules, context, levels)
    if cursor and not cursor.isdigit():
        log_failure_context(
            "compile_rules_to_wiki",
            trace_id=tid,
            reason_code="invalid_request",
            where="wiki_rules:_compile_rules",
            cause="cursor_not_digit",
            rules_root=str(resolved_rules),
            wiki_root=str(resolved_wiki),
            cursor=cursor,
        )
        raise DomainBoundaryError(
            "storage.rules.cursor",
            "invalid cursor",
            reason_code="invalid_request",
            trace_id=tid,
        )
    offset = int(cursor) if cursor else 0
    size = min(max(1, batch_size), budget.max_batch_size)
    diag = _diag(tid, ("source:rules",))
    shards: dict[str, list[list[Claim]]] = {}
    processed = 0
    timed_out = False
    for item in items[offset : offset + size]:
        if time.monotonic() - start >= budget.timeout_seconds:
            timed_out = True
            break
        level_shards = shards.setdefault(
            item.level.id,
            _existing_shards(resolved_wiki, item.level.id) if offset else [[]],
        )
        if not level_shards or len(level_shards[-1]) >= MAX_CLAIMS_PER_PAGE:
            level_shards.append([])
        target_shard = level_shards[-1]
        claim = _claim_for(item, diag)
        if claim is None or any(row.id == claim.id for row in target_shard):
            processed += 1
            continue
        target_shard.append(claim)
        processed += 1
    written_pages = 0
    written_claims = 0
    for level in levels:
        write_shards = shards.get(level.id)
        if write_shards is None:
            continue
        scope = _scope_for(level, context)
        if scope is None:
            continue
        for index, claims in enumerate(write_shards):
            if not claims:
                continue
            if _write_rule_page(resolved_wiki, level, index, claims, scope, diag):
                written_pages += 1
            written_claims += len(claims[:MAX_CLAIMS_PER_PAGE])
    next_offset = offset + processed
    remaining = max(0, len(items) - next_offset)
    if remaining == 0 and not timed_out and oversize_files == 0 and parsed_pages > 0:
        written_pages, written_claims = _reconcile_final_shards(
            resolved_wiki, levels, items, context, diag, tid
        )
    oversize = oversize_files > 0
    no_rules = parsed_pages == 0 and not items
    if timed_out or oversize:
        next_cursor = str(next_offset) if remaining > 0 else ""
        reason_code = ERROR_BUDGET_EXCEEDED
    else:
        next_cursor = str(next_offset) if remaining > 0 else ""
        reason_code = (
            "invalid_request"
            if no_rules
            else ("scope_invalid" if skipped_levels else "")
        )
    elapsed = int((time.monotonic() - start) * 1000)
    if reason_code:
        log_failure_context(
            "compile_rules_to_wiki",
            trace_id=tid,
            reason_code=reason_code,
            where="wiki_rules:_compile_rules",
            cause="rules_compilation_failed",
            rules_root=str(resolved_rules),
            wiki_root=str(resolved_wiki),
            cursor=cursor,
        )
    if reason_code == ERROR_BUDGET_EXCEEDED:
        emit_port_event(
            "storage.port.budget_exceeded",
            budget,
            elapsed,
            reason_code=ERROR_BUDGET_EXCEEDED,
        )
    elif reason_code:
        emit_port_event("storage.port.reject", budget, elapsed, reason_code=reason_code)
    emit_port_event("storage.port.call", budget, elapsed, reason_code=reason_code)
    return CompileResult(
        pages=parsed_pages,
        claims=written_claims,
        compiled_pages=written_pages,
        next_cursor=next_cursor,
        truncated=bool(next_cursor) or oversize or timed_out or skipped_levels > 0,
        cache_path=str(resolved_wiki / RULES_WIKI_SUBDIR),
        reason_code=reason_code,
        trace_id=tid,
        remaining=remaining,
        remaining_bytes=oversize_bytes,
    )
