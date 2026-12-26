"""Shared anchor identity, resolution and fact loading helpers."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from agent_gateway.core.time_utils import parse_iso_utc
from agent_gateway.core.types import parse_json_object
from agent_gateway.services.memory import entities as entity_store
from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store

SELF_ROLE = "self"
SELF_ENTITY_NAME = "self"
LEGACY_SELF_ENTITY_NAME = "用户"
SELF_ENTITY_ID = entity_store.entity_id(LEGACY_SELF_ENTITY_NAME)
_SELF_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "agent-gateway/memory/self")


def is_shared_scope_id(scope_id: str) -> bool:
    scope = str(scope_id or "")
    return bool(scope) and not scope.startswith("personal:")


def legacy_self_entity_id(scope_id: str) -> str:
    return str(uuid.uuid5(_SELF_NAMESPACE, str(scope_id or "")))


def self_entity_id(scope_id: str, user_id: str = "") -> str:
    scope = str(scope_id or "")
    user = str(user_id or "").strip()
    if is_shared_scope_id(scope):
        if not user:
            from agent_gateway.core.principal import ScopeError

            raise ScopeError(
                "shared scope self identity requires a user_id", code="scope_forbidden"
            )
        return str(uuid.uuid5(_SELF_NAMESPACE, f"{scope}\x00{user}"))
    return legacy_self_entity_id(scope)


def self_entity_name(scope_id: str, user_id: str = "") -> str:
    if (
        str(scope_id or "")
        and str(user_id or "").strip()
        and is_shared_scope_id(scope_id)
    ):
        return f"{SELF_ENTITY_NAME}#{self_entity_id(scope_id, user_id)}"
    return SELF_ENTITY_NAME


def is_internal_self_name(name: object) -> bool:
    return str(name or "").strip().lower().startswith(f"{SELF_ENTITY_NAME}#")


def current_user_id(user_id: str = "", context: Any = None) -> str:
    explicit = str(user_id or "").strip()
    if explicit:
        return explicit
    from agent_gateway.core.scope import current_principal, current_scope_ref

    principal = current_principal()
    if principal is not None and str(principal.user_id or "").strip():
        return str(principal.user_id).strip()
    ref = current_scope_ref()
    if ref is not None and str(ref.user_id or "").strip():
        return str(ref.user_id).strip()
    if context is not None:
        return str(getattr(context, "user_id", "") or "").strip()
    from agent_gateway.core.tenant import current_tenant_context

    ctx = current_tenant_context()
    return str(getattr(ctx, "user_id", "") or "").strip() if ctx is not None else ""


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
        or is_internal_self_name(name)
        else str(name or "")
    )


def is_current(valid_from: Any, valid_to: Any, now_dt: datetime | None = None) -> bool:
    if valid_to not in (None, ""):
        return False
    start = parse_iso_utc(str(valid_from or "").strip())
    if start is None:
        return True
    current = now_dt or datetime.now().astimezone()
    return start <= current.astimezone(timezone.utc)


def resolve_anchor_row(
    connection: sqlite3.Connection,
    anchor: str,
    user_id: str,
    *,
    scope_filter: Any = None,
    scope_id: str | None = None,
) -> tuple[Any, ...] | None:
    text = str(anchor or "").strip()
    if not text:
        return None
    key = normalize_alias(text)
    clauses = ["a.status='active'"]
    clause_params: list[Any] = []
    alias_params: list[Any] = []
    allowed: list[str] = []
    if scope_filter is not None:
        allowed = list(scope_filter.readable_scope_ids)
    elif scope_id:
        allowed = [scope_id]
    from agent_gateway.core.scope import legacy_unscoped_visible

    legacy = legacy_unscoped_visible()
    clauses.append("a.role != 'legacy_self'")
    if allowed:
        marks = ",".join("?" for _ in allowed)
        if legacy:
            clauses.append(
                f"(a.scope_id IN ({marks}) OR (a.scope_id='' AND e.scope_id IN ({marks})))"
            )
            clause_params.extend(allowed)
            clause_params.extend(allowed)
            alias_scope = f"(ea.scope_id IN ({marks}) OR ea.scope_id='')"
        else:
            clauses.append(f"a.scope_id IN ({marks})")
            clause_params.extend(allowed)
            alias_scope = f"ea.scope_id IN ({marks})"
        alias_params.extend(allowed)
        self_user = str(user_id or "").strip()
        if self_user and any(is_shared_scope_id(item) for item in allowed):
            clauses.append(
                "(a.role<>? OR a.scope_id LIKE 'personal:%' OR a.scope_id='' "
                "OR (a.owner_user_id<>'' AND a.owner_user_id=?) "
                "OR (a.owner_user_id='' AND a.scope=?))"
            )
            clause_params.extend([SELF_ROLE, self_user, self_user])
    else:
        alias_scope = "1=1"
        if str(user_id or ""):
            clauses.append("(a.scope='' OR a.scope=?)")
            clause_params.append(str(user_id))
    entity_match = (
        "(a.scope_id='' OR e.scope_id='' OR a.scope_id=e.scope_id)"
        if legacy
        else "a.scope_id=e.scope_id"
    )
    sql = (
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.status, "
        "a.role, a.implicit, a.scope_id, a.owner_user_id, a.scope FROM anchors a "
        f"JOIN entities e ON e.entity_id=a.entity_id AND {entity_match} "
        f"WHERE {' AND '.join(clauses)} AND ("
        "a.entity_id=? OR e.name=? COLLATE NOCASE OR EXISTS ("
        "SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=a.entity_id "
        f"AND ea.alias_key=? AND (ea.scope='' OR ea.scope=?) AND {alias_scope})) "
        "ORDER BY CASE WHEN a.entity_id=? THEN 0 ELSE 1 END, "
        "a.priority DESC, a.use_count DESC, a.entity_id ASC LIMIT 1"
    )
    params = [
        *clause_params,
        text,
        text,
        key,
        str(user_id or ""),
        *alias_params,
        text,
    ]
    row: tuple[Any, ...] | None = connection.execute(sql, params).fetchone()
    if row is not None:
        row_scope = str(row[7] or "") if len(row) > 7 else ""
        role = str(row[5] or "") if len(row) > 5 else ""
        if (
            is_self_role(role)
            and is_shared_scope_id(row_scope)
            and str(user_id or "").strip()
        ):
            owner = str(row[8] or "") if len(row) > 8 else ""
            label = owner or (str(row[9] or "") if len(row) > 9 else "")
            if label and label != str(user_id).strip():
                return None
    return row


def evidence_ids(raw: Any) -> list[str]:
    meta = parse_json_object(raw)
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
            SELF_ENTITY_NAME
            if str(to_id) == SELF_ENTITY_ID or is_internal_self_name(to_name)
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
    connection: sqlite3.Connection,
    entity_id: str,
    now_dt: datetime,
    *,
    scope_id: str | None = None,
    scope_ids: Iterable[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], int, int]:
    facts: list[dict[str, Any]] = []
    evidence: list[str] = []
    unjudged_count = 0
    non_anchor_count = 0
    allowed = list(scope_ids) if scope_ids is not None else []
    from agent_gateway.core.scope import legacy_unscoped_visible

    legacy_tail = " OR me.scope_id=''" if legacy_unscoped_visible() else ""
    rows: list[tuple[Any, ...]]
    if allowed:
        marks = ",".join("?" for _ in allowed)
        sql = (
            _FACT_SQL.format(placeholders="?")
            + f" AND (me.scope_id IN ({marks}){legacy_tail})"
        )
        rows = connection.execute(sql, (entity_id, *allowed)).fetchall()
    elif scope_id is None:
        rows = connection.execute(
            _FACT_SQL.format(placeholders="?"), (entity_id,)
        ).fetchall()
    else:
        sql = _FACT_SQL.format(placeholders="?") + f" AND (me.scope_id=?{legacy_tail})"
        rows = connection.execute(sql, (entity_id, scope_id)).fetchall()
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


def _fact_scope_sql(
    column: str, scope_filter: Any = None, scope_id: str | None = None
) -> tuple[str, list[Any]]:
    allowed: list[str] = []
    if scope_filter is not None:
        allowed = list(scope_filter.readable_scope_ids)
    elif scope_id:
        allowed = [str(scope_id)]
    if not allowed:
        return "", []
    marks = ",".join("?" for _ in allowed)
    from agent_gateway.core.scope import legacy_unscoped_visible

    if legacy_unscoped_visible():
        return f" AND ({column} IN ({marks}) OR {column}='')", [*allowed]
    return f" AND {column} IN ({marks})", [*allowed]


def load_anchor_facts_batch(
    connection: sqlite3.Connection,
    entity_ids: Iterable[str],
    now_dt: datetime,
    *,
    scope_filter: Any = None,
    scope_id: str | None = None,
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
    scope_sql, scope_params = _fact_scope_sql("me.scope_id", scope_filter, scope_id)
    for start in range(0, len(ids), _BATCH_CHUNK):
        chunk = ids[start : start + _BATCH_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        rows: list[tuple[Any, ...]] = connection.execute(
            _FACT_SQL.format(placeholders=placeholders) + scope_sql,
            [*chunk, *scope_params],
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
    connection: sqlite3.Connection,
    tokens: list[str],
    *,
    scope_filter: Any = None,
    scope_id: str | None = None,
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
    allowed: list[str] = []
    if scope_filter is not None:
        allowed = list(scope_filter.readable_scope_ids)
    elif scope_id:
        allowed = [str(scope_id)]
    scope_sql = ""
    scope_params: list[object] = []
    if allowed:
        marks = ",".join("?" for _ in allowed)
        from agent_gateway.core.scope import legacy_unscoped_visible

        if legacy_unscoped_visible():
            scope_sql = (
                f" AND (a.scope_id IN ({marks}) OR (a.scope_id='' "
                f"AND (e.scope_id IN ({marks}) OR e.scope_id='')))"
            )
            scope_params = [*allowed, *allowed]
        else:
            scope_sql = f" AND a.scope_id IN ({marks})"
            scope_params = [*allowed]
    resolved_by_text: dict[str, str] = {}
    for start in range(0, len(texts), _RESOLVE_CHUNK):
        chunk = texts[start : start + _RESOLVE_CHUNK]
        values = ", ".join("(?, ?, ?, ?)" for _ in chunk)
        params: list[object] = []
        for index, text in enumerate(chunk):
            params.extend([index, text, normalize_alias(text), ""])
        params.extend(scope_params)
        rows = connection.execute(
            f"WITH tokens(tid, text, key, scope) AS (VALUES {values}) "
            "SELECT t.tid, a.entity_id FROM tokens t "
            "JOIN anchors a ON a.status='active' "
            "JOIN entities e ON e.entity_id=a.entity_id "
            "WHERE (a.entity_id=t.text OR e.name=t.text COLLATE NOCASE OR EXISTS ("
            "SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=a.entity_id "
            f"AND ea.alias_key=t.key AND (ea.scope='' OR ea.scope=t.scope))){scope_sql} "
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
    *,
    scope_filter: Any = None,
    scope_id: str | None = None,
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
    resolved = _resolve_active_ids(
        connection, tokens, scope_filter=scope_filter, scope_id=scope_id
    )
    loaded = load_anchor_facts_batch(
        connection,
        resolved.values(),
        now_dt,
        scope_filter=scope_filter,
        scope_id=scope_id,
    )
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
    from agent_gateway.core.scope import current_scope_filter

    tokens = list(anchor_ids)
    if not tokens:
        return {}
    now_dt = datetime.now().astimezone()
    scope_filter = current_scope_filter()
    with store.connect(db_path) as connection:
        return summary_facts_with_connection(
            connection, tokens, now_dt, scope_filter=scope_filter
        )


def summary_facts(
    anchor_id: str, *, db_path: str | None = None
) -> list[dict[str, Any]]:
    return summary_facts_batch([anchor_id], db_path=db_path).get(anchor_id, [])
