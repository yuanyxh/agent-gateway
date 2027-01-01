"""Entity alias resolution, same-entity merging and merge audit records."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.core import config, prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import personal_scope_id
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.core.types import parse_json_object
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store

logger = setup_logging("server")


def _existing_db(db_path: str | None) -> str:
    path = str(db_path or store.graph_db_path())
    if not Path(path).is_file():
        raise FileNotFoundError(path)
    return path


_URL_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|www\.)", re.IGNORECASE)
_PATH_RE = re.compile(r"^(?:/|~/|\./|\.\./)|^[A-Za-z]:[\\/]")
BLOCKED_MERGE_REASONS = frozenset(
    {
        "empty_name",
        "url_target",
        "path_target",
        "dot_target",
        "type_mismatch",
        "target_extends_source",
        "invalid_target",
    }
)


def auto_merge_allowed(
    source_name: str,
    source_kind: str,
    target_name: str,
    target_kind: str,
) -> tuple[bool, str]:
    target = str(target_name or "").strip()
    source = str(source_name or "").strip()
    if not target or not source:
        return False, "empty_name"
    if _URL_RE.match(target) or "://" in target:
        return False, "url_target"
    if (
        _PATH_RE.match(target)
        or "\\" in target
        or "*" in target
        or any(ch in target for ch in "\r\n`'\"")
        or "--" in target
        or re.search(r":\d+", target)
        or (
            "/" in target
            and not re.fullmatch(r"[A-Za-z0-9]+/[A-Za-z0-9]+", target)
            and not any(ord(ch) > 127 for ch in target)
        )
    ):
        return False, "path_target"
    if target.startswith("."):
        return False, "dot_target"
    left_kind = str(source_kind or "").strip().lower()
    right_kind = str(target_kind or "").strip().lower()
    if (
        left_kind
        and right_kind
        and left_kind != "other"
        and right_kind != "other"
        and left_kind != right_kind
    ):
        return False, "type_mismatch"
    left_key = normalize_entity_name(source)
    right_key = normalize_entity_name(target)
    if left_key and len(right_key) > len(left_key) and left_key in right_key:
        leftover = right_key.replace(left_key, "", 1)
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in leftover)
        ascii_alnum = any(ch.isascii() and ch.isalnum() for ch in leftover)
        if not (has_cjk and not ascii_alnum):
            return False, "target_extends_source"
    return True, ""


ENTITY_MERGE_AUTO_CONFIDENCE = 0.8
ENTITY_MERGE_MAX_CANDIDATES = 3
ENTITY_MERGE_CANDIDATE_FLOOR = 0.5


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _alias_key(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip()).casefold()


def normalize_entity_name(name: str) -> str:
    text = unicodedata.normalize("NFKC", str(name or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def _merge_evidence_metadata(first: Any, second: Any) -> str:
    merged: dict[str, Any] = {}
    evidence: list[str] = []
    for raw in (first, second):
        loaded = parse_json_object(raw)
        merged.update(loaded)
        items = loaded.get("evidence")
        if isinstance(items, list):
            for item in items:
                text = str(item)
                if text and text not in evidence:
                    evidence.append(text)
    if evidence:
        max_evidence = max(
            1, int(config.yaml_value("memory.entityMerge.maxEvidence", 50))
        )
        merged["evidence"] = evidence[-max_evidence:]
    return json.dumps(merged, ensure_ascii=False)


def _merge_edge_metadata(
    connection: sqlite3.Connection, first: Any, second: Any, fallback_supports: int
) -> tuple[str, int]:
    from agent_gateway.services.memory import entities as entity_store

    merged: dict[str, Any] = {}
    evidence: list[str] = []
    for raw in (first, second):
        loaded = parse_json_object(raw)
        merged.update(loaded)
        items = loaded.get("evidence")
        if isinstance(items, list):
            for item in items:
                text = str(item)
                if text and text not in evidence:
                    evidence.append(text)
    for key in (
        "closed_reason",
        "closed_at",
        "superseded_memory_ids",
        "superseded_evidence",
    ):
        merged.pop(key, None)
    if evidence:
        statuses = entity_store._node_statuses(connection, evidence)
        active = [
            item
            for item in evidence
            if entity_store._is_active_status(statuses.get(item))
        ]
        merged["evidence"] = active
        return json.dumps(merged, ensure_ascii=False), len(active)
    return json.dumps(merged, ensure_ascii=False), fallback_supports


def _follow_merged(connection: sqlite3.Connection, entity_id: str) -> str:
    current = str(entity_id or "")
    seen: set[str] = set()
    while current and current not in seen:
        seen.add(current)
        row = connection.execute(
            "SELECT metadata FROM entities WHERE entity_id=?", (current,)
        ).fetchone()
        if row is None:
            return current
        target = str(parse_json_object(row[0]).get("merged_into") or "")
        if not target:
            return current
        current = target
    return current


def find_exact_entity(
    connection: sqlite3.Connection, name: str, *, scope_id: str = ""
) -> str | None:
    raw = str(name or "").strip()
    if not raw:
        return None
    effective_scope = scope_id
    if not effective_scope:
        from agent_gateway.core.scope import (
            current_scope_filter,
            legacy_unscoped_visible,
        )

        bound_filter = current_scope_filter()
        if bound_filter is not None:
            effective_scope = bound_filter.active_scope_id
        elif not legacy_unscoped_visible():
            return None
    if effective_scope:
        row = connection.execute(
            "SELECT entity_id FROM entities WHERE name=? COLLATE NOCASE AND scope_id=?",
            (raw, effective_scope),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT entity_id FROM entities WHERE name=? COLLATE NOCASE", (raw,)
        ).fetchone()
    if row is None:
        keys = list(
            dict.fromkeys(
                [
                    _alias_key(raw),
                    normalize_entity_name(raw),
                ]
            )
        )
        placeholders = ",".join("?" for _ in keys)
        if effective_scope:
            row = connection.execute(
                "SELECT entity_id FROM entity_aliases "
                f"WHERE owner_user_id='' AND alias_key IN ({placeholders}) "
                "AND scope_id=? ORDER BY created_at LIMIT 1",
                (*keys, effective_scope),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT entity_id FROM entity_aliases "
                f"WHERE owner_user_id='' AND alias_key IN ({placeholders}) "
                "ORDER BY created_at LIMIT 1",
                keys,
            ).fetchone()
    if row is None:
        return None
    entity_id = _follow_merged(connection, str(row[0]))
    exists = connection.execute(
        "SELECT 1 FROM entities WHERE entity_id=?", (entity_id,)
    ).fetchone()
    return entity_id if exists is not None else str(row[0])


def _bigrams(text: str) -> set[str]:
    return {text[index : index + 2] for index in range(max(0, len(text) - 1))}


def _name_similarity(left: str, right: str) -> float:
    a = _bigrams(left)
    b = _bigrams(right)
    if not a or not b:
        return 0.0
    overlap = len(a & b)
    mode = (
        str(config.yaml_value("memory.entityMerge.similarityMode", "containment"))
        .strip()
        .lower()
    )
    if mode == "jaccard":
        return overlap / len(a | b)
    if mode == "dice":
        return 2.0 * overlap / (len(a) + len(b))
    return overlap / min(len(a), len(b))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def semantic_candidates(
    connection: sqlite3.Connection,
    name: str,
    *,
    limit: int | None = None,
    scope_id: str = "",
) -> list[dict[str, Any]]:
    key = normalize_entity_name(name)
    if len(key) < 2:
        return []
    prefix_chars = max(1, int(config.yaml_value("memory.entityMerge.prefixChars", 2)))
    prefix = key[:prefix_chars]
    full = f"%{_like_escape(key)}%"
    prefix_like = f"{_like_escape(prefix)}%"
    scan_limit = max(
        1, int(config.yaml_value("memory.entityMerge.candidateScanLimit", 500))
    )
    scope_clause = " AND e.scope_id=?" if scope_id else ""
    scope_params: tuple[Any, ...] = (scope_id,) if scope_id else ()
    rows = connection.execute(
        "SELECT DISTINCT e.entity_id, e.name, COALESCE(e.type, ''), e.metadata "
        "FROM entities e LEFT JOIN entity_aliases a ON a.entity_id=e.entity_id "
        "WHERE (a.alias_key LIKE ? ESCAPE '\\' OR a.alias_key LIKE ? ESCAPE '\\' "
        "OR e.name LIKE ? ESCAPE '\\' OR e.name LIKE ? ESCAPE '\\')"
        f"{scope_clause} LIMIT ?",
        (full, prefix_like, full, prefix_like, *scope_params, scan_limit),
    ).fetchall()
    scored: list[dict[str, Any]] = []
    for entity_id, cand_name, kind, raw_meta in rows:
        if parse_json_object(raw_meta).get("merged_into"):
            continue
        cand_key = normalize_entity_name(str(cand_name or ""))
        if not cand_key or cand_key == key:
            continue
        score = _name_similarity(key, cand_key)
        floor = config.yaml_value(
            "memory.entityMerge.candidateFloor", ENTITY_MERGE_CANDIDATE_FLOOR
        )
        if score < floor:
            continue
        scored.append(
            {
                "entity_id": str(entity_id),
                "name": str(cand_name or ""),
                "kind": str(kind or ""),
                "score": round(float(score), 4),
            }
        )
    scored.sort(key=lambda item: (-item["score"], item["entity_id"]))
    if limit is None:
        limit = config.yaml_value(
            "memory.entityMerge.maxCandidates", ENTITY_MERGE_MAX_CANDIDATES
        )
    return scored[: max(0, int(limit))]


async def judge_merge_candidate(
    name_a: str, kind_a: str, name_b: str, kind_b: str
) -> dict[str, Any] | None:
    if not llm_client.is_configured():
        return None
    try:
        prompt = prompt_loader.prompt(
            "entity_merge",
            name_a=name_a,
            kind_a=kind_a or "unknown",
            name_b=name_b,
            kind_b=kind_b or "unknown",
            schema=fact_rules.schema_text(prompt_loader.current_lang()),
        )
        raw = await llm_client.achat(
            prompt,
            temperature=0,
            disable_thinking=True,
            retry=llm_client.BACKGROUND_RETRY,
            label="Entity merge judgment failed",
        )
    except Exception as e:  # noqa: BLE001 - merge judgment must degrade
        logger.warning(f"[entity_merge] judgment failed: {e}")
        return None
    if raw is None:
        return None
    parsed = llm_client.parse_json(raw)
    if not isinstance(parsed, dict) or "same_entity" not in parsed:
        logger.warning("[entity_merge] judgment returned invalid JSON")
        return None
    data: dict[str, Any] = parsed
    try:
        confidence = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return {
        "same_entity": bool(data.get("same_entity")),
        "confidence": max(0.0, min(1.0, confidence)),
        "reason": str(data.get("reason") or ""),
    }


def _merge_scope_id(
    connection: sqlite3.Connection,
    source_id: str,
    target_id: str,
    metadata: dict[str, Any] | None,
) -> str:
    explicit = str((metadata or {}).get("scope_id") or "").strip()
    if explicit:
        return explicit
    for entity_id in (source_id, target_id):
        row = connection.execute(
            "SELECT scope_id FROM entities WHERE entity_id=?", (entity_id,)
        ).fetchone()
        if row and str(row[0] or "").strip():
            return str(row[0]).strip()
    ctx = current_tenant_context() or TenantContext.default_local()
    return personal_scope_id(ctx.tenant_id, ctx.user_id)


def _insert_merge_record(
    connection: sqlite3.Connection,
    source_id: str,
    target_id: str,
    *,
    decision: str,
    reason: str,
    score: float | None,
    now: str,
    metadata: dict[str, Any] | None = None,
) -> int:
    cursor = connection.execute(
        "INSERT INTO entity_merges (source_id, target_id, decision, reason, "
        "score, merged_at, metadata, scope_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source_id,
            target_id,
            decision,
            str(reason or ""),
            score,
            now,
            json.dumps(metadata or {}, ensure_ascii=False),
            _merge_scope_id(connection, source_id, target_id, metadata),
        ),
    )
    return int(cursor.lastrowid or 0)


def _record_merge_decision(
    source_id: str,
    target_id: str,
    *,
    decision: str,
    reason: str = "",
    score: float | None = None,
    db_path: str | None = None,
    metadata: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> bool:
    source = str(source_id or "")
    target = str(target_id or "")
    if not source or not target or source == target:
        return False
    reason_text = str(reason or "")
    now = _now()
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT merge_id, decision, metadata FROM entity_merges WHERE "
            "source_id=? AND target_id=? AND decision IN ('candidate','rejected') "
            "ORDER BY merge_id",
            (source, target),
        ).fetchall()
        candidates = [row for row in rows if str(row[1]) == "candidate"]
        if decision == "candidate":
            if any(str(row[1]) == "rejected" for row in rows):
                for row in candidates:
                    connection.execute(
                        "UPDATE entity_merges SET decision='rejected' WHERE merge_id=?",
                        (row[0],),
                    )
                if candidates:
                    connection.commit()
                return False
            if rows:
                if not overwrite:
                    return False
                connection.execute(
                    "UPDATE entity_merges SET reason=?, score=?, merged_at=? "
                    "WHERE merge_id=?",
                    (reason_text, score, now, rows[0][0]),
                )
                connection.commit()
                return True
        else:
            if candidates:
                for merge_id, _, raw_meta in candidates:
                    meta = parse_json_object(raw_meta)
                    if metadata:
                        meta.update(metadata)
                    connection.execute(
                        "UPDATE entity_merges SET decision='rejected', reason=?, "
                        "score=?, merged_at=?, metadata=? WHERE merge_id=?",
                        (
                            reason_text,
                            score,
                            now,
                            json.dumps(meta, ensure_ascii=False),
                            merge_id,
                        ),
                    )
                connection.commit()
                return True
            if any(str(row[1]) == "rejected" for row in rows):
                return False
        try:
            _insert_merge_record(
                connection,
                source,
                target,
                decision=decision,
                reason=reason,
                score=score,
                now=now,
                metadata=metadata,
            )
            connection.commit()
        except sqlite3.IntegrityError:
            connection.rollback()
            return False
    return True


def record_merge_candidate(
    source_id: str,
    target_id: str,
    *,
    reason: str = "",
    score: float | None = None,
    db_path: str | None = None,
    overwrite: bool = False,
) -> bool:
    source = str(source_id or "")
    target = str(target_id or "")
    if not source or not target or source == target:
        return False
    reason_text = str(reason or "")
    if reason_text in BLOCKED_MERGE_REASONS:
        return record_merge_rejection(
            source,
            target,
            reason=reason_text,
            score=score,
            db_path=db_path,
        )
    return _record_merge_decision(
        source,
        target,
        decision="candidate",
        reason=reason_text,
        score=score,
        db_path=db_path,
        overwrite=overwrite,
    )


def record_merge_rejection(
    source_id: str,
    target_id: str,
    *,
    reason: str = "",
    score: float | None = None,
    db_path: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    return _record_merge_decision(
        source_id,
        target_id,
        decision="rejected",
        reason=reason,
        score=score,
        db_path=db_path,
        metadata=metadata,
    )


def merge_entities(
    source_id: str,
    target_id: str,
    *,
    decision: str = "auto",
    reason: str = "",
    score: float | None = None,
    db_path: str | None = None,
    refresh_embedding: bool = False,
    allow_blocked_target: bool = False,
    mark_merge_id: int | None = None,
) -> dict[str, Any]:
    source = str(source_id or "")
    target = str(target_id or "")
    if not source or not target or source == target:
        return {"mentions": 0, "edges": 0, "aliases": 0}
    now = _now()
    with store.connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if mark_merge_id is not None:
            mark_row = connection.execute(
                "SELECT 1 FROM entity_merges WHERE merge_id=? AND decision='candidate'",
                (int(mark_merge_id),),
            ).fetchone()
            if mark_row is None:
                connection.rollback()
                return {"mentions": 0, "edges": 0, "aliases": 0}
        source_row = connection.execute(
            "SELECT metadata, scope_id FROM entities WHERE entity_id=?", (source,)
        ).fetchone()
        target_row = connection.execute(
            "SELECT metadata, scope_id FROM entities WHERE entity_id=?", (target,)
        ).fetchone()
        if (
            source_row is None
            or target_row is None
            or parse_json_object(source_row[0]).get("merged_into")
            or parse_json_object(target_row[0]).get("merged_into")
            or not allow_blocked_target
            and _entity_blocked(connection, target)
        ):
            connection.rollback()
            return {"mentions": 0, "edges": 0, "aliases": 0}
        source_scope = str(source_row[1] or "")
        target_scope = str(target_row[1] or "")
        if source_scope != target_scope:
            cursor = connection.execute(
                "INSERT INTO entity_merge_proposals "
                "(source_id, target_id, source_scope_id, target_scope_id, "
                "reason, score, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    target,
                    source_scope,
                    target_scope,
                    str(reason or ""),
                    score,
                    json.dumps(
                        {
                            "decision": decision,
                            "source_scope": source_scope,
                            "target_scope": target_scope,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
            connection.commit()
            proposal_id = int(cursor.lastrowid or 0)
            from agent_gateway.core.conventions import format_utc_timestamp

            ctx = current_tenant_context()
            logger.warning(
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": str(Event.ENTITY_MERGE_BLOCKED_CROSS_SCOPE),
                        "event": str(Event.ENTITY_MERGE_BLOCKED_CROSS_SCOPE),
                        "reason": "cross_scope",
                        "tenant_id": str(getattr(ctx, "tenant_id", "") or ""),
                        "scope_id": source_scope,
                    },
                    ensure_ascii=False,
                )
            )
            return {
                "mentions": 0,
                "edges": 0,
                "aliases": 0,
                "proposal_id": proposal_id,
            }
        mentions = connection.execute(
            "SELECT COUNT(*) FROM entity_mentions WHERE entity_id=?", (source,)
        ).fetchone()[0]
        connection.execute(
            "INSERT OR IGNORE INTO entity_mentions "
            "(entity_id, memory_id, role, confidence, created_at) "
            "SELECT ?, memory_id, role, confidence, created_at "
            "FROM entity_mentions WHERE entity_id=?",
            (target, source),
        )
        connection.execute("DELETE FROM entity_mentions WHERE entity_id=?", (source,))
        aliases = 0
        alias_rows = connection.execute(
            "SELECT alias_key, scope_id, alias, created_at, role, source, "
            "owner_user_id FROM entity_aliases WHERE entity_id=?",
            (source,),
        ).fetchall()
        for (
            alias_key,
            alias_scope_id,
            alias,
            created_at,
            role,
            alias_source,
            alias_owner,
        ) in alias_rows:
            owner = connection.execute(
                "SELECT entity_id, role, source FROM entity_aliases "
                "WHERE alias_key=? AND scope_id=? AND owner_user_id=?",
                (alias_key, alias_scope_id, alias_owner),
            ).fetchone()
            if owner is not None and str(owner[0]) not in (target, source):
                continue
            if owner is None:
                cursor = connection.execute(
                    "INSERT INTO entity_aliases "
                    "(alias_key, scope_id, entity_id, alias, created_at, "
                    "role, source, owner_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        alias_key,
                        alias_scope_id,
                        target,
                        alias,
                        created_at,
                        role,
                        alias_source,
                        alias_owner,
                    ),
                )
                aliases += cursor.rowcount
                continue
            if str(owner[0]) == source or str(owner[0]) == target:
                merged_role = str(role or owner[1] or "")
                merged_source = str(alias_source or owner[2] or "")
                connection.execute(
                    "UPDATE entity_aliases SET entity_id=?, alias=?, role=?, source=? "
                    "WHERE alias_key=? AND scope_id=? AND owner_user_id=?",
                    (
                        target,
                        alias,
                        merged_role,
                        merged_source,
                        alias_key,
                        alias_scope_id,
                        alias_owner,
                    ),
                )
                aliases += 1
        source_name_row = connection.execute(
            "SELECT name FROM entities WHERE entity_id=?", (source,)
        ).fetchone()
        source_name = str(source_name_row[0] or "").strip() if source_name_row else ""
        key = _alias_key(source_name)
        if key:
            owner = connection.execute(
                "SELECT entity_id, alias, role, source FROM entity_aliases "
                "WHERE alias_key=? AND owner_user_id='' AND scope_id=?",
                (key, target_scope),
            ).fetchone()
            if owner is None:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO entity_aliases "
                    "(alias_key, scope_id, entity_id, alias, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, target_scope, target, source_name, now),
                )
                aliases += cursor.rowcount
            elif str(owner[0]) == source:
                connection.execute(
                    "UPDATE entity_aliases SET entity_id=?, alias=? "
                    "WHERE alias_key=? AND owner_user_id='' AND scope_id=?",
                    (target, source_name, key, target_scope),
                )
                aliases += 1
        edges = 0
        affected_from_ids: set[str] = {target}
        edge_rows = connection.execute(
            "SELECT edge_id, from_id, to_id, type, predicate, weight, metadata, "
            "valid_from, valid_to, supports, contradicts, category, slot, "
            "polarity, confidence, anchor_worthy, anchor_reason, functional "
            "FROM memory_edges WHERE from_id=? OR to_id=?",
            (source, source),
        ).fetchall()
        for row in edge_rows:
            (
                edge_id,
                from_id,
                to_id,
                etype,
                predicate,
                weight,
                metadata,
                valid_from,
                valid_to,
                supports,
                contradicts,
                category,
                slot,
                polarity,
                confidence,
                anchor_worthy,
                anchor_reason,
                functional,
            ) = row
            new_from = target if from_id == source else from_id
            new_to = target if to_id == source else to_id
            if from_id:
                affected_from_ids.add(str(from_id))
            if new_from:
                affected_from_ids.add(str(new_from))
            if new_from == new_to:
                connection.execute(
                    "DELETE FROM memory_edges WHERE edge_id=?", (edge_id,)
                )
                edges += 1
                continue
            existing = connection.execute(
                "SELECT edge_id, metadata, valid_from, valid_to, supports, "
                "contradicts, weight, category, slot, polarity, confidence, "
                "anchor_worthy, anchor_reason, functional FROM memory_edges "
                "WHERE from_id=? AND to_id=? AND type=? AND predicate=? "
                "AND edge_id!=?",
                (new_from, new_to, etype, predicate, edge_id),
            ).fetchone()
            if existing is not None:
                (
                    keep_id,
                    keep_meta,
                    keep_from,
                    keep_to,
                    keep_supports,
                    keep_contradicts,
                    keep_weight,
                    keep_category,
                    keep_slot,
                    keep_polarity,
                    keep_confidence,
                    keep_worthy,
                    keep_reason,
                    keep_functional,
                ) = existing
                starts = [x for x in (keep_from, valid_from) if x]
                merged_from = min(starts) if starts else None
                active = keep_to in (None, "") or valid_to in (None, "")
                ends = [x for x in (keep_to, valid_to) if x]
                merged_to = None if active else (max(ends) if ends else None)
                merged_v6 = fact_rules.merge_fact_columns(
                    (
                        keep_category,
                        keep_slot,
                        keep_polarity,
                        keep_confidence,
                        keep_worthy,
                        keep_reason,
                        keep_functional,
                    ),
                    (
                        category,
                        slot,
                        polarity,
                        confidence,
                        anchor_worthy,
                        anchor_reason,
                        functional,
                    ),
                    prefer="base",
                )
                merged_meta, merged_supports = _merge_edge_metadata(
                    connection,
                    keep_meta,
                    metadata,
                    int(keep_supports or 0) + int(supports or 0),
                )
                connection.execute(
                    "UPDATE memory_edges SET weight=?, metadata=?, valid_from=?, "
                    "valid_to=?, supports=?, contradicts=?, category=?, slot=?, "
                    "polarity=?, confidence=?, anchor_worthy=?, anchor_reason=?, "
                    "functional=? WHERE edge_id=?",
                    (
                        max(float(keep_weight or 0), float(weight or 0)),
                        merged_meta,
                        merged_from,
                        merged_to,
                        merged_supports,
                        int(keep_contradicts or 0) + int(contradicts or 0),
                        merged_v6[0],
                        merged_v6[1],
                        merged_v6[2],
                        merged_v6[3],
                        merged_v6[4],
                        merged_v6[5],
                        merged_v6[6],
                        keep_id,
                    ),
                )
                connection.execute(
                    "DELETE FROM memory_edges WHERE edge_id=?", (edge_id,)
                )
            else:
                connection.execute(
                    "UPDATE memory_edges SET from_id=?, to_id=? WHERE edge_id=?",
                    (new_from, new_to, edge_id),
                )
            edges += 1
        affected_from_ids.discard("")
        from agent_gateway.services.memory import entities as entity_store

        entity_store.resolve_slot_conflicts(
            connection,
            affected_from_ids,
            now,
            close_reason="contradicted",
            increment_contradicts=True,
        )
        source_anchor = connection.execute(
            "SELECT kind, priority, metadata, scope_id, owner_user_id "
            "FROM anchors WHERE entity_id=?",
            (source,),
        ).fetchone()
        if source_anchor is not None:
            meta = parse_json_object(source_anchor[2])
            meta["merged_into"] = target
            connection.execute(
                "UPDATE anchors SET status='merged', metadata=?, updated_at=? "
                "WHERE entity_id=?",
                (json.dumps(meta, ensure_ascii=False), now, source),
            )
            target_anchor = connection.execute(
                "SELECT 1 FROM anchors WHERE entity_id=?", (target,)
            ).fetchone()
            if target_anchor is None:
                connection.execute(
                    "INSERT INTO anchors "
                    "(entity_id, kind, priority, status, protected, "
                    "implicit, use_count, created_at, updated_at, metadata, "
                    "scope_id, owner_user_id) "
                    "VALUES (?, ?, ?, 'active', 0, 0, 0, ?, ?, '{}', ?, ?)",
                    (
                        target,
                        str(source_anchor[0] or ""),
                        int(source_anchor[1] or 5),
                        now,
                        now,
                        str(source_anchor[3] or ""),
                        str(source_anchor[4] or ""),
                    ),
                )
            else:
                connection.execute(
                    "UPDATE anchors SET status='active', updated_at=? "
                    "WHERE entity_id=?",
                    (now, target),
                )
        source_meta = connection.execute(
            "SELECT metadata FROM entities WHERE entity_id=?", (source,)
        ).fetchone()
        meta = parse_json_object(source_meta[0]) if source_meta is not None else {}
        meta["merged_into"] = target
        meta["merged_at"] = now
        connection.execute(
            "UPDATE entities SET metadata=?, updated_at=? WHERE entity_id=?",
            (json.dumps(meta, ensure_ascii=False), now, source),
        )
        merge_id = _insert_merge_record(
            connection,
            source,
            target,
            decision=decision,
            reason=reason,
            score=score,
            now=now,
            metadata={
                "mentions": int(mentions or 0),
                "edges": edges,
                "aliases": aliases,
                "scope_id": source_scope,
            },
        )
        if mark_merge_id is not None:
            mark_row = connection.execute(
                "SELECT metadata FROM entity_merges WHERE merge_id=?",
                (int(mark_merge_id),),
            ).fetchone()
            meta = parse_json_object(mark_row[0] if mark_row else None)
            meta["approved_at"] = now
            connection.execute(
                "UPDATE entity_merges SET decision='approved', metadata=? WHERE merge_id=?",
                (json.dumps(meta, ensure_ascii=False), int(mark_merge_id)),
            )
        connection.commit()
    _ = merge_id
    if refresh_embedding:
        try:
            from agent_gateway.services.memory import anchor_embeddings

            anchor_embeddings.refresh_anchor_embedding(target, db_path=db_path, now=now)
        except Exception as e:  # noqa: BLE001 - embedding is best effort
            logger.warning(f"[entity_merge] anchor refresh failed for {target}: {e}")
    try:
        from agent_gateway.services.memory import anchor_summary_refresh

        runtime = anchor_summary_refresh.current_refresh_runtime()
        if runtime is not None:
            runtime.notify_changed(
                affected_from_ids | {source, target}, db_path=db_path
            )
    except Exception as e:  # noqa: BLE001 - summary trigger is best effort
        logger.warning(f"[entity_merge] summary trigger failed: {e}")
    return {
        "mentions": int(mentions or 0),
        "edges": edges,
        "aliases": aliases,
    }


def _entity_blocked(connection: sqlite3.Connection, entity_id: str) -> bool:
    row = connection.execute(
        "SELECT status, protected, implicit FROM anchors WHERE entity_id=?",
        (entity_id,),
    ).fetchone()
    if row is None:
        return False
    status, protected, implicit = str(row[0] or ""), bool(row[1]), bool(row[2])
    return status != "active" or protected or implicit


def _load_merge_candidates(
    entity_id: str, name: str, db_path: str | None
) -> list[dict[str, Any]]:
    with store.connect(db_path) as connection:
        exists = connection.execute(
            "SELECT scope_id FROM entities WHERE entity_id=?", (entity_id,)
        ).fetchone()
        if exists is None or _entity_blocked(connection, entity_id):
            return []
        current = _follow_merged(connection, entity_id)
        if current != entity_id:
            return []
        candidates = semantic_candidates(
            connection, name, scope_id=str(exists[0] or "")
        )
        judged = connection.execute(
            "SELECT merge_id, target_id, decision, reason FROM entity_merges "
            "WHERE source_id=? AND decision IN ('candidate','rejected')",
            (entity_id,),
        ).fetchall()
        skipped: set[str] = set()
        retry_ids: dict[str, int] = {}
        for merge_id, target_id, decision, reason in judged:
            if (
                str(decision) == "candidate"
                and str(reason or "") == "judge_unavailable"
            ):
                retry_ids.setdefault(str(target_id), int(merge_id))
            elif (
                str(decision) == "rejected" or str(reason or "") != "judge_unavailable"
            ):
                skipped.add(str(target_id))
        allowed = []
        for candidate in candidates:
            target = str(candidate["entity_id"])
            if target == entity_id or target in skipped:
                continue
            if _entity_blocked(connection, target):
                continue
            target_row = connection.execute(
                "SELECT metadata FROM entities WHERE entity_id=?", (target,)
            ).fetchone()
            if target_row is not None and parse_json_object(target_row[0]).get(
                "merged_into"
            ):
                continue
            if target in retry_ids:
                candidate = {**candidate, "existing_merge_id": retry_ids[target]}
            allowed.append(candidate)
        return allowed


async def resolve_entity_async(
    entity_ids: list[str],
    names: dict[str, str],
    kinds: dict[str, str],
    *,
    db_path: str | None = None,
) -> None:
    for entity_id in entity_ids:
        name = str(names.get(entity_id) or "").strip()
        if not name:
            continue
        try:
            candidates = await asyncio.to_thread(
                _load_merge_candidates, entity_id, name, db_path
            )
            for candidate in candidates:
                target = str(candidate["entity_id"])
                if target == entity_id:
                    continue
                allowed, blocked_reason = auto_merge_allowed(
                    name,
                    kinds.get(entity_id, ""),
                    candidate["name"],
                    candidate.get("kind", ""),
                )
                if not allowed:
                    await asyncio.to_thread(
                        record_merge_rejection,
                        entity_id,
                        target,
                        reason=blocked_reason or "invalid_target",
                        score=None,
                        db_path=db_path,
                    )
                    continue
                result = await judge_merge_candidate(
                    name,
                    kinds.get(entity_id, ""),
                    candidate["name"],
                    candidate.get("kind", ""),
                )
                if result is None:
                    await asyncio.to_thread(
                        record_merge_candidate,
                        entity_id,
                        target,
                        reason="judge_unavailable",
                        score=None,
                        db_path=db_path,
                    )
                    continue
                confidence = float(result.get("confidence") or 0.0)
                auto_confidence = config.yaml_value(
                    "memory.entityMerge.autoConfidence",
                    ENTITY_MERGE_AUTO_CONFIDENCE,
                )
                if result.get("same_entity") and confidence >= auto_confidence:
                    allowed, reason = auto_merge_allowed(
                        name,
                        kinds.get(entity_id, ""),
                        candidate["name"],
                        candidate.get("kind", ""),
                    )
                    if not allowed:
                        await asyncio.to_thread(
                            record_merge_rejection,
                            entity_id,
                            target,
                            reason=reason or "invalid_target",
                            score=confidence,
                            db_path=db_path,
                        )
                        continue
                    await asyncio.to_thread(
                        merge_entities,
                        entity_id,
                        target,
                        decision="auto",
                        reason=str(result.get("reason") or ""),
                        score=confidence,
                        db_path=db_path,
                        refresh_embedding=True,
                        mark_merge_id=candidate.get("existing_merge_id"),
                    )
                    break
                if not result.get("same_entity") and confidence >= auto_confidence:
                    await asyncio.to_thread(
                        record_merge_rejection,
                        entity_id,
                        target,
                        reason="not_same_entity",
                        score=confidence,
                        db_path=db_path,
                        metadata={"llm_reason": str(result.get("reason") or "")},
                    )
                    continue
                await asyncio.to_thread(
                    record_merge_candidate,
                    entity_id,
                    target,
                    reason=str(
                        result.get("reason")
                        or (
                            "low_confidence"
                            if result.get("same_entity")
                            else "uncertain"
                        )
                    ),
                    score=confidence,
                    db_path=db_path,
                    overwrite=True,
                )
        except Exception as e:  # noqa: BLE001 - resolution must not break writes
            logger.warning(f"[entity_merge] resolution failed for {name}: {e}")


def _candidate_kind(decision: str, reason: str) -> str:
    if decision != "candidate":
        return decision
    if reason in BLOCKED_MERGE_REASONS:
        return "blocked"
    if reason == "judge_unavailable":
        return "judge_unavailable"
    return "low_confidence"


def merge_candidate_summary(db_path: str | None = None) -> dict[str, Any]:
    path = _existing_db(db_path)
    with store.readonly_connect(path) as connection:
        rows = connection.execute(
            "SELECT decision, reason, COUNT(*) FROM entity_merges GROUP BY decision, reason"
        ).fetchall()
    summary: dict[str, Any] = {
        "candidates": 0,
        "low_confidence": 0,
        "judge_unavailable": 0,
        "blocked": 0,
        "rejected": 0,
        "auto": 0,
        "manual": 0,
        "approved": 0,
        "rollback": 0,
        "blocked_reasons": {},
    }
    for decision, reason, count in rows:
        decision_text = str(decision or "")
        reason_text = str(reason or "")
        total = int(count or 0)
        if decision_text == "candidate":
            summary["candidates"] += total
            if reason_text in BLOCKED_MERGE_REASONS:
                summary["blocked"] += total
                blocked = summary["blocked_reasons"]
                blocked[reason_text] = blocked.get(reason_text, 0) + total
            elif reason_text == "judge_unavailable":
                summary["judge_unavailable"] += total
            else:
                summary["low_confidence"] += total
        elif decision_text in summary:
            summary[decision_text] += total
    return summary


def list_merge_candidates(
    db_path: str | None = None,
    *,
    kind: str = "actionable",
    limit: int = 50,
    offset: int = 0,
    min_score: float | None = None,
    max_score: float | None = None,
    include_resolved: bool = False,
) -> dict[str, Any]:
    if kind not in (
        "actionable",
        "all",
        "low_confidence",
        "blocked",
        "judge_unavailable",
        "rejected",
    ):
        raise ValueError(f"unknown kind: {kind}")
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    blocked_reasons = sorted(BLOCKED_MERGE_REASONS)
    blocked_marks = ",".join("?" for _ in blocked_reasons)
    clauses: list[str] = []
    params: list[Any] = []
    if kind == "rejected":
        clauses.append("em.decision='rejected'")
    elif kind == "all":
        clauses.append("1=1" if include_resolved else "em.decision='candidate'")
    elif kind == "blocked":
        clauses.append(f"em.decision='candidate' AND em.reason IN ({blocked_marks})")
        params.extend(blocked_reasons)
    elif kind == "judge_unavailable":
        clauses.append("em.decision='candidate' AND em.reason='judge_unavailable'")
    else:
        clauses.append(
            f"em.decision='candidate' AND em.reason NOT IN ({blocked_marks})"
        )
        params.extend(blocked_reasons)
        if kind == "low_confidence":
            clauses.append("em.reason!='judge_unavailable'")
    if min_score is not None:
        clauses.append("em.score >= ?")
        params.append(float(min_score))
    if max_score is not None:
        clauses.append("em.score <= ?")
        params.append(float(max_score))
    where = " AND ".join(clauses)
    path = _existing_db(db_path)
    with store.readonly_connect(path) as connection:
        total = connection.execute(
            f"SELECT COUNT(*) FROM entity_merges em WHERE {where}", params
        ).fetchone()[0]
        rows = connection.execute(
            "SELECT em.merge_id, em.source_id, s.name, COALESCE(s.type,''), "
            "s.metadata, em.target_id, t.name, COALESCE(t.type,''), t.metadata, "
            "em.decision, em.reason, em.score, em.merged_at, em.metadata "
            "FROM entity_merges em "
            "LEFT JOIN entities s ON s.entity_id=em.source_id "
            "LEFT JOIN entities t ON t.entity_id=em.target_id "
            f"WHERE {where} ORDER BY (em.score IS NULL), em.score DESC, "
            "em.merge_id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        (
            merge_id,
            source_id,
            source_name,
            source_type,
            source_meta,
            target_id,
            target_name,
            target_type,
            target_meta,
            decision,
            reason,
            score,
            merged_at,
            raw_meta,
        ) = row
        decision_text = str(decision or "")
        reason_text = str(reason or "")
        items.append(
            {
                "merge_id": int(merge_id),
                "source_id": str(source_id),
                "source_name": str(source_name or ""),
                "source_type": str(source_type or ""),
                "source_merged": bool(
                    parse_json_object(source_meta).get("merged_into")
                ),
                "target_id": str(target_id),
                "target_name": str(target_name or ""),
                "target_type": str(target_type or ""),
                "target_merged": bool(
                    parse_json_object(target_meta).get("merged_into")
                ),
                "decision": decision_text,
                "reason": reason_text,
                "score": score,
                "merged_at": str(merged_at or ""),
                "kind": _candidate_kind(decision_text, reason_text),
                "metadata": parse_json_object(raw_meta),
            }
        )
    return {
        "items": items,
        "total": int(total),
        "limit": limit,
        "offset": offset,
        "kind": kind,
    }


def approve_merge_candidate(
    merge_id: int,
    *,
    reason: str = "",
    allow_blocked: bool = False,
    refresh_embedding: bool = True,
    db_path: str | None = None,
) -> dict[str, Any]:
    path = _existing_db(db_path)
    with store.connect(path) as connection:
        row = connection.execute(
            "SELECT source_id, target_id, reason, score FROM entity_merges "
            "WHERE merge_id=? AND decision='candidate'",
            (int(merge_id),),
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "merge_id": int(merge_id),
                "error": "candidate_not_found",
            }
        source, target, row_reason, score = (
            str(row[0]),
            str(row[1]),
            str(row[2] or ""),
            row[3],
        )
        if source == target:
            return {"ok": False, "merge_id": int(merge_id), "error": "same_entity"}
        source_row = connection.execute(
            "SELECT metadata FROM entities WHERE entity_id=?", (source,)
        ).fetchone()
        target_row = connection.execute(
            "SELECT metadata FROM entities WHERE entity_id=?", (target,)
        ).fetchone()
        if source_row is None or target_row is None:
            return {"ok": False, "merge_id": int(merge_id), "error": "entity_missing"}
        source_merged_into = str(
            parse_json_object(source_row[0]).get("merged_into") or ""
        )
        target_merged_into = str(
            parse_json_object(target_row[0]).get("merged_into") or ""
        )
        if target_merged_into or (source_merged_into and source_merged_into != target):
            return {"ok": False, "merge_id": int(merge_id), "error": "entity_merged"}
        if source_merged_into == target:
            meta_row = connection.execute(
                "SELECT metadata FROM entity_merges WHERE merge_id=? "
                "AND decision='candidate'",
                (int(merge_id),),
            ).fetchone()
            if meta_row is None:
                return {
                    "ok": False,
                    "merge_id": int(merge_id),
                    "error": "candidate_not_found",
                }
            meta = parse_json_object(meta_row[0])
            meta["approved_at"] = _now()
            connection.execute(
                "UPDATE entity_merges SET decision='approved', metadata=? "
                "WHERE merge_id=?",
                (json.dumps(meta, ensure_ascii=False), int(merge_id)),
            )
            connection.commit()
            return {
                "ok": True,
                "merge_id": int(merge_id),
                "source_id": source,
                "target_id": target,
                "decision": "manual",
                "mentions": 0,
                "edges": 0,
                "aliases": 0,
                "recovered": True,
            }
        blocked_reason = row_reason in BLOCKED_MERGE_REASONS
        target_blocked = _entity_blocked(connection, target)
        if (blocked_reason or target_blocked) and not allow_blocked:
            error = (
                "blocked_requires_flag" if blocked_reason else "anchor_requires_flag"
            )
            return {"ok": False, "merge_id": int(merge_id), "error": error}
    result = merge_entities(
        source,
        target,
        decision="manual",
        reason=reason or row_reason,
        score=score,
        db_path=path,
        refresh_embedding=refresh_embedding,
        allow_blocked_target=allow_blocked,
        mark_merge_id=int(merge_id),
    )
    with store.connect(path) as connection:
        source_row = connection.execute(
            "SELECT metadata FROM entities WHERE entity_id=?", (source,)
        ).fetchone()
        merged = (
            source_row is not None
            and str(parse_json_object(source_row[0]).get("merged_into") or "") == target
        )
        row = connection.execute(
            "SELECT decision FROM entity_merges WHERE merge_id=?",
            (int(merge_id),),
        ).fetchone()
        approved = row is not None and str(row[0]) == "approved"
        if not merged or not approved:
            return {
                "ok": False,
                "merge_id": int(merge_id),
                "error": "merge_failed",
                **result,
            }
    return {
        "ok": True,
        "merge_id": int(merge_id),
        "source_id": source,
        "target_id": target,
        "decision": "manual",
        **result,
    }


def reject_merge_candidate(
    merge_id: int,
    *,
    note: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    path = _existing_db(db_path)
    with store.connect(path) as connection:
        row = connection.execute(
            "SELECT metadata FROM entity_merges WHERE merge_id=? AND decision='candidate'",
            (int(merge_id),),
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "merge_id": int(merge_id),
                "error": "candidate_not_found",
            }
        meta = parse_json_object(row[0])
        meta["rejected_at"] = _now()
        if note:
            meta["note"] = str(note)
        connection.execute(
            "UPDATE entity_merges SET decision='rejected', metadata=? WHERE merge_id=?",
            (json.dumps(meta, ensure_ascii=False), int(merge_id)),
        )
        connection.commit()
    return {"ok": True, "merge_id": int(merge_id), "decision": "rejected"}


def reject_blocked_candidates(
    *,
    db_path: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    reasons = sorted(BLOCKED_MERGE_REASONS)
    marks = ",".join("?" for _ in reasons)
    path = _existing_db(db_path)
    if dry_run:
        with store.readonly_connect(path) as connection:
            rows = connection.execute(
                "SELECT reason, COUNT(*) FROM entity_merges WHERE decision='candidate' "
                f"AND reason IN ({marks}) GROUP BY reason",
                reasons,
            ).fetchall()
        counts = {str(reason): int(count) for reason, count in rows}
        return {
            "dry_run": True,
            "matched": sum(counts.values()),
            "updated": 0,
            "reasons": counts,
        }
    with store.connect(path) as connection:
        rows = connection.execute(
            "SELECT reason, COUNT(*) FROM entity_merges WHERE decision='candidate' "
            f"AND reason IN ({marks}) GROUP BY reason",
            reasons,
        ).fetchall()
        counts = {str(reason): int(count) for reason, count in rows}
        matched = sum(counts.values())
        if matched == 0:
            return {
                "dry_run": False,
                "matched": 0,
                "updated": 0,
                "reasons": counts,
            }
        rows = connection.execute(
            "SELECT merge_id, metadata FROM entity_merges WHERE decision='candidate' "
            f"AND reason IN ({marks})",
            reasons,
        ).fetchall()
        now = _now()
        for merge_id, raw_meta in rows:
            meta = parse_json_object(raw_meta)
            meta["rejected_at"] = now
            meta["note"] = "blocked_reason"
            connection.execute(
                "UPDATE entity_merges SET decision='rejected', metadata=? WHERE merge_id=?",
                (json.dumps(meta, ensure_ascii=False), merge_id),
            )
        connection.commit()
    return {
        "dry_run": False,
        "matched": matched,
        "updated": len(rows),
        "reasons": counts,
    }
