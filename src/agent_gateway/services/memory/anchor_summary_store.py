"""Anchor summary cache storage, snapshots, parsing and read views."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event, get_event
from agent_gateway.core.time_utils import parse_iso_utc
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import store
from agent_gateway.services.memory.anchor_facts import (
    load_anchor_facts_batch,
    summary_facts,
    summary_facts_with_connection,
)

logger = setup_logging("server")

SUMMARY_PROMPT_BUDGET = 24000
PREVIEW_MAX_CHARS = 120
AUTO_REFRESH_BASE_BACKOFF_SECONDS = 3600.0
AUTO_REFRESH_MAX_BACKOFF_SECONDS = 86400.0


def _log_refresh(
    anchor_id: str,
    lang: str,
    trigger: str,
    result: str,
    *,
    mode: str = "",
    facts_total: int = 0,
    delta_added: int = 0,
    delta_changed: int = 0,
    delta_removed: int = 0,
    chunks: int = 0,
    llm_calls: int = 0,
    latency_ms: float = 0.0,
    error_code: str = "",
) -> None:
    spec = get_event("server", Event.ANCHOR_SUMMARY_REFRESH)
    marker = spec.marker if spec is not None else Event.ANCHOR_SUMMARY_REFRESH.value
    logger.info(
        "%s anchor_id=%s lang=%s trigger=%s result=%s mode=%s "
        "facts_total=%s delta_added=%s delta_changed=%s delta_removed=%s "
        "chunks=%s llm_calls=%s latency_ms=%s error_code=%s",
        marker,
        anchor_id,
        lang,
        trigger,
        result,
        mode,
        facts_total,
        delta_added,
        delta_changed,
        delta_removed,
        chunks,
        llm_calls,
        f"{latency_ms:.1f}",
        error_code,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def retry_delay(attempts: int) -> float:
    exponent = max(0, int(attempts) - 1)
    return min(
        AUTO_REFRESH_BASE_BACKOFF_SECONDS * (2**exponent),
        AUTO_REFRESH_MAX_BACKOFF_SECONDS,
    )


def _snapshot_item(fact: dict[str, Any]) -> dict[str, Any]:
    return {
        "edge_id": int(fact["edge_id"]),
        "predicate": str(fact.get("predicate") or ""),
        "object": str(fact.get("object") or ""),
        "category": str(fact.get("category") or ""),
        "slot": str(fact.get("slot") or ""),
        "polarity": str(fact.get("polarity") or ""),
    }


def facts_snapshot(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (_snapshot_item(fact) for fact in facts), key=lambda item: int(item["edge_id"])
    )


def facts_hash(snapshot: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _snapshot_line(item: dict[str, Any], subject: str) -> str:
    return (
        f"{item['edge_id']} | {subject} | {item['predicate']} | {item['object']} | "
        f"{item['category']} | {item['slot']} | {item['polarity']}"
    )


def _items_text(items: list[dict[str, Any]], subject: str) -> str:
    return "\n".join(_snapshot_line(item, subject) for item in items)


def delta_snapshot(
    old_snapshot: list[dict[str, Any]], current: list[dict[str, Any]]
) -> dict[str, Any]:
    old_by_id = {int(item["edge_id"]): item for item in old_snapshot}
    current_by_id = {int(item["edge_id"]): item for item in current}
    added: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for edge_id, item in current_by_id.items():
        previous = old_by_id.get(edge_id)
        if previous is None:
            added.append(item)
        elif previous != item:
            changed.append(item)
    removed_ids = sorted(
        edge_id for edge_id in old_by_id if edge_id not in current_by_id
    )
    return {
        "added": added,
        "changed": changed,
        "removed_ids": removed_ids,
        "snapshot": current,
    }


def _flatten_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for section in sections:
        for point in section.get("points") or []:
            points.append(point)
    return points


def prune_sections(
    sections: list[dict[str, Any]], removed_ids: set[int]
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for section in sections:
        points: list[dict[str, Any]] = []
        for point in section.get("points") or []:
            ids = [
                int(edge_id)
                for edge_id in point.get("edge_ids") or []
                if int(edge_id) not in removed_ids
            ]
            if ids:
                points.append({"text": str(point.get("text") or ""), "edge_ids": ids})
        if points:
            result.append(
                {
                    "title": str(section.get("title") or "summary"),
                    "points": points,
                }
            )
    return result


def _coerce_sections(
    raw_sections: list[Any],
    *,
    allowed_ids: set[int] | None = None,
    required_any_of: set[int] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw_section in raw_sections:
        if not isinstance(raw_section, dict):
            continue
        title = str(raw_section.get("title") or "").strip() or "summary"
        raw_points = raw_section.get("points")
        if not isinstance(raw_points, list):
            continue
        points: list[dict[str, Any]] = []
        for raw_point in raw_points:
            if not isinstance(raw_point, dict):
                continue
            text = str(raw_point.get("text") or "").strip()
            raw_ids = raw_point.get("edge_ids")
            if not text or not isinstance(raw_ids, list):
                continue
            ids: list[int] = []
            seen: set[int] = set()
            for raw_id in raw_ids:
                if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
                    continue
                try:
                    edge_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if edge_id in seen:
                    continue
                if allowed_ids is not None and edge_id not in allowed_ids:
                    continue
                seen.add(edge_id)
                ids.append(edge_id)
            if not ids:
                continue
            if required_any_of is not None and not (seen & required_any_of):
                continue
            points.append({"text": text, "edge_ids": ids})
        if points:
            result.append({"title": title, "points": points})
    return result


def parse_summary_sections(
    raw: str,
    allowed_ids: set[int],
    *,
    required_any_of: set[int] | None = None,
) -> list[dict[str, Any]] | None:
    parsed, recovered = llm_client.parse_json_partial(raw)
    if recovered or not isinstance(parsed, dict):
        return None
    raw_sections = parsed.get("sections")
    if not isinstance(raw_sections, list):
        return None
    return _coerce_sections(
        raw_sections, allowed_ids=allowed_ids, required_any_of=required_any_of
    )


def merge_incremental(
    existing_sections: list[dict[str, Any]],
    new_sections: list[dict[str, Any]],
    allowed_ids: set[int],
    *,
    changed_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    invalidated = set(changed_ids or set())
    new_point_sets = [
        set(int(edge_id) for edge_id in point.get("edge_ids") or [])
        for point in _flatten_sections(new_sections)
    ]
    result: list[dict[str, Any]] = []
    for section in existing_sections:
        points: list[dict[str, Any]] = []
        for point in section.get("points") or []:
            ids = [
                int(edge_id)
                for edge_id in point.get("edge_ids") or []
                if int(edge_id) in allowed_ids and int(edge_id) not in invalidated
            ]
            if not ids:
                continue
            id_set = set(ids)
            if any(id_set <= covered and covered for covered in new_point_sets):
                continue
            points.append({"text": str(point.get("text") or ""), "edge_ids": ids})
        if points:
            result.append(
                {"title": str(section.get("title") or "summary"), "points": points}
            )
    existing_keys = {
        (point["text"], tuple(point["edge_ids"])) for point in _flatten_sections(result)
    }
    for section in new_sections:
        title = str(section.get("title") or "summary")
        points = []
        for point in section.get("points") or []:
            ids = [
                int(edge_id)
                for edge_id in point.get("edge_ids") or []
                if int(edge_id) in allowed_ids
            ]
            if not ids:
                continue
            key = (str(point.get("text") or ""), tuple(ids))
            if key in existing_keys:
                continue
            existing_keys.add(key)
            points.append({"text": key[0], "edge_ids": ids})
        if not points:
            continue
        target = next((item for item in result if item["title"] == title), None)
        if target is None:
            result.append({"title": title, "points": points})
        else:
            target["points"].extend(points)
    return result


def _prompt_sha256() -> str:
    rendered = prompt_loader.prompt(
        "anchor_summary",
        anchor_name="",
        existing_summary="",
        facts_text="",
        removed_edge_ids="",
    )
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


_SUMMARY_ROW_SQL = (
    "SELECT anchor_id, lang, content, facts_snapshot, facts_hash, model, "
    "prompt_sha256, fact_count, status, last_error, attempts, "
    "next_retry_at, updated_at, scope_id FROM anchor_summaries"
)


def _bound_scope_id() -> str | None:
    from agent_gateway.core.scope import current_scope_filter

    bound = current_scope_filter()
    return bound.active_scope_id if bound is not None else None


def _anchor_scope(
    connection: sqlite3.Connection, anchor_id: str, scope_id: str | None = None
) -> str:
    resolved = scope_id if scope_id is not None else _bound_scope_id()
    if resolved is not None:
        return str(resolved)
    row = connection.execute(
        "SELECT scope_id FROM anchors WHERE entity_id=? "
        "ORDER BY CASE WHEN scope_id!='' THEN 0 ELSE 1 END, scope_id LIMIT 1",
        (anchor_id,),
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def _row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "anchor_id": str(row[0]),
        "lang": str(row[1]),
        "content": row[2],
        "facts_snapshot": str(row[3] or "[]"),
        "facts_hash": str(row[4] or ""),
        "model": str(row[5] or ""),
        "prompt_sha256": str(row[6] or ""),
        "fact_count": int(row[7] or 0),
        "status": str(row[8] or ""),
        "last_error": str(row[9] or ""),
        "attempts": int(row[10] or 0),
        "next_retry_at": row[11],
        "updated_at": str(row[12] or ""),
        "scope_id": str(row[13] or "") if len(row) > 13 else "",
    }


def _load_row(
    anchor_id: str,
    lang: str,
    db_path: str | None,
    scope_id: str | None = None,
) -> dict[str, Any] | None:
    resolved_scope = scope_id if scope_id is not None else _bound_scope_id()
    with store.connect(db_path) as connection:
        rows = connection.execute(
            f"{_SUMMARY_ROW_SQL} WHERE anchor_id=? AND lang=?",
            (anchor_id, lang),
        ).fetchall()
        if not rows:
            return None
        if resolved_scope is not None:
            for row in rows:
                item = _row_to_dict(row)
                if item["scope_id"] == str(resolved_scope):
                    return item
            return None
        if len(rows) == 1:
            return _row_to_dict(rows[0])
        scope = _anchor_scope(connection, anchor_id)
        for row in rows:
            item = _row_to_dict(row)
            if item["scope_id"] == scope:
                return item
    return _row_to_dict(rows[0])


def _load_rows(
    connection: sqlite3.Connection,
    anchor_ids: list[str],
    lang: str,
    scope_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    if scope_id is None:
        scope_id = _bound_scope_id()
    for start in range(0, len(anchor_ids), 500):
        chunk = anchor_ids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        params: list[Any] = [lang, *chunk]
        if scope_id is not None:
            scope_clause = " AND scope_id=?"
            params.append(str(scope_id))
        else:
            from agent_gateway.core.scope import legacy_unscoped_visible

            if not legacy_unscoped_visible():
                scope_clause = " AND 1=0"
            else:
                scope_clause = (
                    " AND (scope_id='' OR EXISTS (SELECT 1 FROM anchors a "
                    "WHERE a.entity_id=anchor_summaries.anchor_id "
                    "AND a.scope_id=anchor_summaries.scope_id) "
                    "OR NOT EXISTS (SELECT 1 FROM anchors a WHERE a.entity_id=anchor_summaries.anchor_id))"
                )
        for row in connection.execute(
            f"{_SUMMARY_ROW_SQL} WHERE lang=? AND anchor_id IN ({placeholders})"
            f"{scope_clause}",
            params,
        ).fetchall():
            item = _row_to_dict(row)
            rows.setdefault(item["anchor_id"], item)
    return rows


def _unique_ids(anchor_ids: Iterable[str]) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for raw in anchor_ids:
        value = str(raw)
        if value not in seen:
            seen.add(value)
            ids.append(value)
    return ids


def _parse_stored_sections(
    content: Any, *, allowed_ids: set[int] | None = None
) -> list[dict[str, Any]] | None:
    if not content:
        return None
    try:
        parsed = json.loads(str(content))
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    sections = parsed.get("sections")
    if not isinstance(sections, list):
        return None
    return _coerce_sections(sections, allowed_ids=allowed_ids)


def _parse_stored_snapshot(raw: Any) -> list[dict[str, Any]] | None:
    try:
        parsed = json.loads(str(raw or "[]"))
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list):
        return None
    result: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict) or "edge_id" not in item:
            return None
        try:
            edge_id = int(item["edge_id"])
        except (TypeError, ValueError):
            return None
        result.append(
            {
                "edge_id": edge_id,
                "predicate": str(item.get("predicate") or ""),
                "object": str(item.get("object") or ""),
                "category": str(item.get("category") or ""),
                "slot": str(item.get("slot") or ""),
                "polarity": str(item.get("polarity") or ""),
            }
        )
    return result


def _in_backoff(row: dict[str, Any], now: datetime) -> bool:
    if row.get("status") != "error":
        return False
    retry_at = parse_iso_utc(str(row.get("next_retry_at") or "").strip())
    if retry_at is None:
        return False
    return retry_at > now


def _write_success(
    anchor_id: str,
    lang: str,
    sections: list[dict[str, Any]],
    snapshot: list[dict[str, Any]],
    snapshot_hash: str,
    model: str,
    prompt_sha: str,
    fact_count: int,
    db_path: str | None,
    scope_id: str | None = None,
) -> None:
    now = _utc_now().isoformat()
    content = json.dumps(
        {"sections": sections}, ensure_ascii=False, separators=(",", ":")
    )
    with store.connect(db_path) as connection:
        scope = _anchor_scope(connection, anchor_id, scope_id)
        connection.execute(
            "INSERT INTO anchor_summaries (anchor_id, lang, content, facts_snapshot, "
            "facts_hash, model, prompt_sha256, fact_count, status, last_error, "
            "attempts, next_retry_at, updated_at, scope_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ok', '', 0, NULL, ?, ?) "
            "ON CONFLICT(anchor_id, scope_id, lang) DO UPDATE SET content=excluded.content, "
            "facts_snapshot=excluded.facts_snapshot, facts_hash=excluded.facts_hash, "
            "model=excluded.model, prompt_sha256=excluded.prompt_sha256, "
            "fact_count=excluded.fact_count, status='ok', last_error='', attempts=0, "
            "next_retry_at=NULL, updated_at=excluded.updated_at",
            (
                anchor_id,
                lang,
                content,
                json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
                snapshot_hash,
                model,
                prompt_sha,
                fact_count,
                now,
                scope,
            ),
        )
        connection.commit()


def _record_failure(
    anchor_id: str,
    lang: str,
    existing: dict[str, Any] | None,
    error_code: str,
    db_path: str | None,
    scope_id: str | None = None,
) -> int:
    attempts = int(existing["attempts"]) + 1 if existing is not None else 1
    now = _utc_now()
    next_retry = (now + timedelta(seconds=retry_delay(attempts))).isoformat()
    now_iso = now.isoformat()
    with store.connect(db_path) as connection:
        scope = (
            str(existing.get("scope_id") or "")
            if existing is not None and existing.get("scope_id")
            else _anchor_scope(connection, anchor_id, scope_id)
        )
        if existing is None:
            connection.execute(
                "INSERT INTO anchor_summaries (anchor_id, lang, content, facts_snapshot, "
                "facts_hash, model, prompt_sha256, fact_count, status, last_error, "
                "attempts, next_retry_at, updated_at, scope_id) "
                "VALUES (?, ?, NULL, '[]', '', '', '', 0, 'error', ?, ?, ?, ?, ?)",
                (anchor_id, lang, error_code, attempts, next_retry, now_iso, scope),
            )
        else:
            connection.execute(
                "UPDATE anchor_summaries SET status='error', last_error=?, "
                "attempts=?, next_retry_at=?, updated_at=? "
                "WHERE anchor_id=? AND lang=? AND scope_id=?",
                (error_code, attempts, next_retry, now_iso, anchor_id, lang, scope),
            )
        connection.commit()
    return attempts


def due_for_access(
    anchor_ids: Iterable[str],
    lang: str = "",
    db_path: str | None = None,
    scope_id: str | None = None,
) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for raw in anchor_ids:
        value = str(raw)
        if value and value not in seen:
            seen.add(value)
            ids.append(value)
    if not ids:
        return []
    if not llm_client.is_configured():
        return []
    resolved_lang = lang or prompt_loader.current_lang()
    now = _utc_now()
    rows: dict[str, dict[str, Any]] = {}
    with store.connect(db_path) as connection:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            params: list[Any] = [resolved_lang, *chunk]
            scope_clause = ""
            if scope_id is not None:
                scope_clause = " AND scope_id=?"
                params.append(scope_id)
            for row in connection.execute(
                "SELECT anchor_id, status, next_retry_at FROM anchor_summaries "
                f"WHERE lang=? AND anchor_id IN ({placeholders}){scope_clause}",
                params,
            ).fetchall():
                rows[str(row[0])] = {
                    "status": str(row[1] or ""),
                    "next_retry_at": row[2],
                }
    return [
        anchor_id
        for anchor_id in ids
        if not (anchor_id in rows and _in_backoff(rows[anchor_id], now))
    ]


def _build_view(
    row: dict[str, Any],
    facts: list[dict[str, Any]],
    *,
    generating: bool,
    model: str,
    prompt_sha: str,
) -> dict[str, Any]:
    sections = _parse_stored_sections(row["content"])
    content_ok = sections is not None
    eligible = [fact for fact in facts if int(fact.get("evidence_count") or 0) > 0]
    snapshot = facts_snapshot(eligible)
    stale = (
        row["status"] != "ok"
        or not content_ok
        or row["facts_hash"] != facts_hash(snapshot)
        or row["model"] != model
        or row["prompt_sha256"] != prompt_sha
    )
    status = "pending" if generating and stale else row["status"]
    return {
        "sections": sections if sections is not None else [],
        "stale": bool(stale),
        "status": status,
        "generating": generating,
        "attempts": int(row["attempts"]),
        "last_error_code": row["last_error"],
        "updated_at": row["updated_at"],
        "fact_count": int(row["fact_count"]),
    }


def _current_generating(
    anchor_id: str,
    lang: str,
    db_path: str | None,
    scope_id: str | None = None,
) -> bool:
    from agent_gateway.services.memory import anchor_summary_refresh

    runtime = anchor_summary_refresh.current_refresh_runtime()
    if runtime is None:
        return False
    if scope_id is None:
        return runtime.is_inflight(anchor_id, lang, db_path=db_path)
    return runtime.is_inflight(anchor_id, lang, db_path=db_path, scope_id=scope_id)


def summary_view(
    anchor_id: str,
    *,
    facts: list[dict[str, Any]] | None = None,
    lang: str = "",
    db_path: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any] | None:
    resolved_lang = lang or prompt_loader.current_lang()
    row = _load_row(anchor_id, resolved_lang, db_path, scope_id)
    if row is None:
        return None
    selected = facts if facts is not None else summary_facts(anchor_id, db_path=db_path)
    scope = row.get("scope_id") or scope_id
    return _build_view(
        row,
        selected,
        generating=_current_generating(anchor_id, resolved_lang, db_path, scope),
        model=llm_client.model_identity(),
        prompt_sha=_prompt_sha256(),
    )


def summary_views(
    anchor_ids: Iterable[str],
    *,
    lang: str = "",
    facts_by_anchor: dict[str, list[dict[str, Any]]] | None = None,
    db_path: str | None = None,
    scope_id: str | None = None,
) -> dict[str, dict[str, Any] | None]:
    ids = _unique_ids(anchor_ids)
    if not ids:
        return {}
    resolved_lang = lang or prompt_loader.current_lang()
    model = llm_client.model_identity()
    prompt_sha = _prompt_sha256()
    now_dt = datetime.now().astimezone()
    with store.connect(db_path) as connection:
        rows = _load_rows(connection, ids, resolved_lang, scope_id)
        if facts_by_anchor is None:
            facts_map = summary_facts_with_connection(connection, ids, now_dt)
        else:
            facts_map = {
                anchor_id: list(facts_by_anchor.get(anchor_id) or [])
                for anchor_id in ids
            }
    result: dict[str, dict[str, Any] | None] = {}
    for anchor_id in ids:
        row = rows.get(anchor_id)
        if row is None:
            result[anchor_id] = None
            continue
        result[anchor_id] = _build_view(
            row,
            facts_map.get(anchor_id, []),
            generating=_current_generating(
                anchor_id, resolved_lang, db_path, row.get("scope_id") or scope_id
            ),
            model=model,
            prompt_sha=prompt_sha,
        )
    return result


def preview_text(view: dict[str, Any]) -> tuple[str, bool]:
    sections = view.get("sections") or []
    text = ""
    for section in sections:
        points = section.get("points") or []
        if points:
            text = str(points[0].get("text") or "")
            break
    if len(text) <= PREVIEW_MAX_CHARS:
        return text, False
    return text[: PREVIEW_MAX_CHARS - 1].rstrip() + "…", True


def _summary_state(
    db_path: str | None = None, scope_filter: Any = None
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    if scope_filter is None:
        from agent_gateway.core.scope import current_scope_filter

        scope_filter = current_scope_filter()
    lang = prompt_loader.current_lang()
    model = llm_client.model_identity()
    prompt_sha = _prompt_sha256()
    now_dt = datetime.now().astimezone()
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT anchor_id, lang, content, facts_hash, model, prompt_sha256, "
            "status, updated_at, scope_id FROM anchor_summaries"
        ).fetchall()
        allowed = (
            set(scope_filter.readable_scope_ids) if scope_filter is not None else None
        )
        from agent_gateway.core.scope import legacy_unscoped_visible

        include_empty = allowed is None or legacy_unscoped_visible()

        def visible_scope(raw: Any) -> bool:
            scope = str(raw or "")
            return allowed is None or scope in allowed or (include_empty and not scope)

        active_rows = connection.execute(
            "SELECT entity_id, scope_id FROM anchors WHERE status='active'"
        ).fetchall()
        scope_by_anchor = {
            str(row[0]): str(row[1] or "")
            for row in active_rows
            if visible_scope(row[1])
        }
        active_ids = sorted(scope_by_anchor)
        loaded = load_anchor_facts_batch(
            connection, active_ids, now_dt, scope_filter=scope_filter
        )
    rows = [row for row in rows if visible_scope(row[8])]
    by_key = {
        (str(row[0]), str(row[1]), str(row[8] or "")): {
            "content": row[2],
            "facts_hash": str(row[3] or ""),
            "model": str(row[4] or ""),
            "prompt_sha256": str(row[5] or ""),
            "status": str(row[6] or ""),
            "updated_at": str(row[7] or ""),
        }
        for row in rows
    }
    ok = error = stale = missing = 0
    oldest: str | None = None
    due: list[tuple[str, str]] = []
    empty_hash = facts_hash(facts_snapshot([]))
    for anchor_id in active_ids:
        raw_facts = loaded.get(anchor_id, ([], [], 0, 0))[0]
        facts = [fact for fact in raw_facts if int(fact.get("evidence_count") or 0) > 0]
        anchor_scope = scope_by_anchor.get(anchor_id, "")
        row = by_key.get((anchor_id, lang, anchor_scope))
        if not facts:
            if row is None:
                continue
            if (
                row["content"]
                and row["status"] == "ok"
                and row["facts_hash"] == empty_hash
                and row["model"] == model
                and row["prompt_sha256"] == prompt_sha
            ):
                continue
            stale += 1
            if row["status"] == "error":
                error += 1
            due.append((anchor_id, anchor_scope))
            updated = row["updated_at"]
            if updated and (oldest is None or updated < oldest):
                oldest = updated
            continue
        snapshot_hash = facts_hash(facts_snapshot(facts))
        if row is None:
            missing += 1
            stale += 1
            due.append((anchor_id, anchor_scope))
            continue
        if row["status"] == "error":
            error += 1
            stale += 1
            due.append((anchor_id, anchor_scope))
        elif (
            row["content"]
            and row["facts_hash"] == snapshot_hash
            and row["model"] == model
            and row["prompt_sha256"] == prompt_sha
        ):
            ok += 1
            continue
        else:
            stale += 1
            due.append((anchor_id, anchor_scope))
        updated = row["updated_at"]
        if updated and (oldest is None or updated < oldest):
            oldest = updated
    stats = {
        "rows": len(rows),
        "ok": ok,
        "error": error,
        "stale": stale,
        "missing": missing,
        "oldest_stale_updated_at": oldest,
    }
    return stats, due


def db_summary_stats(
    db_path: str | None = None, scope_filter: Any = None
) -> dict[str, Any]:
    return _summary_state(db_path, scope_filter)[0]


def due_for_schedule(
    db_path: str | None = None, scope_filter: Any = None
) -> list[tuple[str, str]]:
    """Active anchors with facts whose summary is missing or stale."""
    return _summary_state(db_path, scope_filter)[1]
