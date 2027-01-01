"""Wiki claims compilation, hybrid search, read, narrow patch and lint tools."""

from __future__ import annotations

import hashlib
import json
import math
import platform
import re
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED, TRACE_ID_PATTERN
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    DomainBoundaryError,
    Evidence,
    MemoryRecord,
    RetrievalResult,
    WikiPage,
)
from agent_gateway.core.principal import ScopeRef
from agent_gateway.core.scope import bound_scope_id, current_principal
from agent_gateway.core.tenant import LOCAL_TENANT_ID, current_tenant_context
from agent_gateway.core.types import BoundaryError, JsonValue
from agent_gateway.services.storage import claim_authority, wiki as wiki_layout
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event
from agent_gateway.services.storage.provenance import MEMORY_SOURCE_PREFIX

if TYPE_CHECKING:
    from agent_gateway.services.summarize.summary_rules import RuleLevel

SCOPE_INVALID = "scope_invalid"
SCOPE_FORBIDDEN = "scope_forbidden"
CACHE_REL = Path(".wiki-cache")
CLAIMS_FILE = "claims.jsonl"
OVERLAY_DIR = "overlays"
COMPILE_BATCH = 32
COMPILE_TIMEOUT_SECONDS = 30
INDEX_REBUILD_BATCH = 64
MAX_WIKI_RESULTS = 20
SEARCH_CANDIDATE_POOL = 500
SEARCH_INDEX_WINDOW = 1000
SEARCH_TIMEOUT_SECONDS = 2.0
VECTOR_DIM = 128
logger = setup_logging("server", json_format=True)
TOKEN_RE = re.compile(r"[a-z0-9]+|[一-鿿]")
PATCH_ALLOWED = frozenset(
    {
        "id",
        "path",
        "id_or_path",
        "status",
        "owner",
        "acl",
        "synthesis",
        "summary",
        "confidence",
    }
)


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


@dataclass(frozen=True)
class RebuildResult:
    pages: int
    indexed_pages: int
    points: int
    next_cursor: str
    truncated: bool
    reason_code: str = ""
    trace_id: str = ""


@dataclass(frozen=True)
class LintReport:
    pages: int
    claims: int
    gaps: tuple[dict[str, JsonValue], ...]
    contradictions: tuple[dict[str, JsonValue], ...]
    trace_id: str = ""
    authority_conflicts: tuple[dict[str, JsonValue], ...] = ()
    expired_claims: tuple[dict[str, JsonValue], ...] = ()


def new_trace_id() -> str:
    return f"rt_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _trace_id(value: str) -> str:
    if value:
        if not re.fullmatch(TRACE_ID_PATTERN, value):
            raise DomainBoundaryError(
                "diagnostics.trace_id",
                "invalid trace_id",
                reason_code="invalid_request",
                trace_id=value,
            )
        return value
    return new_trace_id()


def _diag(
    trace_id: str,
    negotiation: tuple[str, ...] = (),
    reason_code: str = "",
) -> Diagnostics:
    return Diagnostics(
        trace_id=trace_id,
        request_id="req-wiki",
        reason_code=reason_code,
        negotiation=negotiation,
    )


def log_failure_context(
    operation: str,
    *,
    trace_id: str,
    reason_code: str,
    where: str,
    cause: str = "",
    rules_root: str = "",
    wiki_root: str = "",
    cursor: str = "",
    page_id: str = "",
) -> dict[str, JsonValue]:
    try:
        from importlib.metadata import version

        package_version = version("agent-gateway")
    except Exception:  # noqa: BLE001 - package metadata unavailable in source runs
        package_version = "unknown"
    payload: dict[str, JsonValue] = {
        "event": "storage_failure_context",
        "trace_id": trace_id,
        "operation": operation,
        "reason_code": reason_code,
        "where": where,
        "cause_chain": cause,
        "rules_root": rules_root,
        "wiki_root": wiki_root,
        "cursor": cursor,
        "page_id": page_id,
        "environment": {
            "python": platform.python_version(),
            "package": package_version,
        },
    }
    logger.error(json.dumps(payload, ensure_ascii=False))
    return payload


def _scope_error(trace_id: str, message: str = "scope_invalid") -> DomainBoundaryError:
    return DomainBoundaryError(
        "storage.scope",
        f"{SCOPE_INVALID}: {message}",
        reason_code=SCOPE_INVALID,
        trace_id=trace_id,
        request_id="req-wiki",
    )


def _notes_dir(context: Any = None) -> str:
    getter: Any = getattr(wiki_layout, "notes_dir")
    return str(getter(context))


def _notes_root(context: Any = None) -> Path:
    raw = _notes_dir(context)
    if not raw:
        raise _scope_error(new_trace_id(), "notes root unavailable")
    return Path(raw).resolve()


def wiki_dir(context: Any = None) -> Path:
    """Return the wiki directory inside the resolved tenant/scope notes root."""
    notes = _notes_root(context)
    return wiki_layout.require_inside(notes, notes / "wiki")


def _resolve_wiki_root(
    wiki_root: Path, context: Any, trace_id: str
) -> tuple[Path, Path]:
    notes = _notes_root(context)
    candidate = wiki_root if wiki_root.is_absolute() else notes / wiki_root
    try:
        root = wiki_layout.require_inside(notes, candidate)
    except BoundaryError as exc:
        raise _scope_error(trace_id, str(exc)) from exc
    return notes, root


def _check_scope(
    scope: ScopeRef,
    context: Any,
    trace_id: str,
    access: AccessPolicy | None = None,
    *,
    forbidden_on_deny: bool = False,
    mode: str = "authorized",
) -> None:
    ctx = context if context is not None else current_tenant_context()
    expected_tenant = (
        getattr(ctx, "tenant_id", LOCAL_TENANT_ID)
        if ctx is not None
        else LOCAL_TENANT_ID
    )
    if scope.tenant_id != expected_tenant:
        raise _scope_error(trace_id, "tenant mismatch")
    if mode != "global":
        bound = bound_scope_id(context)
        if bound and scope.scope_id != bound:
            raise _scope_error(trace_id, "scope mismatch")
    if access is not None:
        if (
            access.principal.tenant_id != expected_tenant
            or access.scope_filter.tenant_id != expected_tenant
        ):
            raise _scope_error(trace_id, "tenant mismatch")
        if scope.scope_id not in access.scope_filter.readable_scope_ids:
            if forbidden_on_deny:
                raise _scope_forbidden(trace_id)
            raise _scope_error(trace_id, "scope filter denies scope")
        if (
            mode != "global"
            and access.scope_filter.active_scope_id
            and access.scope_filter.active_scope_id != scope.scope_id
        ):
            raise _scope_error(trace_id, "active scope mismatch")


def _scope_forbidden(
    trace_id: str, message: str = "scope filter denies scope"
) -> DomainBoundaryError:
    return DomainBoundaryError(
        "storage.scope",
        f"{SCOPE_FORBIDDEN}: {message}",
        reason_code=SCOPE_FORBIDDEN,
        trace_id=trace_id,
        request_id="req-wiki",
    )


def _readable_scope_ids(
    scope: ScopeRef,
    context: Any,
    trace_id: str,
    access: AccessPolicy | None,
    mode: str,
) -> frozenset[str]:
    from agent_gateway.core.principal import (
        Principal,
        ScopeError,
        personal_scope_id,
        tenant_public_scope_id,
        tenant_scope_id,
    )
    from agent_gateway.core.scope import scope_filter_for
    from agent_gateway.core.tenant import LOCAL_TENANT_ID

    ctx = context if context is not None else current_tenant_context()
    tenant_id = str(getattr(ctx, "tenant_id", "local") or "local")
    if scope.tenant_id != tenant_id:
        raise _scope_error(trace_id, "tenant mismatch")
    principal = access.principal if access is not None else current_principal()
    if access is not None:
        granted = set(access.scope_filter.readable_scope_ids)
        if mode == "personal":
            personal = personal_scope_id(
                access.principal.tenant_id, access.principal.user_id or "local"
            )
            allowed = granted & {personal}
        elif mode == "global":
            allowed = granted & {tenant_public_scope_id(access.principal.tenant_id)}
        else:
            allowed = granted
    else:
        if principal is None:
            if tenant_id != LOCAL_TENANT_ID:
                raise _scope_forbidden(trace_id, "identity required")
            user_id = (
                scope.user_id or str(getattr(ctx, "user_id", "") or "local") or "local"
            )
            principal = Principal(
                tenant_id=tenant_id,
                user_id=user_id,
                readable_scope_ids=(
                    tenant_scope_id(tenant_id),
                    tenant_public_scope_id(tenant_id),
                    personal_scope_id(tenant_id, user_id),
                ),
                active_scope_id=personal_scope_id(tenant_id, user_id),
                mode="local",
            )
        try:
            filt = scope_filter_for(principal, mode, active_scope_id=scope.scope_id)
        except ScopeError as exc:
            raise _scope_forbidden(trace_id, str(exc)) from exc
        allowed = set(filt.readable_scope_ids)
    if scope.scope_id not in allowed:
        raise _scope_forbidden(trace_id)
    return frozenset(allowed)


def _scope_matches(page_scope: ScopeRef, scope: ScopeRef) -> bool:
    return (
        page_scope.tenant_id == scope.tenant_id
        and page_scope.scope_id == scope.scope_id
    )


def _valid_pages(
    root: Path,
    *,
    trace_id: str = "",
    budget: Any = None,
    operation: str = "wiki_page_parse",
) -> list[WikiPage]:
    if not root.is_dir():
        return []
    pages: list[WikiPage] = []
    for path in sorted(root.rglob("*.md")):
        if ".corrupt-" in path.name:
            continue
        try:
            pages.append(wiki_layout.parse_wiki_page(path))
        except (BoundaryError, OSError, ValueError):
            if trace_id:
                log_failure_context(
                    operation,
                    trace_id=trace_id,
                    reason_code="invalid_request",
                    where="wiki_tools:_valid_pages",
                    cause="wiki_page_parse_failed",
                    wiki_root=str(root),
                    page_id=path.stem,
                )
            if trace_id and budget is not None:
                emit_port_event(
                    "storage.port.reject",
                    budget,
                    0,
                    reason_code="invalid_request",
                )
    return pages


def _pick_buckets(
    buckets: dict[int, list[tuple[int, str, dict[str, JsonValue]]]],
) -> list[dict[str, JsonValue]]:
    per_bucket = max(1, SEARCH_INDEX_WINDOW // max(1, len(buckets)))
    indexed: list[dict[str, JsonValue]] = []
    for order in sorted(buckets, reverse=True):
        bucket = sorted(buckets[order], key=lambda item: (-item[0], item[1]))[
            :per_bucket
        ]
        indexed.extend(item[2] for item in bucket)
    if len(indexed) < SEARCH_INDEX_WINDOW:
        chosen = {str(row.get("id") or "") for row in indexed}
        for order in sorted(buckets, reverse=True):
            extra = [
                item
                for item in buckets[order]
                if str(item[2].get("id") or "") not in chosen
            ]
            extra.sort(key=lambda item: (-item[0], item[1]))
            take = extra[: SEARCH_INDEX_WINDOW - len(indexed)]
            indexed.extend(item[2] for item in take)
            chosen.update(str(item[2].get("id") or "") for item in take)
            if len(indexed) >= SEARCH_INDEX_WINDOW:
                break
    return indexed


def _cached_shortlist(
    notes: Path,
    root: Path,
    readable: frozenset[str],
    query: str,
    levels: tuple[RuleLevel, ...],
    now: datetime,
    trace_id: str,
    budget: Any,
) -> list[dict[str, JsonValue]] | None:
    cache = _cache_file(notes, trace_id)
    if not cache.is_file():
        return None
    cache_mtime = cache.stat().st_mtime
    terms = sorted({token for token in TOKEN_RE.findall(query.lower())}, key=len)
    try:
        disk: dict[str, float] = {}
        for path in root.rglob("*.md"):
            if ".corrupt-" not in path.name:
                disk[path.relative_to(root).as_posix()] = path.stat().st_mtime
        if any(stamp >= cache_mtime for stamp in disk.values()):
            return None
        cached_paths: set[str] = set()
        buckets: dict[int, list[tuple[int, str, dict[str, JsonValue]]]] = defaultdict(
            list
        )
        with cache.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                cached_paths.add(row.get("path") or "")
                if row.get("scope_id") not in readable:
                    continue
                if (
                    row.get("status") != ClaimStatus.ACTIVE.value
                    or not (row.get("confidence") or 0.0) > 0
                ):
                    continue
                evidence_refs = row.get("evidence") or []
                if not evidence_refs:
                    continue
                source = str(row.get("source") or "")
                if not source and not any(
                    str(ref).startswith(MEMORY_SOURCE_PREFIX) for ref in evidence_refs
                ):
                    continue
                authority = str(row.get("authority") or "page")
                valid_from = str(row.get("valid_from") or "")
                valid_until = str(row.get("valid_until") or "")
                if (
                    valid_from or valid_until
                ) and not claim_authority.in_validity_window_fields(
                    valid_from,
                    valid_until,
                    claim_id=str(row.get("id") or ""),
                    authority=authority,
                    now=now,
                    trace_id=trace_id,
                ):
                    continue
                if not terms:
                    continue
                text = (
                    f"{row.get('title') or ''} {row.get('claim') or ''} "
                    f"{row.get('excerpt') or ''}"
                ).lower()
                hits = 0
                for term in terms:
                    hits += text.count(term)
                if hits <= 0:
                    continue
                order = claim_authority.authority_order(authority, levels)
                buckets[order].append((hits, str(row.get("id") or ""), row))
    except (OSError, ValueError, TypeError):
        emit_port_event(
            "storage.port.reject",
            budget,
            0,
            reason_code="invalid_request",
        )
        return None
    if cached_paths != set(disk):
        return None
    return _pick_buckets(buckets)


def _row_to_page_claim(
    row: dict[str, JsonValue], trace_id: str
) -> tuple[WikiPage, Claim]:
    diag = _diag(trace_id, ("source:wiki",))
    evidence_refs = cast("list[JsonValue]", row.get("evidence") or [])
    claim_id = str(row.get("id") or "")
    claim = Claim(
        id=claim_id,
        claim=str(row.get("claim") or ""),
        confidence=float(str(row.get("confidence") or 0.0)),
        source=str(row.get("source") or ""),
        updated=str(row.get("updated") or ""),
        status=ClaimStatus.ACTIVE,
        evidence=tuple(
            Evidence(
                id=f"ev-{claim_id}-{index}",
                excerpt=str(row.get("excerpt") or ""),
                source_ref=str(ref),
                status="active",
                diagnostics=diag,
            )
            for index, ref in enumerate(evidence_refs)
        ),
        diagnostics=diag,
        authority=str(row.get("authority") or "page"),
        valid_from=str(row.get("valid_from") or ""),
        valid_until=str(row.get("valid_until") or ""),
    )
    page = WikiPage(
        id=str(row.get("page_id") or ""),
        path=str(row.get("path") or ""),
        title=str(row.get("title") or ""),
        scope=ScopeRef(
            tenant_id=str(row.get("tenant_id") or ""),
            scope_id=str(row.get("scope_id") or ""),
        ),
        owner="",
        acl=(),
        version=int(str(row.get("version") or 1)),
        content_hash=str(row.get("content_hash") or ""),
        claims=(claim,),
        status="active",
        diagnostics=diag,
    )
    return page, claim


def _cache_file(notes: Path, trace_id: str) -> Path:
    try:
        return wiki_layout.require_inside(notes, notes / CACHE_REL / CLAIMS_FILE)
    except BoundaryError as exc:
        raise _scope_error(trace_id, str(exc)) from exc


def _overlay_file(notes: Path, page_id: str, trace_id: str) -> Path:
    digest = hashlib.sha256(page_id.encode("utf-8")).hexdigest()[:16]
    try:
        return wiki_layout.require_inside(
            notes, notes / CACHE_REL / OVERLAY_DIR / f"{digest}.json"
        )
    except BoundaryError as exc:
        raise _scope_error(trace_id, str(exc)) from exc


def _claim_has_provenance(claim: Claim) -> bool:
    """Direct source or structured batch evidence refs both count as provenance."""
    if claim.source:
        return True
    return any(
        item.source_ref.startswith(MEMORY_SOURCE_PREFIX) for item in claim.evidence
    )


def compile_claims(
    wiki_root: Path,
    *,
    context: Any = None,
    cursor: str = "",
    batch_size: int = COMPILE_BATCH,
    trace_id: str = "",
) -> CompileResult:
    """Compile claims into the tenant/scope-specific claims.jsonl cache by resumable batches."""
    tid = _trace_id(trace_id)
    notes, root = _resolve_wiki_root(wiki_root, context, tid)
    cache = _cache_file(notes, tid)
    budget = calibrated_budget("DocumentStore", trace_id=tid)
    size = min(max(1, batch_size), budget.max_batch_size)
    if cursor and not cursor.isdigit():
        log_failure_context(
            "compile_claims",
            trace_id=tid,
            reason_code="invalid_request",
            where="wiki_tools:compile_claims",
            cause="cursor_not_digit",
            wiki_root=str(root),
            cursor=cursor,
        )
        raise DomainBoundaryError(
            "storage.wiki.cursor",
            "invalid cursor",
            reason_code="invalid_request",
            trace_id=tid,
        )
    offset = int(cursor) if cursor else 0
    pages = _valid_pages(root)
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cursor == "" or not cache.is_file():
        offset = 0
        cache.write_text("", encoding="utf-8")
        existing = 0
    else:
        existing = len(cache.read_text(encoding="utf-8").splitlines())
    start = time.monotonic()
    deadline = start + budget.timeout_seconds
    batch = pages[offset : offset + size]
    lines: list[str] = []
    processed = 0
    timed_out = False
    for page in batch:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        for claim in page.claims:
            row: dict[str, JsonValue] = {
                "id": claim.id,
                "page_id": page.id,
                "path": page.path,
                "title": page.title,
                "tenant_id": page.scope.tenant_id,
                "scope_id": page.scope.scope_id,
                "claim": claim.claim,
                "confidence": claim.confidence,
                "source": claim.source,
                "updated": claim.updated,
                "status": claim.status.value,
                "authority": claim.authority,
                "valid_from": claim.valid_from,
                "valid_until": claim.valid_until,
                "evidence": [item.source_ref for item in claim.evidence],
                "excerpt": " ".join(item.excerpt for item in claim.evidence),
                "version": page.version,
                "content_hash": page.content_hash,
            }
            lines.append(json.dumps(row, ensure_ascii=False, sort_keys=True))
        processed += 1
    if lines:
        with cache.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    next_offset = offset + processed
    next_cursor = str(next_offset) if next_offset < len(pages) else ""
    if timed_out:
        emit_port_event(
            "storage.port.budget_exceeded",
            budget,
            int((time.monotonic() - start) * 1000),
            reason_code=ERROR_BUDGET_EXCEEDED,
        )
    return CompileResult(
        pages=len(pages),
        claims=existing + len(lines),
        compiled_pages=next_offset,
        next_cursor=next_cursor,
        truncated=bool(next_cursor),
        cache_path=str(cache),
        reason_code=ERROR_BUDGET_EXCEEDED if timed_out else "",
        trace_id=tid,
    )


def rebuild_index(
    wiki_root: Path,
    *,
    context: Any = None,
    cursor: str = "",
    batch_size: int = INDEX_REBUILD_BATCH,
    trace_id: str = "",
) -> RebuildResult:
    """Rebuild the tenant/scope index in 64-page batches with points/pages consistency."""
    tid = _trace_id(trace_id)
    notes, root = _resolve_wiki_root(wiki_root, context, tid)
    pages = _valid_pages(root)
    size = min(max(1, batch_size), INDEX_REBUILD_BATCH)
    compiled = compile_claims(
        root, context=context, cursor=cursor, batch_size=size, trace_id=tid
    )
    cache = _cache_file(notes, tid)
    lines = cache.read_text(encoding="utf-8").splitlines() if cache.is_file() else []
    if len(lines) != compiled.claims:
        raise BoundaryError("storage.index", "index points mismatch compiled claims")
    expected = sum(len(page.claims) for page in pages[: compiled.compiled_pages])
    if len(lines) != expected:
        raise BoundaryError("storage.index", "index points mismatch page claims")
    if not compiled.next_cursor and compiled.compiled_pages != len(pages):
        raise BoundaryError("storage.index", "index pages mismatch wiki pages")
    return RebuildResult(
        pages=len(pages),
        indexed_pages=compiled.compiled_pages,
        points=len(lines),
        next_cursor=compiled.next_cursor,
        truncated=bool(compiled.next_cursor),
        reason_code=compiled.reason_code,
        trace_id=tid,
    )


@lru_cache(maxsize=4096)
def _tokens(text: str) -> list[str]:
    raw = TOKEN_RE.findall(text.lower())
    tokens: list[str] = []
    for item in raw:
        if len(item) == 1 and "一" <= item <= "鿿":
            continue
        tokens.append(item)
    bigrams = [raw[i] + raw[i + 1] for i in range(len(raw) - 1)]
    return tokens + [item for item in bigrams if len(item) == 2]


@lru_cache(maxsize=8192)
def _token_hash(token: str) -> tuple[int, float]:
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    index = int.from_bytes(digest[:2], "big") % VECTOR_DIM
    sign = 1.0 if digest[2] & 1 else -1.0
    return index, sign


def _hashed_vector(tokens: list[str]) -> list[float]:
    vector = [0.0] * VECTOR_DIM
    counts = Counter(tokens)
    for token, count in counts.items():
        index, sign = _token_hash(token)
        vector[index] += sign * (1.0 + math.log(count))
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else vector


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right))


def _freshness(updated: str, now: datetime) -> float:
    if not updated:
        return 0.3
    try:
        stamp = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        days = max(0.0, (now - stamp).total_seconds() / 86400.0)
    except ValueError:
        return 0.3
    return 1.0 / (1.0 + days / 365.0)


def _corpus_bm25(
    docs: list[tuple[WikiPage, Claim]], query_tokens: list[str]
) -> list[float]:
    if not docs:
        return []
    texts = [
        " ".join(
            [
                page.title,
                claim.claim,
                " ".join(item.excerpt for item in claim.evidence),
            ]
        ).lower()
        for page, claim in docs
    ]
    term_docs = [_tokens(text) for text in texts]
    lengths = [len(terms) for terms in term_docs]
    avg_len = sum(lengths) / len(lengths) if lengths else 1.0
    df = Counter({term: 0 for term in set(query_tokens)})
    for terms in term_docs:
        for term in set(terms) & set(df):
            df[term] += 1
    total = len(docs)
    scores: list[float] = []
    for terms in term_docs:
        tf = Counter(terms)
        score = 0.0
        for token in set(query_tokens):
            count = tf.get(token, 0)
            if not count:
                continue
            idf = math.log(1.0 + (total - df[token] + 0.5) / (df[token] + 0.5))
            score += (
                idf
                * (count * 2.2)
                / (count + 1.2 * (0.25 + 0.75 * len(terms) / avg_len))
            )
        scores.append(score)
    return scores


def _prefilter_rows(
    rows: list[dict[str, JsonValue]],
    query: str,
    levels: tuple[RuleLevel, ...],
    now: datetime,
    trace_id: str,
) -> list[dict[str, JsonValue]]:
    terms = sorted({token for token in TOKEN_RE.findall(query.lower())}, key=len)
    if not terms:
        return []
    buckets: dict[int, list[tuple[int, str, dict[str, JsonValue]]]] = defaultdict(list)
    for row in rows:
        authority = str(row.get("authority") or "page")
        valid_from = str(row.get("valid_from") or "")
        valid_until = str(row.get("valid_until") or "")
        if (
            valid_from or valid_until
        ) and not claim_authority.in_validity_window_fields(
            valid_from,
            valid_until,
            claim_id=str(row.get("id") or ""),
            authority=authority,
            now=now,
            trace_id=trace_id,
        ):
            continue
        text = (
            f"{row.get('title') or ''} {row.get('claim') or ''} "
            f"{row.get('excerpt') or ''}"
        ).lower()
        hits = 0
        for term in terms:
            hits += text.count(term)
        if hits <= 0:
            continue
        order = claim_authority.authority_order(authority, levels)
        buckets[order].append((hits, str(row.get("id") or ""), row))
    return _pick_buckets(buckets)


def wiki_search(
    query: str,
    *,
    scope: ScopeRef,
    context: Any = None,
    limit: int = 5,
    trace_id: str = "",
    access: AccessPolicy | None = None,
    mode: str = "authorized",
    cursor: str = "",
) -> list[RetrievalResult]:
    """Hybrid wiki retrieval with scope modes, authority and validity gates."""
    tid = _trace_id(trace_id)
    budget = calibrated_budget("DocumentStore", trace_id=tid)
    start = time.monotonic()

    def _event(kind: str, reason_code: str = "") -> None:
        emit_port_event(
            kind,
            budget,
            int((time.monotonic() - start) * 1000),
            reason_code=reason_code,
        )

    def _finish(reason_code: str = "", budget_exceeded: bool = False) -> None:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        if budget_exceeded:
            emit_port_event(
                "storage.port.budget_exceeded",
                budget,
                elapsed_ms,
                reason_code=ERROR_BUDGET_EXCEEDED,
            )
        emit_port_event(
            "storage.port.call", budget, elapsed_ms, reason_code=reason_code
        )

    def _timeout_result(wiki_root: str = "") -> list[RetrievalResult]:
        log_failure_context(
            "wiki_search",
            trace_id=tid,
            reason_code=ERROR_BUDGET_EXCEEDED,
            where="wiki_tools:wiki_search",
            cause="search_deadline_exceeded",
            wiki_root=wiki_root,
            cursor=cursor,
        )
        diag = _diag(tid, ("reason_code:budget_exceeded",), ERROR_BUDGET_EXCEEDED)
        return [
            RetrievalResult(
                items=(),
                truncated=True,
                next_cursor="",
                diagnostics=diag,
            )
        ]

    try:
        if mode not in ("personal", "authorized", "global"):
            raise _scope_error(tid, "unknown search mode")
        if cursor and not cursor.isdigit():
            raise DomainBoundaryError(
                "storage.wiki.cursor",
                "invalid cursor",
                reason_code="invalid_request",
                trace_id=tid,
            )
        _check_scope(scope, context, tid, access, forbidden_on_deny=True, mode=mode)
        readable = _readable_scope_ids(scope, context, tid, access, mode)
    except BoundaryError as exc:
        log_failure_context(
            "wiki_search",
            trace_id=tid,
            reason_code=getattr(exc, "reason_code", "") or SCOPE_INVALID,
            where="wiki_tools:wiki_search",
            cause="scope_or_cursor_validation_failed",
            cursor=cursor,
        )
        _event("storage.port.reject", getattr(exc, "reason_code", "") or SCOPE_INVALID)
        raise
    notes = _notes_root(context)
    root = wiki_dir(context)
    query_tokens = _tokens(query)
    if not query_tokens or limit <= 0:
        _finish()
        return []
    if time.monotonic() - start >= SEARCH_TIMEOUT_SECONDS:
        _finish(ERROR_BUDGET_EXCEEDED, budget_exceeded=True)
        return _timeout_result(str(root))
    now = datetime.now(timezone.utc)
    levels = claim_authority.resolve_levels(context)
    cached = _cached_shortlist(notes, root, readable, query, levels, now, tid, budget)
    corrupt_seen = False
    if cached is not None:
        indexed = [
            row for row in cached if str(row.get("tenant_id") or "") == scope.tenant_id
        ]
        rows_present = bool(cached)
    else:
        pages = _valid_pages(root, trace_id=tid, budget=budget)
        md_count = sum(1 for path in root.rglob("*.md") if ".corrupt-" not in path.name)
        corrupt_seen = len(pages) < md_count
        rows: list[dict[str, JsonValue]] = []
        for page in pages:
            if (
                page.scope.tenant_id != scope.tenant_id
                or page.scope.scope_id not in readable
            ):
                continue
            for claim in page.claims:
                if (
                    claim.status != ClaimStatus.ACTIVE
                    or claim.confidence <= 0
                    or not claim.evidence
                    or not _claim_has_provenance(claim)
                ):
                    continue
                rows.append(
                    {
                        "id": claim.id,
                        "page_id": page.id,
                        "path": page.path,
                        "title": page.title,
                        "tenant_id": page.scope.tenant_id,
                        "scope_id": page.scope.scope_id,
                        "claim": claim.claim,
                        "confidence": claim.confidence,
                        "source": claim.source,
                        "updated": claim.updated,
                        "status": claim.status.value,
                        "authority": claim.authority,
                        "valid_from": claim.valid_from,
                        "valid_until": claim.valid_until,
                        "evidence": [item.source_ref for item in claim.evidence],
                        "excerpt": " ".join(item.excerpt for item in claim.evidence),
                        "version": page.version,
                        "content_hash": page.content_hash,
                    }
                )
        rows_present = bool(rows)
    if time.monotonic() - start >= SEARCH_TIMEOUT_SECONDS:
        _finish(ERROR_BUDGET_EXCEEDED, budget_exceeded=True)
        return _timeout_result(str(root))
    if not rows_present:
        _finish("invalid_request" if corrupt_seen else "")
        return []
    if cached is None:
        indexed = _prefilter_rows(rows, query, levels, now, tid)
    if not indexed:
        _finish("invalid_request" if corrupt_seen else "")
        return []
    shortlist = [_row_to_page_claim(row, tid) for row in indexed]
    query_vec = _hashed_vector(query_tokens)
    bm25 = _corpus_bm25(shortlist, query_tokens)
    ranked: list[tuple[float, WikiPage, Claim, dict[str, float]]] = []
    for (page, claim), lex in zip(shortlist, bm25):
        if lex <= 0:
            continue
        if time.monotonic() - start >= SEARCH_TIMEOUT_SECONDS:
            _finish(ERROR_BUDGET_EXCEEDED, budget_exceeded=True)
            return _timeout_result(str(root))
        evidence_refs = " ".join(item.source_ref for item in claim.evidence)
        doc_vec = _hashed_vector(
            _tokens(f"{page.title} {claim.claim} {claim.source} {evidence_refs}")
        )
        vector_score = max(0.0, _cosine(query_vec, doc_vec))
        fresh = _freshness(claim.updated, now)
        confidence = min(1.0, max(0.0, claim.confidence))
        score = (
            0.40 * vector_score
            + 0.30 * (lex / (1.0 + lex))
            + 0.15 * fresh
            + 0.15 * confidence
        )
        ranked.append(
            (
                score,
                page,
                claim,
                {
                    "score": score,
                    "vector": vector_score,
                    "bm25": lex,
                    "freshness": fresh,
                    "confidence": confidence,
                },
            )
        )
    score_by_id = {row[2].id: row[0] for row in ranked}
    ordered = claim_authority.effective_claims(
        [(page, claim) for _score, page, claim, _parts in ranked],
        now=now,
        levels=levels,
        scores=score_by_id,
        trace_id=tid,
    )
    order_index = {claim.id: index for index, (_page, claim) in enumerate(ordered)}
    ranked.sort(key=lambda row: order_index[row[2].id])
    claim_authority.log_authority_tiebreaks(levels, trace_id=tid)
    limit_capped = limit > MAX_WIKI_RESULTS
    size = min(max(1, limit), MAX_WIKI_RESULTS)
    offset = int(cursor) if cursor else 0
    pool = ranked[offset : offset + SEARCH_CANDIDATE_POOL]
    window = pool[:size]
    next_offset = offset + len(window)
    next_cursor = str(next_offset) if next_offset < len(ranked) else ""
    truncated = limit_capped or bool(next_cursor)
    reason_code = (
        ERROR_BUDGET_EXCEEDED
        if next_cursor
        else ("invalid_request" if corrupt_seen else "")
    )
    results: list[RetrievalResult] = []
    for score, page, claim, parts in window:
        negotiation = [
            "source:wiki",
            f"score:{score:.4f}",
            f"mode:{mode}",
            f"authority:{claim.authority}",
            f"page_id:{page.id}",
            f"cursor:{cursor or '0'}",
        ]
        diag = _diag(tid, tuple(negotiation), reason_code)
        record = MemoryRecord(
            id=claim.id,
            scope=page.scope,
            kind="claim",
            layer="wiki",
            status=claim.status.value,
            version=page.version,
            content=claim.claim,
            provenance=claim.source,
            evidence=tuple(item.source_ref for item in claim.evidence),
            importance=max(1, min(10, int(round(claim.confidence * 10)))),
            dimensions={
                **{key: float(value) for key, value in parts.items()},
                "page_id": page.id,
                "path": page.path,
                "content_hash": page.content_hash,
                "authority": claim.authority,
            },
            diagnostics=diag,
        )
        results.append(
            RetrievalResult(
                items=(record,),
                truncated=truncated,
                next_cursor=next_cursor,
                diagnostics=diag,
            )
        )
    _finish(reason_code, budget_exceeded=bool(next_cursor))
    return results


def _load_overlay(notes: Path, page_id: str, trace_id: str) -> dict[str, JsonValue]:
    path = _overlay_file(notes, page_id, trace_id)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _merge_overlay(page: WikiPage, overlay: dict[str, JsonValue]) -> WikiPage:
    negotiation = list(page.diagnostics.negotiation)
    for key in ("synthesis", "summary", "confidence"):
        if key in overlay:
            entry = f"{key}:{overlay[key]}"
            if entry not in negotiation:
                negotiation.append(entry)
    raw_acl = overlay.get("acl")
    acl = (
        tuple(str(item) for item in raw_acl) if isinstance(raw_acl, list) else page.acl
    )
    return WikiPage(
        id=page.id,
        path=page.path,
        title=page.title,
        scope=page.scope,
        owner=str(overlay.get("owner", page.owner)),
        acl=acl,
        version=page.version,
        content_hash=page.content_hash,
        claims=page.claims,
        status=str(overlay.get("status", page.status)),
        diagnostics=Diagnostics(
            trace_id=page.diagnostics.trace_id,
            request_id=page.diagnostics.request_id,
            reason_code=page.diagnostics.reason_code,
            negotiation=tuple(negotiation),
        ),
    )


def wiki_get(
    id_or_path: str,
    *,
    context: Any = None,
    trace_id: str = "",
    access: AccessPolicy | None = None,
) -> WikiPage:
    """Read a wiki page by id or relative path inside the current tenant/scope root."""
    tid = _trace_id(trace_id)
    notes = _notes_root(context)
    root = wiki_dir(context)
    page: WikiPage | None = None
    if "/" in id_or_path or id_or_path.endswith(".md"):
        try:
            target = wiki_layout.require_inside(root, root / id_or_path)
        except BoundaryError as exc:
            raise _scope_error(tid, str(exc)) from exc
        if not target.is_file():
            raise KeyError(id_or_path)
        try:
            page = wiki_layout.parse_wiki_page(target)
        except (BoundaryError, OSError, ValueError) as exc:
            raise _scope_error(tid, str(exc)) from exc
    else:
        for candidate in _valid_pages(root):
            if candidate.id == id_or_path or Path(candidate.path).name == id_or_path:
                page = candidate
                break
    if page is None:
        raise KeyError(id_or_path)
    _check_scope(page.scope, context, tid, access)
    return _merge_overlay(page, _load_overlay(notes, page.id, tid))


def wiki_apply(
    patch: dict[str, Any], *, context: Any = None, trace_id: str = ""
) -> WikiPage:
    """Apply a narrow metadata or synthesis patch without touching the original body."""
    tid = _trace_id(trace_id)
    unknown = set(patch) - PATCH_ALLOWED
    if unknown:
        raise ValueError(f"unsupported wiki patch keys: {sorted(unknown)}")
    locator = patch.get("id") or patch.get("path") or patch.get("id_or_path")
    if not isinstance(locator, str) or not locator:
        raise ValueError("wiki patch requires an id or path locator")
    page = wiki_get(locator, context=context, trace_id=tid)
    notes = _notes_root(context)
    overlay = _load_overlay(notes, page.id, tid)
    for key in ("status", "owner", "acl", "synthesis", "summary", "confidence"):
        if key not in patch:
            continue
        value = patch[key]
        if key == "acl":
            overlay[key] = [str(item) for item in value]
        elif key == "confidence":
            overlay[key] = min(1.0, max(0.0, float(value)))
        else:
            overlay[key] = str(value)
    path = _overlay_file(notes, page.id, tid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(overlay, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    return _merge_overlay(page, overlay)


def wiki_lint(
    scope: ScopeRef, *, context: Any = None, trace_id: str = ""
) -> LintReport:
    """Detect provenance gaps and duplicate claim ID conflicts in the current scope."""
    tid = _trace_id(trace_id)
    _check_scope(scope, context, tid)
    root = wiki_dir(context)
    pages = [page for page in _valid_pages(root) if _scope_matches(page.scope, scope)]
    gaps: list[dict[str, JsonValue]] = []
    contradictions: list[dict[str, JsonValue]] = []
    authority_conflicts: list[dict[str, JsonValue]] = []
    expired_claims: list[dict[str, JsonValue]] = []
    by_id: dict[str, list[tuple[WikiPage, Claim]]] = defaultdict(list)
    levels = claim_authority.resolve_levels(context)
    order_by_level = {level.id: int(level.order) for level in levels}
    same_order: dict[int, set[str]] = defaultdict(set)
    for level in levels:
        same_order[int(level.order)].add(level.id)
    now = datetime.now(timezone.utc)
    claim_count = 0
    for page in pages:
        for claim in page.claims:
            claim_count += 1
            if not claim_authority.in_validity_window(claim, now, trace_id=tid):
                expired_claims.append(
                    {
                        "page_id": page.id,
                        "claim_id": claim.id,
                        "reason": "expired_or_not_effective",
                    }
                )
            order = order_by_level.get(claim.authority)
            if order is not None and len(same_order[order]) > 1:
                authorities: list[JsonValue] = [
                    str(item) for item in sorted(same_order[order])
                ]
                authority_conflicts.append(
                    {
                        "page_id": page.id,
                        "claim_id": claim.id,
                        "reason": "same_authority_conflict",
                        "order": order,
                        "authorities": authorities,
                    }
                )
            reasons: list[str] = []
            if not _claim_has_provenance(claim):
                reasons.append("missing_source")
            if not claim.evidence or any(
                not item.source_ref for item in claim.evidence
            ):
                reasons.append("missing_evidence")
            if claim.status != ClaimStatus.ACTIVE:
                reasons.append(
                    "stale" if claim.status == ClaimStatus.STALE else claim.status.value
                )
            for reason in reasons:
                gaps.append(
                    {
                        "page_id": page.id,
                        "claim_id": claim.id,
                        "reason": reason,
                    }
                )
            by_id[claim.id].append((page, claim))
    for rows in by_id.values():
        distinct = {(page.id, claim.claim) for page, claim in rows}
        if len(distinct) > 1:
            contradictions.append(
                {
                    "claim_id": rows[0][1].id,
                    "reason": "duplicate_claim_id_conflict",
                }
            )
    return LintReport(
        pages=len(pages),
        claims=claim_count,
        gaps=tuple(gaps),
        contradictions=tuple(contradictions),
        trace_id=tid,
        authority_conflicts=tuple(authority_conflicts),
        expired_claims=tuple(expired_claims),
    )
