"""Cached LLM summaries for memory anchors: incremental generation and triggers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import anchors, store

logger = setup_logging("server")

SUMMARY_PROMPT_BUDGET = 24000
PREVIEW_MAX_CHARS = 120
AUTO_REFRESH_BASE_BACKOFF_SECONDS = 3600.0
AUTO_REFRESH_MAX_BACKOFF_SECONDS = 86400.0
REFRESH_QUEUE_MAX = 64
REFRESH_CONCURRENCY = 2

_STATE_LOCK = threading.Lock()
_QUEUED: set[tuple[str, str]] = set()
_INFLIGHT: set[tuple[str, str]] = set()
_FORCE_PENDING: set[tuple[str, str]] = set()
_QUEUE_JOBS: dict[tuple[str, str], dict[str, Any]] = {}
_STATS: dict[str, int] = {
    "enqueued": 0,
    "deduped": 0,
    "dropped": 0,
    "completed": 0,
    "failed": 0,
}
_LOOP: asyncio.AbstractEventLoop | None = None
_QUEUE: asyncio.Queue[dict[str, Any]] | None = None
_WORKER_TASK: asyncio.Task[None] | None = None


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
    logger.info(
        "[anchor_summary] refresh anchor_id=%s lang=%s trigger=%s result=%s mode=%s "
        "facts_total=%s delta_added=%s delta_changed=%s delta_removed=%s "
        "chunks=%s llm_calls=%s latency_ms=%s error_code=%s",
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


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone(timezone.utc)


def retry_delay(attempts: int) -> float:
    exponent = max(0, int(attempts) - 1)
    return min(
        AUTO_REFRESH_BASE_BACKOFF_SECONDS * (2**exponent),
        AUTO_REFRESH_MAX_BACKOFF_SECONDS,
    )


def summary_facts(
    anchor_id: str, *, db_path: str | None = None
) -> list[dict[str, Any]]:
    profile = anchors.anchor_profile(anchor_id, max_related=0, db_path=db_path)
    if profile is None:
        return []
    return [
        fact
        for fact in profile.get("facts") or []
        if int(fact.get("evidence_count") or 0) > 0
    ]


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
                except ValueError:
                    continue
                if edge_id in allowed_ids and edge_id not in seen:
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


def _chunk_items(
    items: list[dict[str, Any]], subject: str, budget: int = SUMMARY_PROMPT_BUDGET
) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for item in items:
        item_size = len(_snapshot_line(item, subject)) + 1
        if current and size + item_size > budget:
            chunks.append(current)
            current = []
            size = 0
        current.append(item)
        size += item_size
    if current:
        chunks.append(current)
    return chunks


def _prompt_sha256() -> str:
    rendered = prompt_loader.prompt(
        "anchor_summary",
        anchor_name="",
        existing_summary="",
        facts_text="",
        removed_edge_ids="",
    )
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _load_row(anchor_id: str, lang: str, db_path: str | None) -> dict[str, Any] | None:
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT anchor_id, lang, content, facts_snapshot, facts_hash, model, "
            "prompt_sha256, fact_count, status, last_error, attempts, "
            "next_retry_at, updated_at FROM anchor_summaries "
            "WHERE anchor_id=? AND lang=?",
            (anchor_id, lang),
        ).fetchone()
    if row is None:
        return None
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
    }


def _parse_stored_sections(content: Any) -> list[dict[str, Any]] | None:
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
    result: list[dict[str, Any]] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "summary")
        raw_points = section.get("points")
        if not isinstance(raw_points, list):
            continue
        points: list[dict[str, Any]] = []
        for point in raw_points:
            if not isinstance(point, dict):
                continue
            text = str(point.get("text") or "").strip()
            raw_ids = point.get("edge_ids")
            if not text or not isinstance(raw_ids, list):
                continue
            ids: list[int] = []
            for raw_id in raw_ids:
                if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
                    continue
                try:
                    edge_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if edge_id not in ids:
                    ids.append(edge_id)
            if ids:
                points.append({"text": text, "edge_ids": ids})
        if points:
            result.append({"title": title, "points": points})
    return result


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
    retry_at = _parse_iso(row.get("next_retry_at"))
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
) -> None:
    now = _utc_now().isoformat()
    content = json.dumps(
        {"sections": sections}, ensure_ascii=False, separators=(",", ":")
    )
    with store.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO anchor_summaries (anchor_id, lang, content, facts_snapshot, "
            "facts_hash, model, prompt_sha256, fact_count, status, last_error, "
            "attempts, next_retry_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ok', '', 0, NULL, ?) "
            "ON CONFLICT(anchor_id, lang) DO UPDATE SET content=excluded.content, "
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
            ),
        )
        connection.commit()


def _record_failure(
    anchor_id: str,
    lang: str,
    existing: dict[str, Any] | None,
    error_code: str,
    db_path: str | None,
) -> int:
    attempts = int(existing["attempts"]) + 1 if existing is not None else 1
    now = _utc_now()
    next_retry = (now + timedelta(seconds=retry_delay(attempts))).isoformat()
    now_iso = now.isoformat()
    with store.connect(db_path) as connection:
        if existing is None:
            connection.execute(
                "INSERT INTO anchor_summaries (anchor_id, lang, content, facts_snapshot, "
                "facts_hash, model, prompt_sha256, fact_count, status, last_error, "
                "attempts, next_retry_at, updated_at) "
                "VALUES (?, ?, NULL, '[]', '', '', '', 0, 'error', ?, ?, ?, ?)",
                (anchor_id, lang, error_code, attempts, next_retry, now_iso),
            )
        else:
            connection.execute(
                "UPDATE anchor_summaries SET status='error', last_error=?, "
                "attempts=?, next_retry_at=?, updated_at=? "
                "WHERE anchor_id=? AND lang=?",
                (error_code, attempts, next_retry, now_iso, anchor_id, lang),
            )
        connection.commit()
    return attempts


def generate_summary(
    anchor_id: str,
    *,
    force: bool = False,
    trigger: str = "access",
    db_path: str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    lang = prompt_loader.current_lang()
    profile = anchors.anchor_profile(anchor_id, max_related=0, db_path=db_path)
    if profile is None:
        _log_refresh(anchor_id, lang, trigger, "skipped", error_code="anchor_not_found")
        return {"ok": False, "error_code": "anchor_not_found"}
    name = str(profile.get("name") or anchor_id)
    facts = [
        fact
        for fact in profile.get("facts") or []
        if int(fact.get("evidence_count") or 0) > 0
    ]
    current_snapshot = facts_snapshot(facts)
    current_hash = facts_hash(current_snapshot)
    model = llm_client.model_identity()
    prompt_sha = _prompt_sha256()
    existing = _load_row(anchor_id, lang, db_path)
    now = _utc_now()
    if not force and existing is not None:
        if _in_backoff(existing, now):
            _log_refresh(
                anchor_id,
                lang,
                trigger,
                "skipped",
                facts_total=len(facts),
                error_code="backoff",
            )
            return {"ok": True, "skipped": "backoff", "mode": "none"}
        if (
            existing["status"] == "ok"
            and existing["content"]
            and existing["facts_hash"] == current_hash
            and existing["model"] == model
            and existing["prompt_sha256"] == prompt_sha
        ):
            _log_refresh(
                anchor_id,
                lang,
                trigger,
                "skipped",
                facts_total=len(facts),
                error_code="fresh",
            )
            return {"ok": True, "skipped": "fresh", "mode": "none"}
    if not facts:
        _write_success(
            anchor_id,
            lang,
            [],
            current_snapshot,
            current_hash,
            model,
            prompt_sha,
            0,
            db_path,
        )
        _log_refresh(
            anchor_id,
            lang,
            trigger,
            "ok",
            mode="full",
            latency_ms=(time.monotonic() - started) * 1000.0,
        )
        return {"ok": True, "mode": "full", "chunks": 0, "llm_calls": 0}
    mode = "full"
    base_sections: list[dict[str, Any]] = []
    delta_items = current_snapshot
    existing_ids: set[int] = set()
    changed_ids: set[int] = set()
    removed_ids: set[int] = set()
    delta_added = len(current_snapshot)
    delta_changed = 0
    delta_removed = 0
    if (
        not force
        and existing is not None
        and existing["status"] == "ok"
        and existing["content"]
        and existing["model"] == model
        and existing["prompt_sha256"] == prompt_sha
    ):
        old_sections = _parse_stored_sections(existing["content"])
        old_snapshot = _parse_stored_snapshot(existing["facts_snapshot"])
        if old_sections is not None and old_snapshot is not None:
            delta = delta_snapshot(old_snapshot, current_snapshot)
            removed_ids = set(int(item) for item in delta["removed_ids"])
            base_sections = prune_sections(old_sections, removed_ids)
            delta_items = [*delta["added"], *delta["changed"]]
            delta_added = len(delta["added"])
            delta_changed = len(delta["changed"])
            delta_removed = len(removed_ids)
            existing_ids = {
                int(edge_id)
                for point in _flatten_sections(base_sections)
                for edge_id in point["edge_ids"]
            }
            changed_ids = {int(item["edge_id"]) for item in delta["changed"]}
            mode = "incremental"
            if not delta_items:
                _write_success(
                    anchor_id,
                    lang,
                    base_sections,
                    current_snapshot,
                    current_hash,
                    model,
                    prompt_sha,
                    len(facts),
                    db_path,
                )
                _log_refresh(
                    anchor_id,
                    lang,
                    trigger,
                    "ok",
                    mode=mode,
                    facts_total=len(facts),
                    delta_added=0,
                    delta_changed=0,
                    delta_removed=delta_removed,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                )
                return {"ok": True, "mode": mode, "chunks": 0, "llm_calls": 0}
    if not llm_client.is_configured():
        _log_refresh(
            anchor_id,
            lang,
            trigger,
            "skipped",
            facts_total=len(facts),
            error_code="llm_unconfigured",
        )
        return {"ok": False, "error_code": "llm_unconfigured"}
    chunks = _chunk_items(delta_items, name)
    working = base_sections
    llm_calls = 0
    for chunk in chunks:
        existing_json = (
            json.dumps(
                {"sections": working},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if mode == "incremental"
            else ""
        )
        removed_text = (
            ",".join(str(item) for item in sorted(removed_ids))
            if mode == "incremental"
            else ""
        )
        rendered = prompt_loader.prompt(
            "anchor_summary",
            anchor_name=name,
            existing_summary=existing_json,
            facts_text=_items_text(chunk, name),
            removed_edge_ids=removed_text,
        )
        raw = llm_client.chat(
            rendered,
            temperature=0.0,
            disable_thinking=True,
            label="Anchor summary failed",
        )
        llm_calls += 1
        error_code = ""
        chunk_ids = {int(item["edge_id"]) for item in chunk}
        chunk_allowed = (
            (existing_ids | chunk_ids) if mode == "incremental" else chunk_ids
        )
        if raw is None:
            error_code = "llm_call_failed"
        else:
            parsed = parse_summary_sections(
                raw, chunk_allowed, required_any_of=chunk_ids
            )
            if not parsed:
                error_code = "invalid_response"
        if error_code:
            attempts = _record_failure(anchor_id, lang, existing, error_code, db_path)
            _log_refresh(
                anchor_id,
                lang,
                trigger,
                "failed",
                mode=mode,
                facts_total=len(facts),
                delta_added=delta_added,
                delta_changed=delta_changed,
                delta_removed=delta_removed,
                chunks=len(chunks),
                llm_calls=llm_calls,
                latency_ms=(time.monotonic() - started) * 1000.0,
                error_code=error_code,
            )
            return {
                "ok": False,
                "error_code": error_code,
                "attempts": attempts,
                "mode": mode,
            }
        if parsed is None:
            return {"ok": False, "error_code": "invalid_response"}
        working_ids = {
            int(edge_id)
            for point in _flatten_sections(working)
            for edge_id in point["edge_ids"]
        }
        working = merge_incremental(
            working,
            parsed,
            chunk_allowed | working_ids,
            changed_ids=changed_ids,
        )
        if mode == "incremental":
            existing_ids |= {
                int(edge_id)
                for point in _flatten_sections(parsed)
                for edge_id in point["edge_ids"]
            }
    _write_success(
        anchor_id,
        lang,
        working,
        current_snapshot,
        current_hash,
        model,
        prompt_sha,
        len(facts),
        db_path,
    )
    latency_ms = (time.monotonic() - started) * 1000.0
    _log_refresh(
        anchor_id,
        lang,
        trigger,
        "ok",
        mode=mode,
        facts_total=len(facts),
        delta_added=delta_added,
        delta_changed=delta_changed,
        delta_removed=delta_removed,
        chunks=len(chunks),
        llm_calls=llm_calls,
        latency_ms=latency_ms,
    )
    return {
        "ok": True,
        "mode": mode,
        "chunks": len(chunks),
        "llm_calls": llm_calls,
        "delta_added": delta_added,
        "delta_changed": delta_changed,
        "delta_removed": delta_removed,
        "latency_ms": round(latency_ms, 1),
    }


def _is_inflight(anchor_id: str, lang: str) -> bool:
    with _STATE_LOCK:
        return (anchor_id, lang) in _INFLIGHT or (anchor_id, lang) in _QUEUED


def summary_view(
    anchor_id: str,
    *,
    facts: list[dict[str, Any]] | None = None,
    lang: str = "",
    db_path: str | None = None,
) -> dict[str, Any] | None:
    resolved_lang = lang or prompt_loader.current_lang()
    row = _load_row(anchor_id, resolved_lang, db_path)
    if row is None:
        return None
    generating = _is_inflight(anchor_id, resolved_lang)
    sections = _parse_stored_sections(row["content"])
    content_ok = sections is not None
    selected = facts if facts is not None else summary_facts(anchor_id, db_path=db_path)
    eligible = [fact for fact in selected if int(fact.get("evidence_count") or 0) > 0]
    snapshot = facts_snapshot(eligible)
    stale = (
        row["status"] != "ok"
        or not content_ok
        or row["facts_hash"] != facts_hash(snapshot)
        or row["model"] != llm_client.model_identity()
        or row["prompt_sha256"] != _prompt_sha256()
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


def _active_anchor_ids(
    entity_ids: Iterable[str], db_path: str | None = None
) -> list[str]:
    ids = sorted({str(item) for item in entity_ids if str(item)})
    if not ids:
        return []
    active: list[str] = []
    with store.connect(db_path) as connection:
        for chunk in anchors._sql_chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                f"SELECT entity_id FROM anchors WHERE status='active' "
                f"AND entity_id IN ({placeholders})",
                chunk,
            ).fetchall()
            active.extend(str(row[0]) for row in rows)
    return sorted(set(active))


def schedule_refresh(
    anchor_ids: Iterable[str],
    *,
    lang: str = "",
    trigger: str = "access",
    force: bool = False,
    db_path: str | None = None,
) -> int:
    loop = _LOOP
    queue = _QUEUE
    if loop is None or queue is None or not loop.is_running():
        return 0
    resolved_lang = lang or prompt_loader.current_lang()
    active = _active_anchor_ids(anchor_ids, db_path)
    enqueued = 0
    for anchor_id in active:
        key = (anchor_id, resolved_lang)
        upgraded = False
        with _STATE_LOCK:
            if key in _QUEUED:
                if force:
                    queued_job = _QUEUE_JOBS.get(key)
                    if queued_job is not None:
                        queued_job["force"] = True
                    else:
                        _FORCE_PENDING.add(key)
                    upgraded = True
                else:
                    _STATS["deduped"] += 1
                    _log_refresh(anchor_id, resolved_lang, trigger, "deduped")
                    continue
            elif key in _INFLIGHT:
                if force:
                    _FORCE_PENDING.add(key)
                    upgraded = True
                else:
                    _STATS["deduped"] += 1
                    _log_refresh(anchor_id, resolved_lang, trigger, "deduped")
                    continue
            else:
                _QUEUED.add(key)
        if upgraded:
            enqueued += 1
            with _STATE_LOCK:
                _STATS["enqueued"] += 1
            continue
        job = {
            "anchor_id": anchor_id,
            "lang": resolved_lang,
            "trigger": trigger,
            "force": force,
            "db_path": db_path,
        }
        try:
            loop.call_soon_threadsafe(_enqueue_job, job, key)
        except RuntimeError:
            with _STATE_LOCK:
                _QUEUED.discard(key)
            continue
        enqueued += 1
        with _STATE_LOCK:
            _STATS["enqueued"] += 1
    return enqueued


def _enqueue_job(job: dict[str, Any], key: tuple[str, str]) -> None:
    queue = _QUEUE
    if queue is None:
        with _STATE_LOCK:
            _QUEUED.discard(key)
            _QUEUE_JOBS.pop(key, None)
        return
    if queue.full():
        with _STATE_LOCK:
            _QUEUED.discard(key)
            _QUEUE_JOBS.pop(key, None)
            _STATS["dropped"] += 1
        _log_refresh(job["anchor_id"], job["lang"], job["trigger"], "queue_full")
        return
    with _STATE_LOCK:
        _QUEUE_JOBS[key] = job
    queue.put_nowait(job)


async def _consume_queue() -> None:
    queue = _QUEUE
    if queue is None:
        return
    semaphore = asyncio.Semaphore(REFRESH_CONCURRENCY)
    tasks: set[asyncio.Task[None]] = set()

    async def run_job(
        job: dict[str, Any], key: tuple[str, str], sem: asyncio.Semaphore
    ) -> None:
        requeue_job: dict[str, Any] | None = None
        try:
            result = await asyncio.to_thread(
                generate_summary,
                job["anchor_id"],
                force=bool(job.get("force")),
                trigger=str(job.get("trigger") or "access"),
                db_path=job.get("db_path"),
            )
            with _STATE_LOCK:
                if result.get("ok"):
                    _STATS["completed"] += 1
                else:
                    _STATS["failed"] += 1
        except Exception as exc:  # noqa: BLE001 - worker must survive one bad job
            with _STATE_LOCK:
                _STATS["failed"] += 1
            logger.warning(f"[anchor_summary] worker job failed: {exc}")
        finally:
            requeue = False
            with _STATE_LOCK:
                _INFLIGHT.discard(key)
                if key in _FORCE_PENDING:
                    _FORCE_PENDING.discard(key)
                    if _LOOP is not None and key not in _QUEUED:
                        _QUEUED.add(key)
                        requeue = True
            sem.release()
            if requeue:
                requeue_job = {**job, "force": True}
                _enqueue_job(requeue_job, key)

    try:
        while True:
            job = await queue.get()
            key = (str(job["anchor_id"]), str(job["lang"]))
            with _STATE_LOCK:
                _QUEUED.discard(key)
                _QUEUE_JOBS.pop(key, None)
            await semaphore.acquire()
            try:
                with _STATE_LOCK:
                    if key in _INFLIGHT:
                        semaphore.release()
                        _STATS["deduped"] += 1
                        _log_refresh(
                            key[0], key[1], str(job.get("trigger") or ""), "deduped"
                        )
                        continue
                    _INFLIGHT.add(key)
                task = asyncio.create_task(run_job(job, key, semaphore))
            except BaseException:
                with _STATE_LOCK:
                    _INFLIGHT.discard(key)
                semaphore.release()
                raise
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _worker_main() -> None:
    global _LOOP, _QUEUE, _WORKER_TASK
    restarts = 0
    try:
        while True:
            try:
                await _consume_queue()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - restart once then give up
                restarts += 1
                logger.warning(f"[anchor_summary] worker crashed ({restarts}): {exc}")
                if restarts > 1:
                    return
                await asyncio.sleep(1.0)
    finally:
        with _STATE_LOCK:
            if _WORKER_TASK is asyncio.current_task():
                _LOOP = None
                _QUEUE = None
                _WORKER_TASK = None
                _QUEUED.clear()
                _QUEUE_JOBS.clear()


def start_refresh_worker() -> None:
    global _LOOP, _QUEUE, _WORKER_TASK
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _LOOP = loop
    if _WORKER_TASK is not None and not _WORKER_TASK.done():
        if _QUEUE is None:
            _QUEUE = asyncio.Queue(maxsize=REFRESH_QUEUE_MAX)
        return
    _QUEUE = asyncio.Queue(maxsize=REFRESH_QUEUE_MAX)
    _WORKER_TASK = loop.create_task(_worker_main())


def stop_refresh_worker() -> None:
    global _LOOP, _QUEUE, _WORKER_TASK
    task = _WORKER_TASK
    _WORKER_TASK = None
    _LOOP = None
    _QUEUE = None
    if task is not None and not task.done():
        task.cancel()
    with _STATE_LOCK:
        _QUEUED.clear()
        _INFLIGHT.clear()
        _FORCE_PENDING.clear()
        _QUEUE_JOBS.clear()


def on_anchor_facts_changed(
    entity_ids: Iterable[str], *, db_path: str | None = None
) -> None:
    loop = _LOOP
    if loop is None or not loop.is_running():
        return
    ids = [str(item) for item in entity_ids if str(item)]
    if not ids:
        return
    try:
        schedule_refresh(ids, trigger="write", db_path=db_path)
    except Exception as exc:  # noqa: BLE001 - write hooks must never fail the caller
        logger.warning(f"[anchor_summary] write trigger failed: {exc}")


def refresh_status_snapshot() -> dict[str, Any]:
    with _STATE_LOCK:
        stats = dict(_STATS)
        inflight = sorted({key[0] for key in _INFLIGHT})
        queued = len(_QUEUED)
    queue = _QUEUE
    return {
        "queue": {
            "size": queue.qsize() if queue is not None else queued,
            "max": REFRESH_QUEUE_MAX,
            "dropped": stats["dropped"],
            "enqueued": stats["enqueued"],
            "completed": stats["completed"],
            "failed": stats["failed"],
            "deduped": stats["deduped"],
        },
        "inflight": inflight,
    }


def db_summary_stats(db_path: str | None = None) -> dict[str, Any]:
    lang = prompt_loader.current_lang()
    model = llm_client.model_identity()
    prompt_sha = _prompt_sha256()
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT anchor_id, lang, content, facts_hash, model, prompt_sha256, "
            "status, updated_at FROM anchor_summaries"
        ).fetchall()
        active_ids = [
            str(row[0])
            for row in connection.execute(
                "SELECT entity_id FROM anchors WHERE status='active'"
            ).fetchall()
        ]
    by_key = {
        (str(row[0]), str(row[1])): {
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
    for anchor_id in sorted(set(active_ids)):
        facts = summary_facts(anchor_id, db_path=db_path)
        if not facts:
            continue
        snapshot_hash = facts_hash(facts_snapshot(facts))
        row = by_key.get((anchor_id, lang))
        if row is None:
            missing += 1
            stale += 1
            continue
        if row["status"] == "error":
            error += 1
            stale += 1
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
        updated = row["updated_at"]
        if updated and (oldest is None or updated < oldest):
            oldest = updated
    return {
        "rows": len(rows),
        "ok": ok,
        "error": error,
        "stale": stale,
        "missing": missing,
        "oldest_stale_updated_at": oldest,
    }
