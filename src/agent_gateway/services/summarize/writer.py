"""Writing refined facts into note files."""

import hashlib
import re
import time
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.core.memory_lifecycle import STATUS_ACTIVE, STATUS_HIDDEN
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
from agent_gateway.core.tenant import LOCAL_TENANT_ID, current_tenant_context
from agent_gateway.core.types import BoundaryError
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.provenance import (
    MEMORY_SOURCE_PREFIX,
    merge_memory_source_refs,
)
from agent_gateway.services.storage.wiki import (
    extract_wiki_body,
    parse_wiki_page,
    require_inside,
    wiki_root,
)
from agent_gateway.services.summarize.summary_llm import (
    write_error_log,
)

from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize.storage import (
    _normalize_slug,
    record_cold_sync_pending,
    resolve_target_file,
    write_to_cold_layer,
)
from agent_gateway.services.summarize.textutil import _max_segment_similarity


logger = _log_setup("summarize")
_KNOWN_SOURCE_STATUSES = frozenset({STATUS_ACTIVE, *STATUS_HIDDEN, "unknown"})


def _validated_source_status(source_status: str) -> str:
    status = str(source_status or "unknown").strip()
    if status not in _KNOWN_SOURCE_STATUSES:
        logger.warning(
            "unknown explicit source_status %r, treating as unknown", source_status
        )
        return "unknown"
    return status


def _collect_tags(memories: list[dict[str, Any]]) -> list[str]:
    return list(
        set(t for m in memories for t in (m.get("metadata") or {}).get("tags", []))
    )


def _strip_leading_h1(content: str) -> str:
    """Strip a leading # heading from the body, so it does not duplicate the file title written by the script."""
    lines = content.splitlines()
    while lines and re.match(r"^#\s+\S", lines[0]):
        lines.pop(0)
    return "\n".join(lines).strip()


def _wiki_root(context: Any = None) -> Path:
    return wiki_root(context)


def _inside_extracts(path: Path, context: Any = None) -> Path:
    root = _wiki_root(context)
    try:
        resolved = require_inside(root, path)
    except ValueError as exc:
        raise ValueError(f"path outside wiki directory: {path}") from exc
    if resolved == root:
        raise ValueError(f"path must point inside wiki directory: {path}")
    return resolved


def _prepare_extract_dir(target_dir: Path) -> None:
    _inside_extracts(target_dir / ".parent_check")
    target_dir.mkdir(parents=True, exist_ok=True)
    _inside_extracts(target_dir / ".parent_check")


def _merged_body(
    filepath: Path,
    title: str,
    content: str,
    today_str: str,
    is_append: bool,
    supersedes: bool,
) -> str:
    """Build the article body, preserving H1 section merge semantics."""
    content = _strip_leading_h1(content)
    supplement = t("mcp.summary.supplement_header", date=today_str)
    block = f"# {title}\n\n{supplement}\n\n{content}\n"
    if not is_append:
        if filepath.exists():
            raise FileExistsError(str(filepath))
        return f"# {title}\n\n{t('mcp.summary.auto_summary_header', date=today_str)}\n\n{content}\n"

    old = extract_wiki_body(filepath.read_text(encoding="utf-8"))
    target_slug = _normalize_slug(title)
    segments = re.split(r"(?m)^(?=#\s)", old)
    replaced = False
    out = []
    for seg in segments:
        head = seg.splitlines()[0] if seg.strip() else ""
        seg_slug = _normalize_slug(re.sub(r"^#\s+", "", head))
        if seg_slug and seg_slug == target_slug:
            # Same-named H1 section: keep the old content, append the new content as a
            # sub-section (prevents overwriting history). content has had its leading H1
            # stripped by _strip_leading_h1, so the added section needs # {title} to avoid a title-less block.
            old = seg.rstrip()
            if supersedes:
                # Correction type: mark the old section as deprecated at its end, to avoid old and new conclusions coexisting and contradicting each other
                old += "\n\n" + t("mcp.summary.deprecated_note")
            out.append(
                old
                + "\n\n---\n\n# "
                + title
                + "\n\n"
                + supplement
                + "\n\n"
                + content
                + "\n"
            )
            replaced = True
        else:
            out.append(seg)
    return (
        "".join(out) if replaced else old.rstrip() + "\n\n---\n\n" + block
    ).rstrip() + "\n"


def _wiki_page_for(
    rel: str,
    title: str,
    body: str,
    max_excerpt_chars: int = 400,
    source_memory_ids: tuple[str, ...] | list[str] = (),
    source_status: str = "unknown",
    version: int = 1,
    source_refs_truncated: bool = False,
) -> tuple[WikiPage, AccessPolicy, Diagnostics]:
    ctx = current_tenant_context()
    tenant = str(getattr(ctx, "tenant_id", LOCAL_TENANT_ID) or LOCAL_TENANT_ID)
    scope_id = bound_scope_id(None) or tenant_public_scope_id(tenant)
    scope = ScopeRef(tenant_id=tenant, scope_id=scope_id)
    digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
    refs, truncated = merge_memory_source_refs(source_memory_ids)
    negotiation = ["source_scope:batch"]
    if truncated or source_refs_truncated:
        negotiation.append("source_refs_truncated")
    diag = Diagnostics(
        trace_id=new_trace_id(),
        request_id="req-summarize",
        reason_code="",
        negotiation=tuple(negotiation),
    )
    evidence_diag = Diagnostics(
        trace_id=diag.trace_id,
        request_id=diag.request_id,
        reason_code="",
        negotiation=(),
    )
    active_refs = (
        set(refs) if _validated_source_status(source_status) == STATUS_ACTIVE else set()
    )
    linked = bool(active_refs)
    claim_status = ClaimStatus.ACTIVE if linked else ClaimStatus.STALE
    claim = Claim(
        id=f"summary-{digest}",
        claim=body,
        confidence=1.0 if linked else 0.0,
        source="",
        updated=time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
        status=claim_status,
        evidence=tuple(
            Evidence(
                id=f"ev-{digest}-{index}",
                excerpt=body[:max_excerpt_chars] if index == 0 else "",
                source_ref=ref,
                status=(
                    ClaimStatus.ACTIVE.value
                    if ref in active_refs
                    else ClaimStatus.STALE.value
                ),
                diagnostics=evidence_diag,
            )
            for index, ref in enumerate(refs)
        ),
        diagnostics=diag,
    )
    page = WikiPage(
        id=f"summary-{digest}",
        path=rel,
        title=title,
        scope=scope,
        owner="summarize",
        acl=(tenant,),
        version=version,
        content_hash="",
        claims=(claim,),
        status=claim_status.value,
        diagnostics=diag,
    )
    access = AccessPolicy(
        principal=Principal(
            tenant_id=tenant,
            user_id="",
            readable_scope_ids=(scope_id,),
            writable_scope_ids=(scope_id,),
        ),
        scope_filter=ScopeFilter(
            tenant_id=tenant,
            readable_scope_ids=(scope_id,),
            active_scope_id=scope_id,
        ),
        mode="personal",
        diagnostics=diag,
    )
    return page, access, diag


def _merge_into_file(
    filepath: Path,
    title: str,
    content: str,
    today_str: str,
    is_append: bool,
    supersedes: bool = False,
    source_memory_ids: tuple[str, ...] | list[str] = (),
    source_status: str = "unknown",
) -> bool:
    """Write the body through DocumentStore as a frontmatter WikiPage."""
    resolved = _inside_extracts(filepath)
    body = _merged_body(resolved, title, content, today_str, is_append, supersedes)
    rel = resolved.relative_to(_wiki_root()).as_posix()
    version = 1
    expected_version: int | None = 0
    linked_ids: tuple[str, ...] | list[str] = source_memory_ids
    source_refs_truncated = False
    if resolved.is_file():
        try:
            previous = parse_wiki_page(resolved)
            version = previous.version + 1
            expected_version = previous.version
            history = [
                item.source_ref
                for claim in previous.claims
                for item in claim.evidence
                if item.source_ref.startswith(MEMORY_SOURCE_PREFIX)
            ]
            linked_ids, source_refs_truncated = merge_memory_source_refs(
                linked_ids, history
            )
        except BoundaryError:
            version = 1
            expected_version = 0
    page, access, diag = _wiki_page_for(
        rel,
        title,
        body,
        source_memory_ids=linked_ids,
        source_status=source_status,
        version=version,
        source_refs_truncated=source_refs_truncated,
    )
    result = LocalDocumentStore().put(
        page, access=access, diagnostics=diag, expected_version=expected_version
    )
    if not result.ok:
        raise ValueError(f"wiki write rejected: {result.reason_code}")
    return True


def _sanitize_new_dir(dir_name: str) -> str:
    """Return one safe directory name; reject separators, dot segments and traversal."""
    raw = str(dir_name or "").strip()
    if (
        not raw
        or "/" in raw
        or "\\" in raw
        or "\x00" in raw
        or raw in (".", "..")
        or raw in sum_constants.summary_exclude_dirs()
    ):
        if raw:
            logger.warning(f"unsafe new directory {dir_name!r}, using wiki root")
        return ""
    parts = Path(raw).parts
    if len(parts) != 1 or parts[0] != raw:
        logger.warning(f"unsafe new directory {dir_name!r}, using wiki root")
        return ""
    return raw


def _write_articles_v2(
    results: list[dict[str, Any]],
    today_str: str,
    all_tags: list[str],
    source_memory_ids: list[str] | None = None,
    source_status: str = "unknown",
) -> dict[str, str]:
    """Phase 2 write: merge/fallback_merge write directly to the judged target; new goes
    through resolve_target_file's fallback to prevent collisions.
    Write exceptions are caught per item with try/except and logged as WRITE errors,
    without interrupting the remaining writes.
    Batch-write blind-spot fix: _run_refine's dup_skip reads the file "before batch
    write", so it cannot see earlier pending writes in the same run (same target, merge
    then fallback_merge); the write layer re-checks against the on-disk content before persisting."""
    updated: dict[str, str] = {}
    wiki_root = sum_constants.extracts_dir()
    cold_confidence = (
        1.0
        if _validated_source_status(source_status) == STATUS_ACTIVE
        and source_memory_ids
        else 0.0
    )
    for item in results:
        try:
            if item["action"] in ("merge", "fallback_merge"):
                filepath = wiki_root / item["target"]
                _inside_extracts(filepath)
                _prepare_extract_dir(filepath.parent)
                is_append = True
                # Batch-write blind-spot fix (a): when the same run already wrote this file
                # earlier, re-read the current on-disk content for a similarity re-check,
                # catching fallback_merge re-appending something highly similar to an earlier
                # section (measured sim 0.919).
                if str(filepath) in updated:
                    cur_text = filepath.read_text(encoding="utf-8")
                    sim = _max_segment_similarity(item.get("content", ""), cur_text)
                    if sim > sum_constants.summary_dup_sim_threshold():
                        logger.warning(
                            f"batch-write re-check: {item['target']} similarity {sim:.2f} to an"
                            f" earlier write in the same run too high, skipping"
                        )
                        continue
            else:
                dir_name = _sanitize_new_dir(item["dir"])
                target_dir = wiki_root / dir_name if dir_name else wiki_root
                _prepare_extract_dir(target_dir)
                filepath, is_append = resolve_target_file(target_dir, item["title"])
                _inside_extracts(filepath)
            ok = _merge_into_file(
                filepath,
                item["title"],
                item["content"],
                today_str,
                is_append,
                supersedes=bool(item.get("supersedes", False)),
                source_memory_ids=source_memory_ids or (),
                source_status=source_status,
            )
            if not ok:
                continue
            # Lightweight QC: warn on abnormal file size (does not block)
            try:
                size = filepath.stat().st_size
                if size > 500_000:
                    logger.warning(f"QC: {filepath} abnormal size ({size // 1024}KB)")
            except OSError:
                pass
            updated[str(filepath)] = "append" if is_append else "new"
            item["written"] = True
            item["cold_synced"] = False
            try:
                cold_ok = write_to_cold_layer(
                    content=item["content"],
                    source_file=str(filepath),
                    category=filepath.parent.name or "wiki",
                    tags=all_tags,
                    confidence=cold_confidence,
                    source_memory_ids=source_memory_ids,
                )
            except Exception as e:
                write_error_log(f"cold sync failed {filepath}: {e}", code="COLD_SYNC")
                cold_ok = False
            item["cold_synced"] = bool(cold_ok)
            if not cold_ok:
                record_cold_sync_pending(
                    item["content"],
                    str(filepath),
                    filepath.parent.name or "wiki",
                    tags=all_tags,
                    confidence=cold_confidence,
                    source_memory_ids=source_memory_ids,
                )
        except Exception as e:
            write_error_log(
                f"write failed {item.get('topic', '')!r}: {e}", code="WRITE"
            )
            continue
    return updated
