"""Shared anchor identity, resolution and fact loading helpers."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from agent_gateway.services.memory import entities as entity_store
from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store

SELF_ROLE = "self"
SELF_ENTITY_NAME = "self"
LEGACY_SELF_ENTITY_NAME = "用户"
SELF_ENTITY_ID = entity_store.entity_id(LEGACY_SELF_ENTITY_NAME)

_FACT_SQL = (
    "SELECT me.from_id, me.edge_id, me.to_id, me.predicate, me.supports, "
    "me.contradicts, me.metadata, me.valid_from, e.name, me.category, "
    "me.slot, me.polarity, me.confidence, me.anchor_worthy, "
    "me.anchor_reason, me.functional FROM memory_edges me "
    "LEFT JOIN entities e ON e.entity_id=me.to_id "
    "WHERE me.from_id IN ({placeholders}) AND me.type='fact' "
    "AND me.valid_to IS NULL"
)
_BATCH_CHUNK = 500
_RESOLVE_CHUNK = 200


def normalize_alias(text: str) -> str:
    return entity_store.normalize(text)


def is_reserved_self_name(name: str) -> bool:
    return normalize_alias(name) in {SELF_ENTITY_NAME, SELF_ROLE}


def is_self_role(value: Any) -> bool:
    return str(value or "").strip().lower() == SELF_ROLE


def is_self_entity(entity_id: str, *, role: str = "", implicit: bool = False) -> bool:
    return (
        str(entity_id or "") == SELF_ENTITY_ID or is_self_role(role) or bool(implicit)
    )


def display_name(
    entity_id: str, name: str, *, role: str = "", implicit: bool = False
) -> str:
    return (
        SELF_ENTITY_NAME
        if is_self_entity(entity_id, role=role, implicit=implicit)
        else str(name or "")
    )


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def is_current(valid_from: Any, valid_to: Any, now_dt: datetime | None = None) -> bool:
    if valid_to not in (None, ""):
        return False
    start = _parse_iso(valid_from)
    if start is None:
        return True
    current = now_dt or datetime.now().astimezone()
    return start.astimezone(timezone.utc) <= current.astimezone(timezone.utc)


def resolve_anchor_row(
    connection: sqlite3.Connection, anchor: str, user_id: str
) -> tuple[Any, ...] | None:
    text = str(anchor or "").strip()
    if not text:
        return None
    key = normalize_alias(text)
    row: tuple[Any, ...] | None = connection.execute(
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.status, "
        "a.role, a.implicit FROM anchors a "
        "JOIN entities e ON e.entity_id=a.entity_id WHERE a.status='active' AND ("
        "a.entity_id=? OR e.name=? COLLATE NOCASE OR EXISTS ("
        "SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=a.entity_id "
        "AND ea.alias_key=? AND (ea.scope='' OR ea.scope=?))) "
        "ORDER BY CASE WHEN a.entity_id=? THEN 0 ELSE 1 END, "
        "a.priority DESC, a.use_count DESC, a.entity_id ASC LIMIT 1",
        (text, text, key, str(user_id or ""), text),
    ).fetchone()
    return row


def json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        loaded = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def evidence_ids(raw: Any) -> list[str]:
    meta = json_dict(raw)
    items = meta.get("evidence")
    if not isinstance(items, list):
        return []
    return [str(item) for item in items if str(item)]


def _decode_fact_row(
    row: tuple[Any, ...], now_dt: datetime
) -> tuple[str, dict[str, Any] | None, list[str]]:
    (
        edge_id,
        to_id,
        predicate,
        supports,
        contradicts,
        metadata,
        valid_from,
        to_name,
        category,
        slot,
        polarity,
        confidence,
        anchor_worthy,
        anchor_reason,
        functional,
    ) = row
    if not is_current(valid_from, None, now_dt):
        return "skip", None, []
    if anchor_worthy is None:
        return "unjudged", None, []
    if int(anchor_worthy) != 1:
        return "non_anchor", None, []
    ev = evidence_ids(metadata)
    fact = {
        "edge_id": int(edge_id),
        "predicate": str(predicate or ""),
        "object": (
            SELF_ENTITY_NAME if str(to_id) == SELF_ENTITY_ID else str(to_name or to_id)
        ),
        "object_id": str(to_id),
        "supports": int(supports or 0),
        "contradicts": int(contradicts or 0),
        "confidence": confidence,
        "category": str(category or ""),
        "slot": str(slot or ""),
        "polarity": str(polarity or ""),
        "anchor_worthy": True,
        "anchor_reason": str(anchor_reason or ""),
        "functional": (bool(functional) if functional is not None else None),
        "evidence_count": len(ev),
        "valid_from": valid_from,
    }
    return "fact", fact, ev


def _sort_facts(facts: list[dict[str, Any]]) -> None:
    facts.sort(
        key=lambda item: fact_rules.profile_sort_key(
            confidence=item["confidence"],
            valid_from=item["valid_from"],
            supports=item["supports"],
            evidence_count=item["evidence_count"],
            edge_id=item["edge_id"],
        )
    )


def load_anchor_facts(
    connection: sqlite3.Connection, entity_id: str, now_dt: datetime
) -> tuple[list[dict[str, Any]], list[str], int, int]:
    facts: list[dict[str, Any]] = []
    evidence: list[str] = []
    unjudged_count = 0
    non_anchor_count = 0
    rows: list[tuple[Any, ...]] = connection.execute(
        _FACT_SQL.format(placeholders="?"), (entity_id,)
    ).fetchall()
    for row in rows:
        kind, fact, ev = _decode_fact_row(row[1:], now_dt)
        if kind == "unjudged":
            unjudged_count += 1
            continue
        if kind == "non_anchor":
            non_anchor_count += 1
            continue
        if fact is None:
            continue
        for item in ev:
            if item not in evidence:
                evidence.append(item)
        facts.append(fact)
    _sort_facts(facts)
    return facts, evidence, unjudged_count, non_anchor_count


def load_anchor_facts_batch(
    connection: sqlite3.Connection,
    entity_ids: Iterable[str],
    now_dt: datetime,
) -> dict[str, tuple[list[dict[str, Any]], list[str], int, int]]:
    ids: list[str] = []
    seen: set[str] = set()
    for raw in entity_ids:
        value = str(raw)
        if value and value not in seen:
            seen.add(value)
            ids.append(value)
    facts_by_id: dict[str, list[dict[str, Any]]] = {item: [] for item in ids}
    evidence_by_id: dict[str, list[str]] = {item: [] for item in ids}
    unjudged_by_id: dict[str, int] = {item: 0 for item in ids}
    non_anchor_by_id: dict[str, int] = {item: 0 for item in ids}
    if not ids:
        return {}
    for start in range(0, len(ids), _BATCH_CHUNK):
        chunk = ids[start : start + _BATCH_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        rows: list[tuple[Any, ...]] = connection.execute(
            _FACT_SQL.format(placeholders=placeholders), chunk
        ).fetchall()
        for row in rows:
            entity_id = str(row[0])
            kind, fact, ev = _decode_fact_row(row[1:], now_dt)
            if kind == "unjudged":
                unjudged_by_id[entity_id] += 1
                continue
            if kind == "non_anchor":
                non_anchor_by_id[entity_id] += 1
                continue
            if fact is None:
                continue
            evidence = evidence_by_id[entity_id]
            for item in ev:
                if item not in evidence:
                    evidence.append(item)
            facts_by_id[entity_id].append(fact)
    result: dict[str, tuple[list[dict[str, Any]], list[str], int, int]] = {}
    for entity_id in ids:
        facts = facts_by_id[entity_id]
        _sort_facts(facts)
        result[entity_id] = (
            facts,
            evidence_by_id[entity_id],
            unjudged_by_id[entity_id],
            non_anchor_by_id[entity_id],
        )
    return result


def _resolve_active_ids(
    connection: sqlite3.Connection, tokens: list[str]
) -> dict[str, str]:
    texts: list[str] = []
    seen: set[str] = set()
    for raw in tokens:
        text = str(raw or "").strip()
        if text and text not in seen:
            seen.add(text)
            texts.append(text)
    if not texts:
        return {}
    resolved_by_text: dict[str, str] = {}
    for start in range(0, len(texts), _RESOLVE_CHUNK):
        chunk = texts[start : start + _RESOLVE_CHUNK]
        values = ", ".join("(?, ?, ?, ?)" for _ in chunk)
        params: list[object] = []
        for index, text in enumerate(chunk):
            params.extend([index, text, normalize_alias(text), ""])
        rows = connection.execute(
            f"WITH tokens(tid, text, key, scope) AS (VALUES {values}) "
            "SELECT t.tid, a.entity_id FROM tokens t "
            "JOIN anchors a ON a.status='active' "
            "JOIN entities e ON e.entity_id=a.entity_id "
            "WHERE a.entity_id=t.text OR e.name=t.text COLLATE NOCASE OR EXISTS ("
            "SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=a.entity_id "
            "AND ea.alias_key=t.key AND (ea.scope='' OR ea.scope=t.scope)) "
            "ORDER BY t.tid ASC, CASE WHEN a.entity_id=t.text THEN 0 ELSE 1 END, "
            "a.priority DESC, a.use_count DESC, a.entity_id ASC",
            params,
        ).fetchall()
        for tid, entity_id in rows:
            text = chunk[int(tid)]
            if text not in resolved_by_text:
                resolved_by_text[text] = str(entity_id)
    resolved: dict[str, str] = {}
    for raw in tokens:
        text = str(raw or "").strip()
        entity_id = resolved_by_text.get(text)
        if entity_id is not None:
            resolved[str(raw)] = entity_id
    return resolved


def summary_facts_with_connection(
    connection: sqlite3.Connection,
    anchor_ids: Iterable[str],
    now_dt: datetime,
) -> dict[str, list[dict[str, Any]]]:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in anchor_ids:
        value = str(raw)
        if value not in seen:
            seen.add(value)
            tokens.append(value)
    if not tokens:
        return {}
    resolved = _resolve_active_ids(connection, tokens)
    loaded = load_anchor_facts_batch(connection, resolved.values(), now_dt)
    result: dict[str, list[dict[str, Any]]] = {}
    for token in tokens:
        entity_id = resolved.get(token)
        if entity_id is None:
            result[token] = []
            continue
        facts, _evidence, _unjudged, _non_anchor = loaded.get(entity_id, ([], [], 0, 0))
        result[token] = [
            fact for fact in facts if int(fact.get("evidence_count") or 0) > 0
        ]
    return result


def summary_facts_batch(
    anchor_ids: Iterable[str], *, db_path: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    tokens = list(anchor_ids)
    if not tokens:
        return {}
    now_dt = datetime.now().astimezone()
    with store.connect(db_path) as connection:
        return summary_facts_with_connection(connection, tokens, now_dt)


def summary_facts(
    anchor_id: str, *, db_path: str | None = None
) -> list[dict[str, Any]]:
    return summary_facts_batch([anchor_id], db_path=db_path).get(anchor_id, [])
