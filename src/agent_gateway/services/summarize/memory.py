"""Memory fetch, tag/processed filters, and fact text building."""

from datetime import date, datetime, timedelta, timezone
from typing import Any

from agent_gateway.core.config import (
    summary_exclude_tags,
)
from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.core.memory_lifecycle import (
    PROCESSED_CONSUMED_MASK,
    PROCESSED_FIELD,
    STATUS_ACTIVE,
    STATUS_FIELD,
    is_public,
)
from agent_gateway.services.summarize.summary_llm import (
    _HTTP,
    write_error_log,
)

from agent_gateway.services.summarize import constants as sum_constants


logger = _log_setup("summarize")


def _parse_since(today: date, since: str | None) -> datetime:
    if since:
        try:
            parsed = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.combine(
        today - timedelta(days=sum_constants.summary_memory_days()),
        datetime.min.time(),
        tzinfo=timezone.utc,
    )


def fetch_memories(
    today: date,
    *,
    since: str | None = None,
    cursor: int | str | None = None,
) -> dict[str, Any] | None:
    """Fetch recent memories across pages.

    Returns {results, truncated, remaining, next_cursor, window_since, pages} or
    None on error. Supports resuming from a time window (`since`) or offset
    cursor; legacy servers without pagination metadata are marked truncated
    instead of silently stopping at the first page.
    """
    window = _parse_since(today, since)
    offset = max(0, int(cursor or 0))
    results: list[dict[str, Any]] = []
    truncated = False
    remaining: int | None = None
    next_cursor: str | None = None
    pages = 0
    try:
        while True:
            params: dict[str, Any] = {
                "since": window.isoformat(),
                "limit": sum_constants.summary_memory_limit(),
            }
            if offset:
                params["offset"] = offset
            resp = _HTTP.get(
                f"{sum_constants.memory_server_url()}/api/memories/recent",
                params=params,
            )
            resp.raise_for_status()
            body: Any = resp.json()
            pages += 1
            if isinstance(body, list):
                page_items: list[dict[str, Any]] = body
                page_meta: dict[str, Any] = {}
            else:
                page_items = body.get("results", []) or []
                page_meta = body
            results.extend(page_items)
            has_page_meta = any(
                key in page_meta
                for key in ("has_more", "next_offset", "next_cursor", "truncated")
            )
            if has_page_meta:
                more = bool(page_meta.get("has_more")) or bool(
                    page_meta.get("truncated")
                )
                if not more:
                    truncated = False
                    remaining = page_meta.get("remaining")
                    next_cursor = None
                    break
                raw_cursor = page_meta.get("next_cursor")
                if raw_cursor in (None, ""):
                    raw_cursor = page_meta.get("next_offset")
                if raw_cursor in (None, ""):
                    truncated = True
                    remaining = page_meta.get("remaining")
                    break
                try:
                    new_offset = int(raw_cursor)
                except (TypeError, ValueError):
                    truncated = True
                    remaining = page_meta.get("remaining")
                    next_cursor = str(raw_cursor)
                    break
                if new_offset <= offset or not page_items:
                    truncated = True
                    remaining = page_meta.get("remaining")
                    next_cursor = str(new_offset)
                    break
                offset = new_offset
                next_cursor = str(new_offset)
                remaining = page_meta.get("remaining")
                continue
            if len(page_items) >= sum_constants.summary_memory_limit():
                truncated = True
                remaining = None
                next_cursor = str(offset + len(page_items))
            break
        return {
            "results": results,
            "truncated": truncated,
            "remaining": remaining,
            "next_cursor": next_cursor,
            "window_since": window.isoformat(),
            "pages": pages,
        }
    except Exception as e:
        write_error_log(f"Failed to fetch memories: {e}", code="FETCH_MEMORY")
        return None


def _filter_processed(memories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Skip summarized (bit0) and retired (bit1) memories, plus non-active lifecycle states.

    bit1 is the belt-and-braces signal: even a consumer that only reads processed will
    not re-digest content a newer revision replaced.
    """
    kept: list[dict[str, Any]] = []
    for m in memories:
        # metadata may be explicitly null (key present, value None); `.get("metadata", {})` would return None and raise AttributeError
        meta = m.get("metadata") or {}
        if not is_public(meta):
            continue
        flags = int(meta.get(PROCESSED_FIELD, 0) or 0)
        if flags & PROCESSED_CONSUMED_MASK:
            continue
        if str(meta.get(STATUS_FIELD) or STATUS_ACTIVE) != STATUS_ACTIVE:
            continue
        kept.append(m)
    return kept


def _filter_by_tags(memories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Skip memories containing excluded tags (workflow/format entries, not technical knowledge).

    The excluded-tag list is read from the SUMMARY_EXCLUDE_TAGS environment variable
    (comma-separated), or from the mcp.excludeTags config in config.yaml.
    """
    exclude = summary_exclude_tags()
    if not exclude:
        return memories
    kept: list[dict[str, Any]] = []
    skipped = 0
    for m in memories:
        tags = set((m.get("metadata") or {}).get("tags", []))
        if tags & exclude:
            skipped += 1
            logger.debug(
                "tag filter skip: tags=%s | %s",
                tags & exclude,
                str(m.get("memory", ""))[:50],
            )
        else:
            kept.append(m)
    if skipped:
        logger.info(
            f"tag filter skipped {skipped} entries (excluded tags: {exclude}), {len(kept)} remaining"
        )
    return kept


def _mark_processed(memory_ids: list[str], bit: int = 0) -> int:
    """Batch-set the processed bit to 1 for memories (called after a successful write). A failure does not block the summary; returns the success count."""
    if not memory_ids:
        return 0
    try:
        resp = _HTTP.post(
            f"{sum_constants.memory_server_url()}/api/memories/processed",
            json={"memory_ids": memory_ids, "bit": bit, "value": 1},
        )
        resp.raise_for_status()
        updated: int = resp.json().get("updated", 0)
        logger.info(f"Marked {updated}/{len(memory_ids)} memories as processed")
        return updated
    except Exception as e:
        logger.warning(f"Failed to mark as processed: {e}")
        return 0


def _memory_date(m: dict[str, Any]) -> str:
    """Extract the MM-DD date from a memory entry; prefers created_at (the server's recent
    endpoint already filters and sorts by it), returns an empty string on missing key/exception."""
    raw: str = m.get("created_at") or m.get("updated_at") or ""
    return raw[5:10] if len(raw) >= 10 else ""


def _build_facts_text_v2(memories: list[dict[str, Any]]) -> str:
    # A memory item's body is under the `memory` key (returned by the REST API); the
    # `content` key does not exist -> reading the wrong one yields empty
    # Straight double quotes are normalized to CJK quotes (alternating open/close as a
    # pair): when the LLM copies source text it carries bare quotes into JSON string
    # values without escaping, causing downstream _parse_json_any to fail (measured 2026-08-05)
    def _clean(text: str) -> str:
        out = []
        open_q = True
        for ch in text:
            if ch == '"':
                out.append("“" if open_q else "”")
                open_q = not open_q
            else:
                out.append(ch)
        return "".join(out)

    return "\n".join(
        f"- [{','.join(m.get('metadata', {}).get('tags', []))}] "
        f"[{_memory_date(m) or t('mcp.summary.unknown_date')}] "
        f"{_clean(m.get('memory') or m.get('content') or '')}"
        for m in memories
    )
