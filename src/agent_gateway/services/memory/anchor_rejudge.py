"""Shared anchor-worthy rejudge core and bounded automatic maintenance."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import anchor_validation, anchors, facts, store

logger = setup_logging("server")

REJUDGE_MAX_BATCH_SIZE = 40
REJUDGE_MAX_CONCURRENCY = 2
AUTO_REJUDGE_MAX_EDGES = 80
AUTO_REJUDGE_BATCH_SIZE = 40
AUTO_REJUDGE_CONCURRENCY = 2
AUTO_REJUDGE_BASE_BACKOFF_SECONDS = 3600.0
AUTO_REJUDGE_MAX_BACKOFF_SECONDS = 24 * 3600.0
AUTO_REJUDGE_BACKOFF_EXPONENT_CAP = 16
RETRY_ATTEMPTS_KEY = "anchor_rejudge_attempts"
RETRY_NEXT_AT_KEY = "anchor_rejudge_next_at"


def meta_dict(raw: Any) -> dict[str, Any]:
    try:
        loaded = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def evidence_ids(raw: Any) -> list[str]:
    meta = meta_dict(raw)
    items = meta.get("evidence")
    return [str(item) for item in items if str(item)] if isinstance(items, list) else []


def _retry_attempts(meta: dict[str, Any]) -> int:
    try:
        value = int(meta.get(RETRY_ATTEMPTS_KEY, 0))
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def retry_delay(attempts: int) -> float:
    exponent = min(max(0, int(attempts) - 1), AUTO_REJUDGE_BACKOFF_EXPONENT_CAP)
    delay = AUTO_REJUDGE_BASE_BACKOFF_SECONDS * (2**exponent)
    return min(delay, AUTO_REJUDGE_MAX_BACKOFF_SECONDS)


def load_source_texts(
    connection: sqlite3.Connection, rows: list[dict[str, Any]]
) -> None:
    evidence = sorted({eid for row in rows for eid in row.get("evidence_ids") or []})
    nodes: dict[str, str] = {}
    for start in range(0, len(evidence), 500):
        chunk = evidence[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for node_id, title, raw_meta in connection.execute(
            "SELECT node_id, title, metadata FROM memory_nodes "
            f"WHERE node_id IN ({placeholders})",
            chunk,
        ).fetchall():
            text = anchor_validation.node_source_text(
                {"title": title, "metadata": meta_dict(raw_meta)}
            )
            if text:
                nodes[str(node_id)] = text
    for row in rows:
        row_ids = [str(eid) for eid in row.get("evidence_ids") or []]
        if not row_ids:
            row["source_text"] = ""
            continue
        parts: list[str] = []
        for eid in row_ids:
            text = nodes.get(eid, "")
            if not text:
                parts = []
                break
            parts.append(f"[{eid}]\n{text}")
        row["source_text"] = "\n\n".join(parts)


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _row_dict(row: Any) -> dict[str, Any]:
    return {
        "edge_id": int(row[0]),
        "subject": str(row[1] or ""),
        "predicate": str(row[2] or ""),
        "object": str(row[3] or ""),
        "category": str(row[4] or ""),
        "slot": str(row[5] or ""),
        "classified": bool(meta_dict(row[6]).get("fact_classified")),
        "evidence_ids": evidence_ids(row[6]),
        "anchor_worthy": row[7],
        "anchor_reason": str(row[8] or ""),
        "functional": row[9],
    }


def fact_rows(
    connection: sqlite3.Connection,
    anchor: str = "",
    *,
    active_only: bool = True,
    worthy_only: bool = False,
) -> list[dict[str, Any]]:
    cols = _columns(connection, "memory_edges")
    has_v6 = {"category", "slot", "polarity", "confidence"} <= cols
    has_v7 = {"anchor_worthy", "anchor_reason", "functional"} <= cols
    category_expr = "me.category" if has_v6 else "'other'"
    slot_expr = "me.slot" if has_v6 else "''"
    worthy_expr = "me.anchor_worthy" if has_v7 else "NULL"
    reason_expr = "me.anchor_reason" if has_v7 else "''"
    functional_expr = "me.functional" if has_v7 else "NULL"
    where = ["me.type='fact'"]
    if active_only:
        where.append("me.valid_to IS NULL")
    if worthy_only:
        if not has_v7:
            return []
        where.append("me.anchor_worthy=1")
    params: list[object] = []
    if anchor:
        entity_id = anchors.canonical_entity_id(anchor)
        where.append("me.from_id=?")
        params.append(entity_id)
    rows = connection.execute(
        "SELECT me.edge_id, COALESCE(fe.name, me.from_id), me.predicate, "
        f"COALESCE(te.name, me.to_id), {category_expr}, {slot_expr}, me.metadata, "
        f"{worthy_expr}, {reason_expr}, {functional_expr} "
        "FROM memory_edges me "
        "LEFT JOIN entities fe ON fe.entity_id=me.from_id "
        "LEFT JOIN entities te ON te.entity_id=me.to_id "
        f"WHERE {' AND '.join(where)} ORDER BY me.edge_id",
        params,
    ).fetchall()
    return [_row_dict(row) for row in rows]


def pending_fact_rows(
    connection: sqlite3.Connection,
    *,
    now: float,
    limit: int,
    scope_filter: Any = None,
) -> list[dict[str, Any]]:
    cols = _columns(connection, "memory_edges")
    has_v6 = {"category", "slot", "polarity", "confidence"} <= cols
    has_v7 = {"anchor_worthy", "anchor_reason", "functional"} <= cols
    if not has_v7:
        return []
    category_expr = "me.category" if has_v6 else "'other'"
    slot_expr = "me.slot" if has_v6 else "''"
    attempts_expr = (
        "CASE WHEN json_valid(me.metadata) THEN COALESCE("
        f"CAST(json_extract(me.metadata, '$.{RETRY_ATTEMPTS_KEY}') AS INTEGER), 0"
        ") ELSE 0 END"
    )
    next_at_expr = (
        "CASE WHEN json_valid(me.metadata) THEN COALESCE("
        f"CAST(json_extract(me.metadata, '$.{RETRY_NEXT_AT_KEY}') AS REAL), 0"
        ") ELSE 0 END"
    )
    scope_sql = ""
    scope_params: list[Any] = []
    if scope_filter is not None:
        from agent_gateway.core.scope import legacy_unscoped_visible

        scopes = list(scope_filter.readable_scope_ids)
        placeholders = ",".join("?" for _ in scopes)
        legacy_tail = " OR me.scope_id=''" if legacy_unscoped_visible() else ""
        scope_sql = f"AND (me.scope_id IN ({placeholders}){legacy_tail}) "
        scope_params = [*scopes]
    rows = connection.execute(
        "SELECT me.edge_id, COALESCE(fe.name, me.from_id), me.predicate, "
        f"COALESCE(te.name, me.to_id), {category_expr}, {slot_expr}, me.metadata, "
        "me.anchor_worthy, me.anchor_reason, me.functional "
        "FROM memory_edges me "
        "LEFT JOIN entities fe ON fe.entity_id=me.from_id "
        "LEFT JOIN entities te ON te.entity_id=me.to_id "
        "WHERE me.type='fact' AND me.valid_to IS NULL "
        f"AND me.anchor_worthy IS NULL AND ({next_at_expr} <= ?) {scope_sql}"
        f"ORDER BY {attempts_expr} ASC, {next_at_expr} ASC, me.edge_id ASC LIMIT ?",
        (float(now), *scope_params, max(1, int(limit))),
    ).fetchall()
    return [_row_dict(row) for row in rows]


def facts_text(rows: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"{row['edge_id']} | {row['subject']} | {row['predicate']} | {row['object']}"
        for row in rows
    )


async def classify_batch(
    batch: list[dict[str, Any]],
    semaphore: asyncio.Semaphore,
) -> tuple[dict[int, dict[str, Any]], bool]:
    prompt = prompt_loader.prompt(
        "fact_classify",
        facts_text=facts_text(batch),
        schema=facts.schema_text(prompt_loader.current_lang()),
    )
    async with semaphore:
        try:
            raw = await llm_client.achat(
                prompt,
                temperature=0.0,
                disable_thinking=True,
                retry=llm_client.BACKGROUND_RETRY,
                label="Fact classification failed",
            )
        except Exception:  # noqa: BLE001 - one failed batch must not stop rejudge
            return {}, False
    parsed = llm_client.parse_json(str(raw or ""))
    if not isinstance(parsed, dict):
        return {}, False
    parsed_facts = parsed.get("facts")
    if not isinstance(parsed_facts, list):
        return {}, False
    allowed = {row["edge_id"] for row in batch}
    result: dict[int, dict[str, Any]] = {}
    for item in parsed_facts:
        if not isinstance(item, dict):
            continue
        try:
            edge_id = int(str(item.get("id")).strip())
        except (TypeError, ValueError):
            continue
        if edge_id not in allowed:
            continue
        result[edge_id] = facts.fact_columns(item)
    candidates: list[dict[str, Any]] = []
    for row in batch:
        columns = result.get(row["edge_id"])
        if not columns or columns.get("anchor_worthy") != 1:
            continue
        source_text = str(row.get("source_text") or "").strip()
        if not source_text:
            cleared = dict(columns)
            cleared["anchor_worthy"] = None
            cleared["anchor_reason"] = ""
            cleared["_anchor_override"] = True
            result[row["edge_id"]] = cleared
            continue
        candidates.append(
            anchor_validation.validation_item(
                str(row["edge_id"]),
                row,
                reason=columns.get("anchor_reason", ""),
                source_text=source_text,
            )
        )
    if candidates:
        verdicts = await anchor_validation.validate_async(
            candidates,
            semaphore=semaphore,
            retry=llm_client.BACKGROUND_RETRY,
        )
        for row in batch:
            edge_id = row["edge_id"]
            columns = result.get(edge_id)
            if not columns or columns.get("anchor_worthy") != 1:
                continue
            verdict = None if verdicts is None else verdicts.get(str(edge_id))
            result[edge_id] = {
                **anchor_validation.apply_columns(row, columns, verdict),
                "_anchor_override": True,
            }
    return result, True


async def classify_rows(
    rows: list[dict[str, Any]],
    *,
    batch_size: int = REJUDGE_MAX_BATCH_SIZE,
    concurrency: int = 1,
) -> list[tuple[list[dict[str, Any]], dict[int, dict[str, Any]], bool]]:
    if not rows:
        return []
    size = max(1, int(batch_size))
    batches = [rows[index : index + size] for index in range(0, len(rows), size)]
    semaphore = asyncio.Semaphore(
        max(1, min(REJUDGE_MAX_CONCURRENCY, int(concurrency)))
    )

    async def _run() -> list[tuple[dict[int, dict[str, Any]], bool]]:
        return await asyncio.gather(
            *(classify_batch(batch, semaphore) for batch in batches)
        )

    outcomes = await _run()
    return [(batch, updates, ok) for batch, (updates, ok) in zip(batches, outcomes)]


def apply_classifications(
    connection: sqlite3.Connection,
    updates: dict[int, dict[str, Any]],
    *,
    anchor_only: bool = False,
    track_anchor_retry: bool = False,
    now: float | None = None,
    commit: bool = True,
) -> int:
    applied = 0
    for edge_id, columns in updates.items():
        row = connection.execute(
            "SELECT metadata, category, slot, polarity, confidence, "
            "anchor_worthy, anchor_reason, functional FROM memory_edges "
            "WHERE edge_id=?",
            (edge_id,),
        ).fetchone()
        if row is None:
            continue
        meta = meta_dict(row[0])
        old_attempts = _retry_attempts(meta)
        override = bool(columns.get("_anchor_override"))
        worthy = (
            columns.get("anchor_worthy")
            if override or columns.get("anchor_worthy") is not None
            else row[5]
        )
        reason = (
            columns.get("anchor_reason")
            if override
            else (columns.get("anchor_reason") or str(row[6] or ""))
        )
        functional = (
            columns.get("functional")
            if columns.get("functional") is not None
            else row[7]
        )
        if anchor_only:
            category, slot, polarity, confidence = row[1], row[2], row[3], row[4]
            if worthy is not None:
                meta["anchor_judged"] = True
                meta["anchor_worthy"] = bool(worthy)
            elif override:
                meta["anchor_judged"] = False
                meta.pop("anchor_worthy", None)
        else:
            category = columns["category"]
            slot = columns["slot"]
            polarity = columns["polarity"]
            confidence = columns["confidence"]
            meta["fact_classified"] = True
            meta["category"] = category
            meta["slot"] = slot
            if polarity:
                meta["polarity"] = polarity
            if confidence is not None:
                meta["confidence"] = confidence
            if worthy is not None:
                meta["anchor_worthy"] = bool(worthy)
        if worthy is not None:
            meta["anchor_worthy"] = bool(worthy)
        elif override:
            meta.pop("anchor_worthy", None)
        if reason:
            meta["anchor_reason"] = reason
        elif override:
            meta.pop("anchor_reason", None)
        if functional is not None:
            meta["functional"] = bool(functional)
        if track_anchor_retry:
            if worthy is not None:
                meta.pop(RETRY_ATTEMPTS_KEY, None)
                meta.pop(RETRY_NEXT_AT_KEY, None)
            else:
                attempts = old_attempts + 1
                stamp = time.time() if now is None else float(now)
                meta[RETRY_ATTEMPTS_KEY] = attempts
                meta[RETRY_NEXT_AT_KEY] = stamp + retry_delay(attempts)
        cursor = connection.execute(
            "UPDATE memory_edges SET category=?, slot=?, polarity=?, confidence=?, "
            "anchor_worthy=?, anchor_reason=?, functional=?, metadata=? "
            "WHERE edge_id=?",
            (
                category,
                slot,
                polarity,
                confidence,
                worthy,
                reason,
                functional,
                json.dumps(meta, ensure_ascii=False),
                edge_id,
            ),
        )
        applied += int(cursor.rowcount or 0)
    if commit:
        connection.commit()
    return applied


def _auto_summary() -> dict[str, int]:
    return {
        "examined": 0,
        "judged": 0,
        "true": 0,
        "false": 0,
        "unknown": 0,
        "failed": 0,
        "llm_calls": 0,
    }


def _load_pending(
    db_path: str | None,
    now: float,
    limit: int,
    scope_filter: Any = None,
) -> list[dict[str, Any]]:
    with store.connect(db_path) as connection:
        rows = pending_fact_rows(
            connection, now=now, limit=limit, scope_filter=scope_filter
        )
        if rows:
            load_source_texts(connection, rows)
        return rows


def apply_rejudge_outcomes(
    connection: sqlite3.Connection,
    outcomes: list[tuple[list[dict[str, Any]], dict[int, dict[str, Any]], bool]],
    *,
    now: float,
    track_anchor_retry: bool = True,
    commit: bool = True,
) -> dict[str, int]:
    stats: dict[str, int] = {
        "judged": 0,
        "true": 0,
        "false": 0,
        "unknown": 0,
        "failed": 0,
    }
    for batch, updates, ok in outcomes:
        batch_ids = {row["edge_id"] for row in batch}
        clear: dict[int, dict[str, Any]] = {
            edge_id: {
                "anchor_worthy": None,
                "anchor_reason": "",
                "_anchor_override": True,
            }
            for edge_id in batch_ids
        }
        applied: dict[int, dict[str, Any]]
        if not ok:
            stats["failed"] += len(batch)
            stats["unknown"] += len(batch)
            applied = clear
        else:
            valid = {key: value for key, value in updates.items() if key in batch_ids}
            judged = {
                edge_id: columns
                for edge_id, columns in valid.items()
                if columns.get("anchor_worthy") is not None
            }
            stats["unknown"] += len(batch) - len(judged)
            stats["judged"] += len(judged)
            stats["true"] += sum(
                1 for columns in judged.values() if columns["anchor_worthy"] == 1
            )
            stats["false"] += sum(
                1 for columns in judged.values() if columns["anchor_worthy"] == 0
            )
            applied = {
                edge_id: {**columns, "_anchor_override": True}
                for edge_id, columns in valid.items()
            }
            for edge_id in batch_ids - set(valid):
                applied[edge_id] = clear[edge_id]
        apply_classifications(
            connection,
            applied,
            anchor_only=True,
            track_anchor_retry=track_anchor_retry,
            now=now,
            commit=False,
        )
    if commit:
        connection.commit()
    return stats


def _apply_auto_outcomes(
    db_path: str | None,
    outcomes: list[tuple[list[dict[str, Any]], dict[int, dict[str, Any]], bool]],
    *,
    now: float,
    summary: dict[str, Any],
) -> None:
    affected_edge_ids: set[int] = set()
    for batch, updates, ok in outcomes:
        if ok:
            affected_edge_ids.update(int(key) for key in updates)
        else:
            affected_edge_ids.update(int(row["edge_id"]) for row in batch)
    anchor_ids: set[str] = set()
    with store.connect(db_path) as connection:
        if affected_edge_ids:
            ids = sorted(affected_edge_ids)
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                anchor_ids.update(
                    str(row[0])
                    for row in connection.execute(
                        "SELECT DISTINCT from_id FROM memory_edges "
                        f"WHERE edge_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
        stats = apply_rejudge_outcomes(
            connection, outcomes, now=now, track_anchor_retry=True, commit=False
        )
        connection.commit()
    if anchor_ids:
        try:
            from agent_gateway.services.memory import anchor_summary_refresh

            runtime = anchor_summary_refresh.current_refresh_runtime()
            if runtime is not None:
                runtime.notify_changed(anchor_ids, db_path=db_path)
        except Exception as e:  # noqa: BLE001 - summary trigger is best-effort
            logger.warning(f"[anchor_summary] rejudge trigger failed: {e}")
    for key, value in stats.items():
        summary[key] += value


async def run_auto_rejudge(
    *,
    db_path: str | None = None,
    now: float | None = None,
    limit: int = AUTO_REJUDGE_MAX_EDGES,
    batch_size: int = AUTO_REJUDGE_BATCH_SIZE,
    concurrency: int = AUTO_REJUDGE_CONCURRENCY,
    scope_filter: Any = None,
) -> dict[str, Any]:
    summary = _auto_summary()
    if not llm_client.is_configured():
        return {"skipped": "llm_unavailable", **summary}
    if scope_filter is None:
        from agent_gateway.core.scope import current_scope_filter

        scope_filter = current_scope_filter()
    now_ts = time.time() if now is None else float(now)
    bounded_limit = max(1, min(int(limit), AUTO_REJUDGE_MAX_EDGES))
    bounded_batch = max(1, min(int(batch_size), AUTO_REJUDGE_BATCH_SIZE))
    bounded_concurrency = max(1, min(int(concurrency), AUTO_REJUDGE_CONCURRENCY))
    rows = await asyncio.to_thread(
        _load_pending, db_path, now_ts, bounded_limit, scope_filter
    )
    summary["examined"] = len(rows)
    if not rows:
        return summary
    try:
        outcomes = await classify_rows(
            rows,
            batch_size=bounded_batch,
            concurrency=bounded_concurrency,
        )
    except Exception:  # noqa: BLE001 - unexpected failure still backs off
        outcomes = [
            (rows[index : index + bounded_batch], {}, False)
            for index in range(0, len(rows), bounded_batch)
        ]
    summary["llm_calls"] = len(outcomes)
    await asyncio.to_thread(
        _apply_auto_outcomes, db_path, outcomes, now=now_ts, summary=summary
    )
    return summary
