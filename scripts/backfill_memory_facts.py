#!/usr/bin/env python3
"""Backfill fact classification, historical extraction and entity merges."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from agent_gateway.core import prompt_loader
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import (
    anchor_validation,
    anchors,
    entities,
    entity_merge,
    facts,
    store,
)

CLASSIFY_TIMEOUT = 60.0


def _summary(dry_run: bool) -> dict:
    return {
        "dry_run": dry_run,
        "backup": None,
        "reclassify": {
            "examined": 0,
            "classified": 0,
            "skipped": 0,
            "failed": 0,
            "llm_calls": 0,
            "remaining": 0,
        },
        "extract": {
            "eligible": 0,
            "processed": 0,
            "skipped": 0,
            "failed": 0,
            "limit_reached": False,
            "remaining": 0,
        },
        "entity_merges": {"examined": 0, "merged": 0, "candidates": 0, "skipped": 0},
        "rollback": {
            "examined": 0,
            "suspicious": 0,
            "rolled_back": 0,
            "skipped": 0,
            "items": [],
        },
        "rejudge_anchors": {
            "examined": 0,
            "judged": 0,
            "true": 0,
            "false": 0,
            "unknown": 0,
            "failed": 0,
            "remaining": 0,
            "truncated": False,
            "cursor": "",
            "next_cursor": "",
        },
        "facts": {"inserted": 0, "updated": 0, "duplicate": 0},
    }


def _backup(db_path: str) -> str:
    source = Path(db_path)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = source.with_name(f"{source.stem}.pre-fact-backfill-{stamp}.sqlite")
    suffix = 1
    while target.exists():
        target = source.with_name(
            f"{source.stem}.pre-fact-backfill-{stamp}-{suffix}.sqlite"
        )
        suffix += 1
    connection = sqlite3.connect(str(source), timeout=5.0)
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    finally:
        connection.close()
    return str(target)


def _columns(connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _evidence_ids(raw) -> list[str]:
    meta = _meta_dict(raw)
    items = meta.get("evidence")
    return [str(item) for item in items if str(item)] if isinstance(items, list) else []


def _load_source_texts(connection, rows: list[dict]) -> None:
    evidence_ids = sorted(
        {eid for row in rows for eid in row.get("evidence_ids") or []}
    )
    nodes: dict[str, str] = {}
    for start in range(0, len(evidence_ids), 500):
        chunk = evidence_ids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for node_id, title, raw_meta in connection.execute(
            "SELECT node_id, title, metadata FROM memory_nodes "
            f"WHERE node_id IN ({placeholders})",
            chunk,
        ).fetchall():
            text = anchor_validation.node_source_text(
                {"title": title, "metadata": _meta_dict(raw_meta)}
            )
            if text:
                nodes[str(node_id)] = text
    for row in rows:
        evidence = [str(eid) for eid in row.get("evidence_ids") or []]
        if not evidence:
            row["source_text"] = ""
            continue
        parts = []
        for eid in evidence:
            text = nodes.get(eid, "")
            if not text:
                parts = []
                break
            parts.append(f"[{eid}]\n{text}")
        row["source_text"] = "\n\n".join(parts)


def _fact_rows(
    connection,
    anchor: str,
    *,
    active_only: bool = True,
    worthy_only: bool = False,
) -> list[dict]:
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
    params: list = []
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
    return [
        {
            "edge_id": int(row[0]),
            "subject": str(row[1] or ""),
            "predicate": str(row[2] or ""),
            "object": str(row[3] or ""),
            "category": str(row[4] or ""),
            "slot": str(row[5] or ""),
            "classified": bool(_meta_dict(row[6]).get("fact_classified")),
            "evidence_ids": _evidence_ids(row[6]),
            "anchor_worthy": row[7],
            "anchor_reason": str(row[8] or ""),
            "functional": row[9],
        }
        for row in rows
    ]


def _page_rows(
    rows: list[dict], *, cursor: str | int = "", offset: int = 0, limit: int = 0
) -> tuple[list[dict], int, str]:
    filtered = rows
    if str(cursor or "").strip():
        try:
            cursor_id = int(str(cursor).strip())
        except ValueError:
            cursor_id = 0
        filtered = [row for row in rows if row["edge_id"] > cursor_id]
    if int(offset or 0) > 0:
        filtered = filtered[int(offset) :]
    selected = filtered[:limit] if limit > 0 else filtered
    remaining = max(0, len(filtered) - len(selected))
    next_cursor = str(selected[-1]["edge_id"]) if remaining > 0 and selected else ""
    return selected, remaining, next_cursor


def _meta_dict(raw) -> dict:
    try:
        loaded = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _eligible_facts(rows: list[dict], *, force: bool) -> tuple[list[dict], int]:
    eligible = []
    skipped = 0
    for row in rows:
        if not force and (
            row.get("classified")
            or row.get("category") not in ("", "other")
            or row.get("slot") != ""
        ):
            skipped += 1
            continue
        eligible.append(row)
    return eligible, skipped


def _facts_text(rows: list[dict]) -> str:
    return "\n".join(
        f"{row['edge_id']} | {row['subject']} | {row['predicate']} | {row['object']}"
        for row in rows
    )


async def _classify_batch(
    batch: list[dict], semaphore: asyncio.Semaphore
) -> tuple[dict[int, dict], bool]:
    from agent_gateway.services.memory import facts as fact_rules

    prompt = prompt_loader.prompt(
        "fact_classify",
        facts_text=_facts_text(batch),
        schema=fact_rules.schema_text(prompt_loader.current_lang()),
    )
    async with semaphore:
        try:
            raw = await llm_client.achat(
                prompt,
                temperature=0.0,
                timeout=CLASSIFY_TIMEOUT,
                disable_thinking=True,
                label="Fact classification failed",
            )
        except Exception:  # noqa: BLE001 - one failed batch must not stop backfill
            return {}, False
    parsed = llm_client.parse_json(str(raw or ""))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("facts"), list):
        return {}, False
    allowed = {row["edge_id"] for row in batch}
    result: dict[int, dict] = {}
    for item in parsed["facts"]:
        if not isinstance(item, dict):
            continue
        try:
            edge_id = int(str(item.get("id")).strip())
        except (TypeError, ValueError):
            continue
        if edge_id not in allowed:
            continue
        result[edge_id] = facts.fact_columns(item)
    candidates = []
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
            candidates, semaphore=semaphore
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


def _apply_classifications(
    connection, updates: dict[int, dict], *, anchor_only: bool = False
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
        meta = _meta_dict(row[0])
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
    connection.commit()
    return applied


def _run_reclassify(
    connection,
    summary: dict,
    *,
    dry_run: bool,
    anchor: str,
    limit: int,
    classify_batch: int,
    concurrency: int,
    force: bool,
    cursor: str = "",
    offset: int = 0,
) -> None:
    result = summary["reclassify"]
    rows = _fact_rows(connection, anchor)
    all_eligible, skipped = _eligible_facts(rows, force=force)
    eligible, remaining, next_cursor = _page_rows(
        all_eligible, cursor=cursor, offset=offset, limit=limit
    )
    result["skipped"] += skipped
    result["examined"] = len(eligible)
    result["remaining"] = remaining
    result["truncated"] = remaining > 0
    result["cursor"] = str(cursor or "")
    result["next_cursor"] = next_cursor
    if dry_run or not eligible:
        return
    _load_source_texts(connection, eligible)
    size = max(1, int(classify_batch))
    batches = [
        eligible[index : index + size] for index in range(0, len(eligible), size)
    ]

    async def _all():
        semaphore = asyncio.Semaphore(max(1, min(2, int(concurrency))))
        return await asyncio.gather(
            *(_classify_batch(batch, semaphore) for batch in batches)
        )

    outcomes = asyncio.run(_all())
    result["llm_calls"] = len(batches)
    for batch, (updates, ok) in zip(batches, outcomes):
        if not ok:
            result["failed"] += len(batch)
            continue
        result["classified"] += _apply_classifications(
            connection,
            {k: v for k, v in updates.items() if k in {r["edge_id"] for r in batch}},
        )
        result["failed"] += max(0, len(batch) - len(updates))


def _run_rejudge_anchors(
    connection,
    summary: dict,
    *,
    dry_run: bool,
    anchor: str,
    limit: int,
    classify_batch: int,
    concurrency: int,
    cursor: str = "",
    offset: int = 0,
    active_only: bool = False,
    worthy_only: bool = False,
) -> None:
    result = summary["rejudge_anchors"]
    rows = _fact_rows(
        connection, anchor, active_only=active_only, worthy_only=worthy_only
    )
    selected, remaining, next_cursor = _page_rows(
        rows, cursor=cursor, offset=offset, limit=limit
    )
    result["examined"] = len(selected)
    result["remaining"] = remaining
    result["truncated"] = remaining > 0
    result["cursor"] = str(cursor or "")
    result["next_cursor"] = next_cursor
    if dry_run or not selected:
        return
    _load_source_texts(connection, selected)
    size = max(1, int(classify_batch))
    batches = [
        selected[index : index + size] for index in range(0, len(selected), size)
    ]

    async def _all():
        semaphore = asyncio.Semaphore(max(1, min(2, int(concurrency))))
        return await asyncio.gather(
            *(_classify_batch(batch, semaphore) for batch in batches)
        )

    outcomes = asyncio.run(_all())
    result["llm_calls"] = len(batches)
    for batch, (updates, ok) in zip(batches, outcomes):
        batch_ids = {r["edge_id"] for r in batch}
        clear = {
            edge_id: {
                "anchor_worthy": None,
                "anchor_reason": "",
                "_anchor_override": True,
            }
            for edge_id in batch_ids
        }
        if not ok:
            result["failed"] += len(batch)
            result["unknown"] += len(batch)
            _apply_classifications(connection, clear, anchor_only=True)
            continue
        valid = {k: v for k, v in updates.items() if k in batch_ids}
        judged = {
            edge_id: columns
            for edge_id, columns in valid.items()
            if columns.get("anchor_worthy") is not None
        }
        result["unknown"] += len(batch) - len(judged)
        result["true"] += sum(
            1 for columns in judged.values() if columns["anchor_worthy"] == 1
        )
        result["false"] += sum(
            1 for columns in judged.values() if columns["anchor_worthy"] == 0
        )
        applied = {
            edge_id: {**columns, "_anchor_override": True}
            for edge_id, columns in valid.items()
        }
        for edge_id in batch_ids - set(valid):
            applied[edge_id] = clear[edge_id]
        _apply_classifications(connection, applied, anchor_only=True)
        result["judged"] += len(judged)


def _extract_targets(connection, *, force: bool) -> list[tuple[str, str]]:
    rows = connection.execute(
        "SELECT node_id, CASE WHEN json_valid(metadata) "
        "THEN json_extract(metadata, '$.fact') ELSE '' END FROM memory_nodes "
        "WHERE status='active' ORDER BY created_at, node_id"
    ).fetchall()
    covered: set[str] = set()
    if not force:
        for (raw,) in connection.execute(
            "SELECT metadata FROM memory_edges WHERE type='fact' AND valid_to IS NULL"
        ).fetchall():
            try:
                meta = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                meta = {}
            items = meta.get("evidence") if isinstance(meta, dict) else None
            if isinstance(items, list):
                covered.update(str(item) for item in items)
    targets = []
    for node_id, fact_text in rows:
        text = str(fact_text or "").strip()
        if not text:
            continue
        if not force and str(node_id) in covered:
            continue
        targets.append((str(node_id), text))
    return targets


def _run_extract(
    summary: dict,
    db_path: str,
    *,
    dry_run: bool,
    limit: int,
    batch: int,
    concurrency: int,
    force: bool,
) -> None:
    result = summary["extract"]
    with store.readonly_connect(db_path) as connection:
        targets = _extract_targets(connection, force=force)
    result["eligible"] = len(targets)
    selected = targets[:limit] if limit > 0 else targets
    result["remaining"] = max(0, len(targets) - len(selected))
    result["limit_reached"] = bool(limit > 0 and len(targets) > len(selected))
    if dry_run or not targets:
        return
    size = max(1, int(batch))
    chunks = [selected[start : start + size] for start in range(0, len(selected), size)]

    async def _run_all():
        semaphore = asyncio.Semaphore(max(1, min(4, int(concurrency))))

        async def _one(chunk):
            memories = [{"id": node_id, "text": text} for node_id, text in chunk]
            async with semaphore:
                try:
                    parsed = await entities.extract_batch(memories)
                except Exception:  # noqa: BLE001 - extraction failure is counted
                    return chunk, None
            return chunk, parsed or None

        tasks = [asyncio.create_task(_one(chunk)) for chunk in chunks]
        for future in asyncio.as_completed(tasks):
            chunk, parsed = await future
            if not parsed:
                result["failed"] += len(chunk)
                continue
            entities.store_batch(parsed, db_path=db_path)
            counts = await asyncio.to_thread(
                entities.store_facts, parsed, db_path=db_path
            )
            for key in ("inserted", "updated", "duplicate"):
                summary["facts"][key] += int(counts.get(key, 0))
            result["processed"] += len(chunk)

    asyncio.run(_run_all())
    result["remaining"] = max(0, result["eligible"] - result["processed"])
    result["limit_reached"] = bool(
        limit > 0 and result["eligible"] > result["processed"]
    )


def _active_entity_rows(
    connection,
    limit: int,
    *,
    force: bool,
    scope: str = "all",
    min_mentions: int = 1,
) -> list[tuple[str, str, str]]:
    rows = connection.execute(
        "SELECT e.entity_id, e.name, COALESCE(e.type, ''), e.metadata, "
        "(SELECT COUNT(*) FROM entity_mentions m WHERE m.entity_id=e.entity_id), "
        "EXISTS(SELECT 1 FROM anchors a WHERE a.entity_id=e.entity_id "
        "AND a.status='active') FROM entities e"
    ).fetchall()
    has_merges = bool(_columns(connection, "entity_merges"))
    result = []
    for entity_id, name, kind, raw_meta, mention_count, active_anchor in rows:
        if _meta_dict(raw_meta).get("merged_into"):
            continue
        if scope == "core" and not (
            active_anchor or int(mention_count or 0) >= max(1, int(min_mentions))
        ):
            continue
        if not force and has_merges:
            judged = connection.execute(
                "SELECT 1 FROM entity_merges WHERE source_id=? "
                "AND decision='candidate' LIMIT 1",
                (str(entity_id),),
            ).fetchone()
            if judged is not None:
                continue
        anchor_row = connection.execute(
            "SELECT status, protected, implicit FROM anchors WHERE entity_id=?",
            (str(entity_id),),
        ).fetchone()
        if anchor_row is not None:
            status, protected, implicit = (
                str(anchor_row[0] or ""),
                bool(anchor_row[1]),
                bool(anchor_row[2]),
            )
            if status != "active" or protected or implicit:
                continue
        result.append((str(entity_id), str(name or ""), str(kind or "")))
        if limit > 0 and len(result) >= limit:
            break
    return result


async def _judge_entities(
    entities_rows: list[tuple[str, str, str]],
    db_path: str,
    *,
    dry_run: bool,
    force: bool,
    result: dict,
) -> None:
    opener = store.readonly_connect if dry_run else store.connect
    for entity_id, name, kind in entities_rows:
        result["examined"] += 1
        if not name:
            result["skipped"] += 1
            continue
        with opener(db_path) as connection:
            exact = entity_merge.find_exact_entity(connection, name)
            if exact is not None and exact != entity_id:
                if dry_run:
                    result["merged"] += 1
                    continue
                entity_merge.merge_entities(
                    entity_id,
                    exact,
                    decision="auto",
                    reason="exact_alias",
                    db_path=db_path,
                    refresh_embedding=True,
                )
                result["merged"] += 1
                continue
            candidates = entity_merge.semantic_candidates(connection, name)
            has_merges = bool(_columns(connection, "entity_merges"))
            pending = []
            invalid = []
            for candidate in candidates:
                target = str(candidate["entity_id"])
                if target == entity_id:
                    continue
                blocked = connection.execute(
                    "SELECT 1 FROM anchors WHERE entity_id=? AND "
                    "(status!='active' OR protected=1 OR implicit=1)",
                    (target,),
                ).fetchone()
                if blocked is not None:
                    continue
                if not force and has_merges:
                    judged = connection.execute(
                        "SELECT 1 FROM entity_merges WHERE source_id=? AND target_id=? "
                        "AND decision='candidate' LIMIT 1",
                        (entity_id, target),
                    ).fetchone()
                    if judged is not None:
                        continue
                allowed, blocked_reason = entity_merge.auto_merge_allowed(
                    name, kind, candidate["name"], candidate.get("kind", "")
                )
                if not allowed:
                    invalid.append((candidate, blocked_reason))
                    continue
                pending.append(candidate)
        if not pending and not invalid:
            result["skipped"] += 1
            continue
        if dry_run:
            result["candidates"] += len(pending) + len(invalid)
            continue
        for candidate, blocked_reason in invalid:
            if entity_merge.record_merge_candidate(
                entity_id,
                str(candidate["entity_id"]),
                reason=blocked_reason or "invalid_target",
                score=None,
                db_path=db_path,
                overwrite=force,
            ):
                result["candidates"] += 1
        if not pending:
            continue
        for candidate in pending:
            target = str(candidate["entity_id"])
            judgment = await entity_merge.judge_merge_candidate(
                name, kind, candidate["name"], candidate.get("kind", "")
            )
            if judgment is None:
                entity_merge.record_merge_candidate(
                    entity_id,
                    target,
                    reason="judge_unavailable",
                    score=None,
                    db_path=db_path,
                    overwrite=force,
                )
                result["candidates"] += 1
                continue
            confidence = float(judgment.get("confidence") or 0.0)
            if (
                judgment.get("same_entity")
                and confidence >= entity_merge.ENTITY_MERGE_AUTO_CONFIDENCE
            ):
                allowed, blocked_reason = entity_merge.auto_merge_allowed(
                    name,
                    kind,
                    candidate["name"],
                    candidate.get("kind", ""),
                )
                if not allowed:
                    if entity_merge.record_merge_candidate(
                        entity_id,
                        target,
                        reason=blocked_reason or "invalid_target",
                        score=confidence,
                        db_path=db_path,
                        overwrite=force,
                    ):
                        result["candidates"] += 1
                    continue
                entity_merge.merge_entities(
                    entity_id,
                    target,
                    decision="auto",
                    reason=str(judgment.get("reason") or ""),
                    score=confidence,
                    db_path=db_path,
                    refresh_embedding=True,
                )
                result["merged"] += 1
                break
            if entity_merge.record_merge_candidate(
                entity_id,
                target,
                reason=str(judgment.get("reason") or "low_confidence"),
                score=confidence,
                db_path=db_path,
                overwrite=force,
            ):
                result["candidates"] += 1


def _run_merge_entities(
    summary: dict,
    db_path: str,
    *,
    dry_run: bool,
    limit: int,
    force: bool,
    scope: str = "all",
    min_mentions: int = 1,
) -> None:
    result = summary["entity_merges"]
    with store.readonly_connect(db_path) as connection:
        rows = _active_entity_rows(
            connection,
            limit,
            force=force,
            scope=scope,
            min_mentions=min_mentions,
        )
    asyncio.run(
        _judge_entities(rows, db_path, dry_run=dry_run, force=force, result=result)
    )


def _snapshot_files(db_path: str) -> list[tuple[datetime, Path]]:
    source = Path(db_path)
    items = []
    pattern = re.compile(
        rf"^{re.escape(source.stem)}\.pre-fact-backfill-(\d{{14}})(?:-\d+)?\.sqlite$"
    )
    for path in source.parent.glob(f"{source.stem}.pre-fact-backfill-*.sqlite"):
        match = pattern.match(path.name)
        if match:
            stamp = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
            items.append((stamp, path))
    items.sort()
    return items


def _run_rollback(summary: dict, db_path: str, *, dry_run: bool) -> None:
    result = summary["rollback"]
    with store.readonly_connect(db_path) as connection:
        rows = connection.execute(
            "SELECT em.merge_id, em.merged_at, em.score, em.source_id, "
            "em.target_id, s.name, s.type, t.name, t.type "
            "FROM entity_merges em JOIN entities s ON s.entity_id=em.source_id "
            "JOIN entities t ON t.entity_id=em.target_id "
            "WHERE em.decision='auto' AND NOT EXISTS ("
            "SELECT 1 FROM entity_merges r WHERE r.decision='rollback' "
            "AND r.source_id=em.source_id AND r.target_id=em.target_id) "
            "ORDER BY em.merge_id"
        ).fetchall()
    result["examined"] = len(rows)
    snapshots = _snapshot_files(db_path)
    targets = []
    for row in rows:
        merge_id, merged_at, score, sid, tid, sname, skind, tname, tkind = row
        allowed, reason = entity_merge.auto_merge_allowed(sname, skind, tname, tkind)
        if allowed:
            continue
        try:
            merge_dt = datetime.fromisoformat(str(merged_at)).replace(tzinfo=None)
        except ValueError:
            merge_dt = None
        snapshot = None
        if merge_dt is not None:
            for stamp, path in snapshots:
                if stamp <= merge_dt:
                    snapshot = path
        if snapshot is None:
            result["skipped"] += 1
            continue
        targets.append(
            {
                "merge_id": int(merge_id),
                "reason": reason,
                "source": str(sname),
                "target": str(tname),
                "source_id": str(sid),
                "target_id": str(tid),
                "score": score,
                "snapshot": str(snapshot),
            }
        )
    result["suspicious"] = len(targets)
    result["items"] = targets
    if dry_run or not targets:
        return
    con = sqlite3.connect(db_path, timeout=10)
    aliases = {}
    try:
        for item in targets:
            snapshot = item["snapshot"]
            if snapshot not in aliases:
                alias = f"snap{len(aliases)}"
                con.execute("ATTACH DATABASE ? AS " + alias, (snapshot,))
                aliases[snapshot] = alias
        now = datetime.now().astimezone().isoformat()
        con.execute("BEGIN IMMEDIATE")
        for item in targets:
            alias = aliases[item["snapshot"]]
            sid, tid = item["source_id"], item["target_id"]
            ids = (sid, tid)
            for table in ("entities", "anchors", "entity_mentions", "entity_aliases"):
                con.execute(f"DELETE FROM main.{table} WHERE entity_id IN (?, ?)", ids)
                con.execute(
                    f"INSERT INTO main.{table} SELECT * FROM {alias}.{table} "
                    "WHERE entity_id IN (?, ?)",
                    ids,
                )
            con.execute(
                "DELETE FROM main.memory_edges WHERE from_id IN (?, ?) OR to_id IN (?, ?)",
                (sid, tid, sid, tid),
            )
            con.execute(
                f"INSERT INTO main.memory_edges SELECT * FROM {alias}.memory_edges "
                "WHERE from_id IN (?, ?) OR to_id IN (?, ?)",
                (sid, tid, sid, tid),
            )
            con.execute(
                "INSERT INTO entity_merges (source_id, target_id, decision, reason, "
                "score, merged_at, metadata) VALUES (?, ?, 'rollback', ?, ?, ?, ?)",
                (
                    sid,
                    tid,
                    item["reason"],
                    item["score"],
                    now,
                    json.dumps(
                        {"rolled_back_merge_id": item["merge_id"]},
                        ensure_ascii=False,
                    ),
                ),
            )
            result["rolled_back"] += 1
        con.commit()
    finally:
        con.close()


def _estimate_calls(summary: dict, classify_batch: int, batch: int, limit: int) -> int:
    classify_calls = (
        summary["reclassify"]["examined"] + max(1, classify_batch) - 1
    ) // max(1, classify_batch)
    eligible = int(summary["extract"]["eligible"])
    extract_items = min(eligible, limit) if limit > 0 else eligible
    extract_calls = (extract_items + max(1, batch) - 1) // max(1, batch)
    return int(classify_calls + extract_calls + summary["entity_merges"]["candidates"])


def run(
    db_path: str,
    *,
    dry_run: bool = True,
    reclassify: bool = False,
    rejudge_anchors: bool = False,
    extract: bool = False,
    merge_entities: bool = False,
    anchor: str = "",
    limit: int = 200,
    cursor: str = "",
    offset: int = 0,
    batch: int = 10,
    classify_batch: int = 40,
    concurrency: int = 1,
    force: bool = False,
    merge_scope: str = "all",
    min_mentions: int = 1,
    rollback_invalid_merges: bool = False,
    active_only: bool = False,
    worthy_only: bool = False,
) -> dict:
    if not Path(db_path).is_file():
        raise ValueError(f"database not found: {db_path}")
    summary = _summary(dry_run)
    any_mode = bool(
        reclassify
        or rejudge_anchors
        or extract
        or merge_entities
        or rollback_invalid_merges
    )
    if not dry_run and any_mode:
        summary["backup"] = _backup(db_path)
    if rollback_invalid_merges:
        _run_rollback(summary, db_path, dry_run=dry_run)
    if reclassify:
        opener = store.readonly_connect if dry_run else store.connect
        with opener(db_path) as connection:
            _run_reclassify(
                connection,
                summary,
                dry_run=dry_run,
                anchor=anchor,
                limit=limit,
                classify_batch=classify_batch,
                concurrency=concurrency,
                force=force,
                cursor=cursor,
                offset=offset,
            )
    if rejudge_anchors:
        opener = store.readonly_connect if dry_run else store.connect
        with opener(db_path) as connection:
            _run_rejudge_anchors(
                connection,
                summary,
                dry_run=dry_run,
                anchor=anchor,
                limit=limit,
                classify_batch=classify_batch,
                concurrency=concurrency,
                cursor=cursor,
                offset=offset,
                active_only=active_only,
                worthy_only=worthy_only,
            )
    if merge_entities:
        _run_merge_entities(
            summary,
            db_path,
            dry_run=dry_run,
            limit=limit,
            force=force,
            scope=merge_scope,
            min_mentions=min_mentions,
        )
    if extract:
        _run_extract(
            summary,
            db_path,
            dry_run=dry_run,
            limit=limit,
            batch=batch,
            concurrency=concurrency,
            force=force,
        )
    if dry_run:
        summary["estimated_llm_calls"] = _estimate_calls(
            summary, classify_batch, batch, limit
        )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill memory facts")
    parser.add_argument("--db", required=True, help="memory_graph.sqlite path")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--reclassify", action="store_true")
    parser.add_argument(
        "--rejudge-anchors",
        "--anchor-worthy",
        dest="rejudge_anchors",
        action="store_true",
        help="rejudge anchor_worthy for every fact edge in pages",
    )
    parser.add_argument("--extract", action="store_true")
    parser.add_argument("--merge-entities", action="store_true")
    parser.add_argument("--anchor", default="")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--batch", type=int, default=10)
    parser.add_argument("--classify-batch", type=int, default=40)
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 3, 4), default=1)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--merge-scope", choices=("all", "core"), default="all")
    parser.add_argument("--min-mentions", type=int, default=1)
    parser.add_argument("--rollback-invalid-merges", action="store_true")
    parser.add_argument("--active-only", action="store_true")
    parser.add_argument("--anchor-worthy-only", action="store_true")
    args = parser.parse_args()
    try:
        result = run(
            args.db,
            dry_run=args.dry_run,
            reclassify=args.reclassify,
            rejudge_anchors=args.rejudge_anchors,
            extract=args.extract,
            merge_entities=args.merge_entities,
            anchor=args.anchor,
            limit=max(0, args.limit),
            cursor=args.cursor,
            offset=max(0, args.offset),
            batch=max(1, args.batch),
            classify_batch=max(1, args.classify_batch),
            concurrency=max(1, min(4, args.concurrency)),
            force=args.force,
            merge_scope=args.merge_scope,
            min_mentions=max(1, args.min_mentions),
            rollback_invalid_merges=args.rollback_invalid_merges,
            active_only=args.active_only,
            worthy_only=args.anchor_worthy_only,
        )
    except ValueError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
