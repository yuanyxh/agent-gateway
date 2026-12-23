"""Shared anchor identity, resolution and fact loading helpers."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from agent_gateway.services.memory import entities as entity_store
from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store

SELF_ROLE = "self"
SELF_ENTITY_NAME = "self"
LEGACY_SELF_ENTITY_NAME = "用户"
SELF_ENTITY_ID = entity_store.entity_id(LEGACY_SELF_ENTITY_NAME)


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


def load_anchor_facts(
    connection: sqlite3.Connection, entity_id: str, now_dt: datetime
) -> tuple[list[dict[str, Any]], list[str], int, int]:
    facts: list[dict[str, Any]] = []
    evidence: list[str] = []
    unjudged_count = 0
    non_anchor_count = 0
    fact_rows = connection.execute(
        "SELECT me.edge_id, me.to_id, me.predicate, me.supports, "
        "me.contradicts, me.metadata, me.valid_from, e.name, me.category, "
        "me.slot, me.polarity, me.confidence, me.anchor_worthy, "
        "me.anchor_reason, me.functional FROM memory_edges me "
        "LEFT JOIN entities e ON e.entity_id=me.to_id "
        "WHERE me.from_id=? AND me.type='fact' AND me.valid_to IS NULL",
        (entity_id,),
    ).fetchall()
    for (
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
    ) in fact_rows:
        if not is_current(valid_from, None, now_dt):
            continue
        if anchor_worthy is None:
            unjudged_count += 1
            continue
        if int(anchor_worthy) != 1:
            non_anchor_count += 1
            continue
        ev = evidence_ids(metadata)
        for item in ev:
            if item not in evidence:
                evidence.append(item)
        facts.append(
            {
                "edge_id": int(edge_id),
                "predicate": str(predicate or ""),
                "object": (
                    SELF_ENTITY_NAME
                    if str(to_id) == SELF_ENTITY_ID
                    else str(to_name or to_id)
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
        )
    facts.sort(
        key=lambda item: fact_rules.profile_sort_key(
            confidence=item["confidence"],
            valid_from=item["valid_from"],
            supports=item["supports"],
            evidence_count=item["evidence_count"],
            edge_id=item["edge_id"],
        )
    )
    return facts, evidence, unjudged_count, non_anchor_count


def summary_facts(
    anchor_id: str, *, db_path: str | None = None
) -> list[dict[str, Any]]:
    with store.connect(db_path) as connection:
        row = resolve_anchor_row(connection, anchor_id, "")
        if row is None:
            return []
        now_dt = datetime.now().astimezone()
        facts, _evidence, _unjudged, _non_anchor = load_anchor_facts(
            connection, str(row[0]), now_dt
        )
    return [fact for fact in facts if int(fact.get("evidence_count") or 0) > 0]
