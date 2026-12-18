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
from agent_gateway.services.memory import anchors, entities, entity_merge, facts, store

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


def _fact_rows(connection, anchor: str) -> tuple[list[dict], int]:
    cols = _columns(connection, "memory_edges")
    has_v6 = {"category", "slot", "polarity", "confidence"} <= cols
    category_expr = "me.category" if has_v6 else "'other'"
    slot_expr = "me.slot" if has_v6 else "''"
    where = ["me.type='fact'", "me.valid_to IS NULL"]
    params: list = []
    if anchor:
        entity_id = anchors.canonical_entity_id(anchor)
        where.append("me.from_id=?")
        params.append(entity_id)
    rows = connection.execute(
        "SELECT me.edge_id, COALESCE(fe.name, me.from_id), me.predicate, "
        f"COALESCE(te.name, me.to_id), {category_expr}, {slot_expr}, me.metadata "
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
            "category": str(row[4] or "other"),
            "slot": str(row[5] or ""),
            "classified": bool(_meta_dict(row[6]).get("fact_classified")),
        }
        for row in rows
    ]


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
            row["category"] != "other" or row["slot"] != "" or row["classified"]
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
    prompt = prompt_loader.prompt("fact_classify", facts_text=_facts_text(batch))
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
    return result, True


def _apply_classifications(connection, updates: dict[int, dict]) -> int:
    applied = 0
    for edge_id, columns in updates.items():
        row = connection.execute(
            "SELECT metadata FROM memory_edges WHERE edge_id=?", (edge_id,)
        ).fetchone()
        if row is None:
            continue
        meta = _meta_dict(row[0])
        meta["fact_classified"] = True
        meta["category"] = columns["category"]
        meta["slot"] = columns["slot"]
        if columns["polarity"]:
            meta["polarity"] = columns["polarity"]
        if columns["confidence"] is not None:
            meta["confidence"] = columns["confidence"]
        cursor = connection.execute(
            "UPDATE memory_edges SET category=?, slot=?, polarity=?, confidence=?, "
            "metadata=? WHERE edge_id=?",
            (
                columns["category"],
                columns["slot"],
                columns["polarity"],
                columns["confidence"],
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
) -> None:
    result = summary["reclassify"]
    rows = _fact_rows(connection, anchor)
    all_eligible, skipped = _eligible_facts(rows, force=force)
    eligible = all_eligible[:limit] if limit > 0 else all_eligible
    result["skipped"] += skipped
    result["examined"] = len(eligible)
    result["remaining"] = max(0, len(all_eligible) - len(eligible))
    if dry_run or not eligible:
        return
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
            counts = entities.store_facts(parsed, db_path=db_path)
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
    extract: bool = False,
    merge_entities: bool = False,
    anchor: str = "",
    limit: int = 200,
    batch: int = 10,
    classify_batch: int = 40,
    concurrency: int = 1,
    force: bool = False,
    merge_scope: str = "all",
    min_mentions: int = 1,
    rollback_invalid_merges: bool = False,
) -> dict:
    if not Path(db_path).is_file():
        raise ValueError(f"database not found: {db_path}")
    summary = _summary(dry_run)
    any_mode = bool(reclassify or extract or merge_entities or rollback_invalid_merges)
    if not dry_run and any_mode:
        summary["backup"] = _backup(db_path)
    if rollback_invalid_merges:
        _run_rollback(summary, db_path, dry_run=dry_run)
    if reclassify:
        if dry_run:
            with store.readonly_connect(db_path) as connection:
                _run_reclassify(
                    connection,
                    summary,
                    dry_run=True,
                    anchor=anchor,
                    limit=limit,
                    classify_batch=classify_batch,
                    concurrency=concurrency,
                    force=force,
                )
        else:
            with store.connect(db_path) as connection:
                _run_reclassify(
                    connection,
                    summary,
                    dry_run=False,
                    anchor=anchor,
                    limit=limit,
                    classify_batch=classify_batch,
                    concurrency=concurrency,
                    force=force,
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
    parser.add_argument("--extract", action="store_true")
    parser.add_argument("--merge-entities", action="store_true")
    parser.add_argument("--anchor", default="")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--batch", type=int, default=10)
    parser.add_argument("--classify-batch", type=int, default=40)
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 3, 4), default=1)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--merge-scope", choices=("all", "core"), default="all")
    parser.add_argument("--min-mentions", type=int, default=1)
    parser.add_argument("--rollback-invalid-merges", action="store_true")
    args = parser.parse_args()
    try:
        result = run(
            args.db,
            dry_run=args.dry_run,
            reclassify=args.reclassify,
            extract=args.extract,
            merge_entities=args.merge_entities,
            anchor=args.anchor,
            limit=max(0, args.limit),
            batch=max(1, args.batch),
            classify_batch=max(1, args.classify_batch),
            concurrency=max(1, min(4, args.concurrency)),
            force=args.force,
            merge_scope=args.merge_scope,
            min_mentions=max(1, args.min_mentions),
            rollback_invalid_merges=args.rollback_invalid_merges,
        )
    except ValueError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
