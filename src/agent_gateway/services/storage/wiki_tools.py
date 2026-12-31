"""Wiki claims compilation, hybrid search, read, narrow patch and lint tools."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED, TRACE_ID_PATTERN
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    DomainBoundaryError,
    MemoryRecord,
    RetrievalResult,
    WikiPage,
)
from agent_gateway.core.principal import ScopeRef
from agent_gateway.core.scope import bound_scope_id
from agent_gateway.core.tenant import LOCAL_TENANT_ID, current_tenant_context
from agent_gateway.core.types import BoundaryError, JsonValue
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event
from agent_gateway.services.storage.provenance import classify_fabrication

SCOPE_INVALID = "scope_invalid"
CACHE_REL = Path(".wiki-cache")
CLAIMS_FILE = "claims.jsonl"
OVERLAY_DIR = "overlays"
COMPILE_BATCH = 32
COMPILE_TIMEOUT_SECONDS = 30
INDEX_REBUILD_BATCH = 64
FABRICATED_MARKERS = ("编造", "部分编造", "fabricated", "partial_fabricated")
VECTOR_DIM = 128
TOKEN_RE = re.compile(r"[a-z0-9]+|[一-鿿]")
NEGATION_MARKERS = ("不", "非", "无", "not ", "no ", "never ")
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


def _diag(trace_id: str, negotiation: tuple[str, ...] = ()) -> Diagnostics:
    return Diagnostics(
        trace_id=trace_id,
        request_id="req-wiki",
        reason_code="",
        negotiation=negotiation,
    )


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
) -> None:
    ctx = context if context is not None else current_tenant_context()
    expected_tenant = (
        getattr(ctx, "tenant_id", LOCAL_TENANT_ID)
        if ctx is not None
        else LOCAL_TENANT_ID
    )
    if scope.tenant_id != expected_tenant:
        raise _scope_error(trace_id, "tenant mismatch")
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
            raise _scope_error(trace_id, "scope filter denies scope")
        if (
            access.scope_filter.active_scope_id
            and access.scope_filter.active_scope_id != scope.scope_id
        ):
            raise _scope_error(trace_id, "active scope mismatch")


def _scope_matches(page_scope: ScopeRef, scope: ScopeRef) -> bool:
    return (
        page_scope.tenant_id == scope.tenant_id
        and page_scope.scope_id == scope.scope_id
    )


def _valid_pages(root: Path) -> list[WikiPage]:
    if not root.is_dir():
        return []
    pages: list[WikiPage] = []
    for path in sorted(root.rglob("*.md")):
        if ".corrupt-" in path.name:
            continue
        try:
            pages.append(wiki_layout.parse_wiki_page(path))
        except (BoundaryError, OSError, ValueError):
            continue
    return pages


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
    offset = int(cursor) if cursor.isdigit() else 0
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
                "evidence": [item.source_ref for item in claim.evidence],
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


def _tokens(text: str) -> list[str]:
    raw = TOKEN_RE.findall(text.lower())
    tokens: list[str] = []
    for item in raw:
        if len(item) == 1 and "一" <= item <= "鿿":
            continue
        tokens.append(item)
    bigrams = [raw[i] + raw[i + 1] for i in range(len(raw) - 1)]
    return tokens + [item for item in bigrams if len(item) == 2]


def _hashed_vector(tokens: list[str]) -> list[float]:
    vector = [0.0] * VECTOR_DIM
    counts = Counter(tokens)
    for token, count in counts.items():
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:2], "big") % VECTOR_DIM
        sign = 1.0 if digest[2] & 1 else -1.0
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


def wiki_search(
    query: str,
    *,
    scope: ScopeRef,
    context: Any = None,
    limit: int = 5,
    trace_id: str = "",
    access: AccessPolicy | None = None,
) -> list[RetrievalResult]:
    """Hybrid wiki retrieval combining vector, BM25, freshness and confidence."""
    tid = _trace_id(trace_id)
    _check_scope(scope, context, tid, access)
    root = wiki_dir(context)
    query_tokens = _tokens(query)
    if not query_tokens or limit <= 0:
        return []
    candidates = [
        (page, claim)
        for page in _valid_pages(root)
        if _scope_matches(page.scope, scope)
        for claim in page.claims
        if claim.status != ClaimStatus.STALE
        and claim.confidence > 0
        and claim.source
        and claim.evidence
        and classify_fabrication(claim.claim)[0] != "current_fabrication"
    ]
    if not candidates:
        return []
    query_vec = _hashed_vector(query_tokens)
    bm25 = _corpus_bm25(candidates, query_tokens)
    now = datetime.now(timezone.utc)
    ranked: list[tuple[float, WikiPage, Claim, dict[str, float]]] = []
    for (page, claim), lex in zip(candidates, bm25):
        doc_vec = _hashed_vector(_tokens(f"{page.title} {claim.claim} {claim.source}"))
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
    ranked = [row for row in ranked if row[3]["bm25"] > 0]
    ranked.sort(key=lambda row: (-row[0], row[2].id))
    results: list[RetrievalResult] = []
    for score, page, claim, parts in ranked[:limit]:
        diag = _diag(tid, ("source:wiki", f"score:{score:.4f}"))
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
            },
            diagnostics=diag,
        )
        results.append(
            RetrievalResult(
                items=(record,),
                truncated=False,
                next_cursor="",
                diagnostics=diag,
            )
        )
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


def _subject_key(text: str) -> str:
    for marker in ("：", ":", "=", " is ", " 是 "):
        if marker in text:
            return text.split(marker, 1)[0].strip().lower()[:40]
    return text.strip().lower()[:40]


def wiki_lint(
    scope: ScopeRef, *, context: Any = None, trace_id: str = ""
) -> LintReport:
    """Detect provenance gaps and contradictory claims in the current scope."""
    tid = _trace_id(trace_id)
    _check_scope(scope, context, tid)
    root = wiki_dir(context)
    pages = [page for page in _valid_pages(root) if _scope_matches(page.scope, scope)]
    gaps: list[dict[str, JsonValue]] = []
    contradictions: list[dict[str, JsonValue]] = []
    grouped: dict[str, list[tuple[WikiPage, Claim]]] = defaultdict(list)
    by_id: dict[str, list[tuple[WikiPage, Claim]]] = defaultdict(list)
    claim_count = 0
    for page in pages:
        for claim in page.claims:
            claim_count += 1
            reasons: list[str] = []
            if not claim.source:
                reasons.append("missing_source")
            if not claim.evidence or any(
                not item.source_ref for item in claim.evidence
            ):
                reasons.append("missing_evidence")
            if claim.status == ClaimStatus.STALE:
                reasons.append("stale")
            for reason in reasons:
                gaps.append(
                    {
                        "page_id": page.id,
                        "claim_id": claim.id,
                        "reason": reason,
                    }
                )
            grouped[_subject_key(claim.claim)].append((page, claim))
            by_id[claim.id].append((page, claim))
    for rows in grouped.values():
        for index, (left_page, left) in enumerate(rows):
            for right_page, right in rows[index + 1 :]:
                if left.claim == right.claim:
                    continue
                text = f"{left.claim} {right.claim}".lower()
                if any(marker in text for marker in NEGATION_MARKERS):
                    contradictions.append(
                        {
                            "left": left.id,
                            "right": right.id,
                            "left_page": left_page.id,
                            "right_page": right_page.id,
                            "reason": "conflicting_claim",
                        }
                    )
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
    )
