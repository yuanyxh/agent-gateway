"""Schema v13: attribute self entities/anchors/aliases to a concrete user."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from agent_gateway.services.memory import anchor_facts

# overfit-allow: legacy pre-role self-name compatibility for data cleanup (runtime self-repair)
_SELF_NAMES = {"self", "用户", "我", "user"}


def _personal_user(scope_id: str) -> str:
    scope = str(scope_id or "")
    if not scope.startswith("personal:"):
        return ""
    rest = scope[len("personal:") :]
    if ":" in rest:
        return rest.split(":", 1)[1].strip()
    return rest.strip()


def _is_self_entity(
    connection: sqlite3.Connection, entity_id: str, scope_id: str, name: str
) -> bool:
    if anchor_facts.is_reserved_self_name(name) or name.strip().lower() in _SELF_NAMES:
        return True
    legacy = connection.execute(
        "SELECT 1 FROM anchors WHERE entity_id=? AND scope_id=? AND role='legacy_self'",
        (entity_id, scope_id),
    ).fetchone()
    if legacy is not None:
        return False
    if entity_id in (
        anchor_facts.SELF_ENTITY_ID,
        anchor_facts.legacy_self_entity_id(scope_id),
    ):
        return True
    row = connection.execute(
        "SELECT 1 FROM anchors WHERE entity_id=? AND scope_id=? "
        "AND (role=? OR implicit=1)",
        (entity_id, scope_id, anchor_facts.SELF_ROLE),
    ).fetchone()
    return row is not None


def _evidence_users(
    connection: sqlite3.Connection, entity_id: str, scope_id: str
) -> set[str]:
    users: set[str] = set()
    rows = connection.execute(
        "SELECT n.metadata FROM entity_mentions em "
        "JOIN memory_nodes n ON n.node_id=em.memory_id "
        "WHERE em.entity_id=?",
        (entity_id,),
    ).fetchall()
    for (raw_meta,) in rows:
        try:
            meta = json.loads(raw_meta) if raw_meta else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        user = str(
            meta.get("projection_user_id")
            or meta.get("user_id")
            or meta.get("owner_user_id")
            or ""
        ).strip()
        if user:
            users.add(user)
    return users


def _candidate_users(
    connection: sqlite3.Connection, entity_id: str, scope_id: str, name: str
) -> set[str]:
    users: set[str] = set()
    for (label,) in connection.execute(
        "SELECT scope FROM anchors WHERE entity_id=? AND scope_id=?",
        (entity_id, scope_id),
    ):
        text = str(label or "").strip()
        if text and text != scope_id and not text.startswith("personal:"):
            users.add(text)
    for (alias_scope,) in connection.execute(
        "SELECT scope FROM entity_aliases WHERE entity_id=? AND scope_id=?",
        (entity_id, scope_id),
    ):
        text = str(alias_scope or "").strip()
        if text and text != scope_id and not text.startswith("personal:"):
            users.add(text)
    users.update(_evidence_users(connection, entity_id, scope_id))
    return users


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _merge_metadata(left: Any, right: Any) -> str:
    merged = _parse_json_object(left)
    extra = _parse_json_object(right)
    for key, value in extra.items():
        if key not in merged or merged[key] in (None, "", [], {}):
            merged[key] = value
            continue
        if (
            key == "evidence"
            and isinstance(merged[key], list)
            and isinstance(value, list)
        ):
            combined: list[Any] = []
            for item in [*merged[key], *value]:
                if item not in combined:
                    combined.append(item)
            merged[key] = combined
    return json.dumps(merged, ensure_ascii=False) if merged else ""


def _row_dict(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> dict[str, Any]:
    names = [item[0] for item in cursor.description or ()]
    return dict(zip(names, row, strict=True))


def _has_table(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _has_column(connection: sqlite3.Connection, table: str, column: str) -> bool:
    return _has_table(connection, table) and column in _columns(connection, table)


def _merge_mentions(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    cursor = connection.execute(
        "SELECT rowid, memory_id, role, confidence, created_at FROM entity_mentions "
        "WHERE entity_id=?",
        (old_id,),
    )
    for row in cursor.fetchall():
        rowid, memory_id, role, confidence, created_at = row
        existing = connection.execute(
            "SELECT rowid, confidence, created_at FROM entity_mentions "
            "WHERE entity_id=? AND memory_id=? AND role=?",
            (new_id, memory_id, role),
        ).fetchone()
        if existing is None:
            connection.execute(
                "UPDATE entity_mentions SET entity_id=? WHERE rowid=?",
                (new_id, rowid),
            )
            continue
        old_conf = float(confidence or 0.0)
        new_conf = float(existing[1] or 0.0)
        merged_created = min(
            [item for item in (str(existing[2] or ""), str(created_at or "")) if item]
            or [""]
        )
        connection.execute(
            "UPDATE entity_mentions SET confidence=?, created_at=? WHERE rowid=?",
            (max(old_conf, new_conf), merged_created, existing[0]),
        )
        connection.execute("DELETE FROM entity_mentions WHERE rowid=?", (rowid,))


_EDGE_COLUMNS = (
    "edge_id",
    "from_id",
    "to_id",
    "type",
    "predicate",
    "weight",
    "created_at",
    "metadata",
    "valid_from",
    "valid_to",
    "supports",
    "contradicts",
    "category",
    "slot",
    "polarity",
    "confidence",
    "anchor_worthy",
    "anchor_reason",
    "functional",
    "scope_id",
    "cross_scope",
)


def _merge_fact_embedding(
    connection: sqlite3.Connection, old_edge_id: int, target_edge_id: int
) -> None:
    if not _has_column(connection, "fact_embeddings", "edge_id"):
        return
    old_row = connection.execute(
        "SELECT 1 FROM fact_embeddings WHERE edge_id=?", (old_edge_id,)
    ).fetchone()
    if old_row is None:
        return
    target_row = connection.execute(
        "SELECT 1 FROM fact_embeddings WHERE edge_id=?", (target_edge_id,)
    ).fetchone()
    if target_row is None:
        connection.execute(
            "UPDATE fact_embeddings SET edge_id=? WHERE edge_id=?",
            (target_edge_id, old_edge_id),
        )
    else:
        connection.execute(
            "DELETE FROM fact_embeddings WHERE edge_id=?", (old_edge_id,)
        )


def _merge_edges(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    cursor = connection.execute(
        f"SELECT {', '.join(_EDGE_COLUMNS)} FROM memory_edges "
        "WHERE from_id=? OR to_id=?",
        (old_id, old_id),
    )
    for raw in cursor.fetchall():
        old = _row_dict(cursor, raw)
        new_from = new_id if old["from_id"] == old_id else old["from_id"]
        new_to = new_id if old["to_id"] == old_id else old["to_id"]
        existing_row = connection.execute(
            f"SELECT {', '.join(_EDGE_COLUMNS)} FROM memory_edges "
            "WHERE from_id=? AND to_id=? AND type=? AND predicate=? AND edge_id<>?",
            (new_from, new_to, old["type"], old["predicate"], old["edge_id"]),
        ).fetchone()
        if existing_row is None:
            connection.execute(
                "UPDATE memory_edges SET from_id=?, to_id=? WHERE edge_id=?",
                (new_from, new_to, old["edge_id"]),
            )
            continue
        existing = _row_dict(cursor, existing_row)
        supports = max(0, int(existing.get("supports") or 0)) + max(
            0, int(old.get("supports") or 0)
        )
        contradicts = max(0, int(existing.get("contradicts") or 0)) + max(
            0, int(old.get("contradicts") or 0)
        )
        weight = max(
            float(existing.get("weight") or 0.0), float(old.get("weight") or 0.0)
        )
        confidences = [
            float(value)
            for value in (existing.get("confidence"), old.get("confidence"))
            if value is not None
        ]
        confidence = max(confidences) if confidences else None
        valid_from_values = [
            str(value)
            for value in (existing.get("valid_from"), old.get("valid_from"))
            if value
        ]
        valid_from = min(valid_from_values) if valid_from_values else None
        active = existing.get("valid_to") in (None, "") or old.get("valid_to") in (
            None,
            "",
        )
        valid_to_ends = [
            str(value)
            for value in (existing.get("valid_to"), old.get("valid_to"))
            if value
        ]
        valid_to = None if active else (max(valid_to_ends) if valid_to_ends else None)
        anchor_worthy = (
            existing.get("anchor_worthy")
            if existing.get("anchor_worthy") is not None
            else old.get("anchor_worthy")
        )
        category = str(existing.get("category") or "")
        if not category or category == "other":
            category = str(old.get("category") or category)
        functional = (
            existing.get("functional")
            if existing.get("functional") is not None
            else old.get("functional")
        )
        connection.execute(
            "UPDATE memory_edges SET supports=?, contradicts=?, weight=?, "
            "confidence=?, metadata=?, valid_from=?, valid_to=?, "
            "anchor_worthy=?, anchor_reason=?, category=?, slot=?, polarity=?, "
            "functional=?, scope_id=?, cross_scope=?, created_at=? "
            "WHERE edge_id=?",
            (
                supports,
                contradicts,
                weight,
                confidence,
                _merge_metadata(existing.get("metadata"), old.get("metadata")),
                valid_from,
                valid_to,
                anchor_worthy,
                str(existing.get("anchor_reason") or old.get("anchor_reason") or ""),
                category,
                str(existing.get("slot") or old.get("slot") or ""),
                str(existing.get("polarity") or old.get("polarity") or ""),
                functional,
                str(existing.get("scope_id") or old.get("scope_id") or ""),
                max(
                    int(existing.get("cross_scope") or 0),
                    int(old.get("cross_scope") or 0),
                ),
                min(
                    str(existing.get("created_at") or ""),
                    str(old.get("created_at") or ""),
                )
                or str(existing.get("created_at") or old.get("created_at") or ""),
                existing["edge_id"],
            ),
        )
        _merge_fact_embedding(connection, int(old["edge_id"]), int(existing["edge_id"]))
        connection.execute(
            "DELETE FROM memory_edges WHERE edge_id=?", (old["edge_id"],)
        )


def _merge_anchors(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    cursor = connection.execute(
        "SELECT rowid, entity_id, kind, scope, priority, status, protected, "
        "implicit, role, use_count, last_used_at, embedding, embedding_model, "
        "created_at, updated_at, metadata, scope_id, owner_user_id FROM anchors "
        "WHERE entity_id=?",
        (old_id,),
    )
    for raw in cursor.fetchall():
        old = _row_dict(cursor, raw)
        existing_row = connection.execute(
            "SELECT rowid, entity_id, kind, scope, priority, status, protected, "
            "implicit, role, use_count, last_used_at, embedding, embedding_model, "
            "created_at, updated_at, metadata, scope_id, owner_user_id FROM anchors "
            "WHERE entity_id=? AND scope_id=? AND owner_user_id=?",
            (new_id, old["scope_id"], old["owner_user_id"]),
        ).fetchone()
        if existing_row is None:
            connection.execute(
                "UPDATE anchors SET entity_id=? WHERE rowid=?",
                (new_id, old["rowid"]),
            )
            continue
        existing = _row_dict(cursor, existing_row)
        use_old_embedding = existing.get("embedding") is None and (
            old.get("embedding") is not None
        )
        embedding = (
            old.get("embedding") if use_old_embedding else existing.get("embedding")
        )
        embedding_model = (
            old.get("embedding_model")
            if use_old_embedding
            else existing.get("embedding_model")
        )
        if not use_old_embedding and not existing.get("embedding_model"):
            embedding_model = old.get("embedding_model") or embedding_model
        statuses = (str(existing.get("status") or ""), str(old.get("status") or ""))
        status = "active" if "active" in statuses else (statuses[0] or statuses[1])
        created_values = [
            str(item)
            for item in (existing.get("created_at"), old.get("created_at"))
            if item
        ]
        updated_values = [
            str(item)
            for item in (existing.get("updated_at"), old.get("updated_at"))
            if item
        ]
        used_values = [
            str(item)
            for item in (existing.get("last_used_at"), old.get("last_used_at"))
            if item
        ]
        connection.execute(
            "UPDATE anchors SET kind=?, scope=?, priority=?, status=?, protected=?, "
            "implicit=?, role=?, use_count=?, last_used_at=?, embedding=?, "
            "embedding_model=?, created_at=?, updated_at=?, metadata=? "
            "WHERE rowid=?",
            (
                str(existing.get("kind") or old.get("kind") or ""),
                str(existing.get("scope") or old.get("scope") or ""),
                max(int(existing.get("priority") or 0), int(old.get("priority") or 0)),
                status,
                max(
                    int(existing.get("protected") or 0),
                    int(old.get("protected") or 0),
                ),
                max(
                    int(existing.get("implicit") or 0),
                    int(old.get("implicit") or 0),
                ),
                str(existing.get("role") or old.get("role") or ""),
                int(existing.get("use_count") or 0) + int(old.get("use_count") or 0),
                max(used_values) if used_values else None,
                embedding,
                embedding_model,
                min(created_values) if created_values else "",
                max(updated_values) if updated_values else "",
                _merge_metadata(existing.get("metadata"), old.get("metadata")),
                existing["rowid"],
            ),
        )
        connection.execute("DELETE FROM anchors WHERE rowid=?", (old["rowid"],))


def _merge_aliases(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    cursor = connection.execute(
        "SELECT rowid, alias_key, scope, entity_id, alias, created_at, role, "
        "source, scope_id, owner_user_id FROM entity_aliases WHERE entity_id=?",
        (old_id,),
    )
    for raw in cursor.fetchall():
        old = _row_dict(cursor, raw)
        existing_row = connection.execute(
            "SELECT rowid, alias_key, scope, entity_id, alias, created_at, role, "
            "source, scope_id, owner_user_id FROM entity_aliases "
            "WHERE alias_key=? AND scope=? AND scope_id=? AND owner_user_id=? "
            "AND rowid<>?",
            (
                old["alias_key"],
                old["scope"],
                old["scope_id"],
                old["owner_user_id"],
                old["rowid"],
            ),
        ).fetchone()
        if existing_row is None:
            connection.execute(
                "UPDATE entity_aliases SET entity_id=? WHERE rowid=?",
                (new_id, old["rowid"]),
            )
            continue
        existing = _row_dict(cursor, existing_row)
        created_values = [
            str(item)
            for item in (existing.get("created_at"), old.get("created_at"))
            if item
        ]
        connection.execute(
            "UPDATE entity_aliases SET entity_id=?, alias=?, created_at=?, role=?, "
            "source=? WHERE rowid=?",
            (
                new_id,
                str(existing.get("alias") or old.get("alias") or ""),
                min(created_values) if created_values else "",
                str(existing.get("role") or old.get("role") or ""),
                str(existing.get("source") or old.get("source") or ""),
                existing["rowid"],
            ),
        )
        connection.execute("DELETE FROM entity_aliases WHERE rowid=?", (old["rowid"],))


def _merge_anchor_summaries(
    connection: sqlite3.Connection, old_id: str, new_id: str
) -> None:
    if not _has_table(connection, "anchor_summaries"):
        return
    cursor = connection.execute(
        "SELECT rowid, anchor_id, lang, content, facts_snapshot, facts_hash, model, "
        "prompt_sha256, fact_count, status, last_error, attempts, next_retry_at, "
        "updated_at, scope_id FROM anchor_summaries WHERE anchor_id=?",
        (old_id,),
    )
    for raw in cursor.fetchall():
        old = _row_dict(cursor, raw)
        existing_row = connection.execute(
            "SELECT rowid, anchor_id, lang, content, facts_snapshot, facts_hash, "
            "model, prompt_sha256, fact_count, status, last_error, attempts, "
            "next_retry_at, updated_at, scope_id FROM anchor_summaries "
            "WHERE anchor_id=? AND scope_id=? AND lang=?",
            (new_id, old["scope_id"], old["lang"]),
        ).fetchone()
        if existing_row is None:
            connection.execute(
                "UPDATE anchor_summaries SET anchor_id=? WHERE rowid=?",
                (new_id, old["rowid"]),
            )
            continue
        existing = _row_dict(cursor, existing_row)
        status = str(existing.get("status") or "")
        if status != "ok" and str(old.get("status") or "") == "ok":
            status = "ok"
        updated_values = [
            str(item)
            for item in (existing.get("updated_at"), old.get("updated_at"))
            if item
        ]
        connection.execute(
            "UPDATE anchor_summaries SET content=?, facts_snapshot=?, facts_hash=?, "
            "model=?, prompt_sha256=?, fact_count=?, status=?, last_error=?, "
            "attempts=?, next_retry_at=?, updated_at=? WHERE rowid=?",
            (
                str(existing.get("content") or old.get("content") or ""),
                str(existing.get("facts_snapshot") or "")
                if str(existing.get("facts_snapshot") or "") not in ("", "[]")
                else str(old.get("facts_snapshot") or "[]"),
                str(existing.get("facts_hash") or old.get("facts_hash") or ""),
                str(existing.get("model") or old.get("model") or ""),
                str(existing.get("prompt_sha256") or old.get("prompt_sha256") or ""),
                max(
                    int(existing.get("fact_count") or 0),
                    int(old.get("fact_count") or 0),
                ),
                status or str(old.get("status") or "ok"),
                str(existing.get("last_error") or old.get("last_error") or ""),
                max(
                    int(existing.get("attempts") or 0),
                    int(old.get("attempts") or 0),
                ),
                existing.get("next_retry_at") or old.get("next_retry_at"),
                max(updated_values) if updated_values else "",
                existing["rowid"],
            ),
        )
        connection.execute(
            "DELETE FROM anchor_summaries WHERE rowid=?", (old["rowid"],)
        )


def _move_entity_merges(
    connection: sqlite3.Connection, old_id: str, new_id: str
) -> None:
    for table, unique_candidate in (
        ("entity_merges", True),
        ("entity_merge_proposals", False),
    ):
        if not _has_table(connection, table):
            continue
        rows = connection.execute(
            f"SELECT rowid, source_id, target_id FROM {table} "
            "WHERE source_id=? OR target_id=?",
            (old_id, old_id),
        ).fetchall()
        for rowid, source_id, target_id in rows:
            new_source = new_id if source_id == old_id else source_id
            new_target = new_id if target_id == old_id else target_id
            if unique_candidate:
                duplicate = connection.execute(
                    "SELECT rowid FROM entity_merges "
                    "WHERE source_id=? AND target_id=? AND decision='candidate' "
                    "AND rowid<>?",
                    (new_source, new_target, rowid),
                ).fetchone()
                decision = connection.execute(
                    "SELECT decision FROM entity_merges WHERE rowid=?", (rowid,)
                ).fetchone()
                if duplicate is not None and decision and decision[0] == "candidate":
                    connection.execute(
                        "DELETE FROM entity_merges WHERE rowid=?", (rowid,)
                    )
                    continue
            connection.execute(
                f"UPDATE {table} SET source_id=?, target_id=? WHERE rowid=?",
                (new_source, new_target, rowid),
            )


def _merge_entities(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    old_row = connection.execute(
        "SELECT type, aliases, metadata, created_at, updated_at FROM entities "
        "WHERE entity_id=?",
        (old_id,),
    ).fetchone()
    if old_row is None:
        return
    target = connection.execute(
        "SELECT aliases, type, metadata, created_at, updated_at FROM entities "
        "WHERE entity_id=?",
        (new_id,),
    ).fetchone()
    if target is None:
        connection.execute(
            "UPDATE entities SET entity_id=? WHERE entity_id=?", (new_id, old_id)
        )
        return
    try:
        target_aliases = json.loads(target[0]) if target[0] else []
    except (TypeError, ValueError):
        target_aliases = []
    try:
        old_aliases = json.loads(old_row[1]) if old_row[1] else []
    except (TypeError, ValueError):
        old_aliases = []
    merged_aliases: list[Any] = []
    for item in [*(target_aliases or []), *(old_aliases or [])]:
        if item not in merged_aliases:
            merged_aliases.append(item)
    created_values = [str(item) for item in (target[3], old_row[3]) if item]
    updated_values = [str(item) for item in (target[4], old_row[4]) if item]
    connection.execute(
        "UPDATE entities SET type=?, aliases=?, metadata=?, created_at=?, "
        "updated_at=? WHERE entity_id=?",
        (
            str(target[1] or old_row[0] or ""),
            json.dumps(merged_aliases, ensure_ascii=False),
            _merge_metadata(target[2], old_row[2]),
            min(created_values) if created_values else "",
            max(updated_values) if updated_values else "",
            new_id,
        ),
    )
    connection.execute("DELETE FROM entities WHERE entity_id=?", (old_id,))


def _move_entity_references(
    connection: sqlite3.Connection,
    old_id: str,
    new_id: str,
    *,
    user_id: str,
    scope_id: str,
) -> None:
    # Normalize shared self attribution before merging so composite keys line up.
    connection.execute(
        "UPDATE anchors SET owner_user_id=?, "
        "scope=CASE WHEN scope='' THEN ? ELSE scope END "
        "WHERE entity_id=? AND scope_id=?",
        (user_id, user_id, old_id, scope_id),
    )
    connection.execute(
        "UPDATE anchors SET owner_user_id=?, "
        "scope=CASE WHEN scope='' THEN ? ELSE scope END "
        "WHERE entity_id=? AND scope_id=? AND owner_user_id=''",
        (user_id, user_id, new_id, scope_id),
    )
    connection.execute(
        "UPDATE entity_aliases SET owner_user_id=?, "
        "scope=CASE WHEN scope='' THEN ? ELSE scope END "
        "WHERE entity_id=? AND scope_id=?",
        (user_id, user_id, old_id, scope_id),
    )
    connection.execute(
        "UPDATE entity_aliases SET owner_user_id=?, "
        "scope=CASE WHEN scope='' THEN ? ELSE scope END "
        "WHERE entity_id=? AND scope_id=? AND owner_user_id=''",
        (user_id, user_id, new_id, scope_id),
    )
    _merge_mentions(connection, old_id, new_id)
    _merge_edges(connection, old_id, new_id)
    _merge_anchors(connection, old_id, new_id)
    _merge_aliases(connection, old_id, new_id)
    _merge_anchor_summaries(connection, old_id, new_id)
    _move_entity_merges(connection, old_id, new_id)
    _merge_entities(connection, old_id, new_id)


def _rebuild_shared_self(
    connection: sqlite3.Connection,
    old_id: str,
    scope_id: str,
    user_id: str,
    now: str,
) -> bool:
    new_id = anchor_facts.self_entity_id(scope_id, user_id)
    if new_id == old_id:
        connection.execute(
            "UPDATE entities SET owner_user_id=?, name=? WHERE entity_id=?",
            (user_id, anchor_facts.self_entity_name(scope_id, user_id), old_id),
        )
        connection.execute(
            "UPDATE anchors SET owner_user_id=?, scope=? WHERE entity_id=? AND scope_id=?",
            (user_id, user_id, old_id, scope_id),
        )
        connection.execute(
            "UPDATE entity_aliases SET owner_user_id=?, scope=CASE WHEN scope='' THEN ? ELSE scope END "
            "WHERE entity_id=? AND scope_id=?",
            (user_id, user_id, old_id, scope_id),
        )
        return True
    _move_entity_references(
        connection, old_id, new_id, user_id=user_id, scope_id=scope_id
    )
    canonical_name = anchor_facts.self_entity_name(scope_id, user_id)
    connection.execute(
        "UPDATE entities SET owner_user_id=?, name=?, updated_at=? WHERE entity_id=?",
        (user_id, canonical_name, now, new_id),
    )
    connection.execute(
        "UPDATE anchors SET owner_user_id=?, scope=? WHERE entity_id=? AND scope_id=?",
        (user_id, user_id, new_id, scope_id),
    )
    connection.execute(
        "UPDATE entity_aliases SET owner_user_id=?, "
        "scope=CASE WHEN scope='' THEN ? ELSE scope END "
        "WHERE entity_id=? AND scope_id=?",
        (user_id, user_id, new_id, scope_id),
    )
    return True


def _degrade_legacy_self(
    connection: sqlite3.Connection, entity_id: str, scope_id: str, now: str
) -> None:
    connection.execute(
        "UPDATE anchors SET role='legacy_self', implicit=0, scope='', updated_at=? "
        "WHERE entity_id=? AND scope_id=? AND role=?",
        (now, entity_id, scope_id, anchor_facts.SELF_ROLE),
    )
    connection.execute(
        "UPDATE anchors SET role='legacy_self', implicit=0, scope='', updated_at=? "
        "WHERE entity_id=? AND scope_id=? AND implicit=1 AND role=''",
        (now, entity_id, scope_id),
    )
    connection.execute(
        "UPDATE entities SET name=CASE WHEN lower(name) IN ('self','用户','我','user') "
        "THEN 'self#legacy:' || entity_id ELSE name END WHERE entity_id=?",
        (entity_id,),
    )


def _assert_integrity(
    connection: sqlite3.Connection, moved: list[tuple[str, str]]
) -> None:
    for old_id, new_id in moved:
        for table, column in (
            ("entity_mentions", "entity_id"),
            ("anchors", "entity_id"),
            ("entity_aliases", "entity_id"),
            ("anchor_summaries", "anchor_id"),
            ("memory_edges", "from_id"),
            ("memory_edges", "to_id"),
        ):
            if not _has_table(connection, table):
                continue
            remaining = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column}=?", (old_id,)
            ).fetchone()[0]
            if int(remaining) > 0:
                raise RuntimeError(
                    f"v13 migration left {remaining} {table} rows on {old_id}"
                )
        exists = connection.execute(
            "SELECT 1 FROM entities WHERE entity_id=?", (new_id,)
        ).fetchone()
        if exists is None:
            raise RuntimeError(f"v13 migration lost target entity {new_id}")


def _metadata_is_tombstone(raw: Any) -> bool:
    return bool(str(_parse_json_object(raw).get("merged_into") or "").strip())


def _canonical_self_name(scope_id: str, user_id: str) -> str:
    shared = anchor_facts.is_shared_scope_id(scope_id)
    return anchor_facts.self_entity_name(scope_id, user_id if shared else "")


def _dedupe_owner_rows(
    connection: sqlite3.Connection,
    entity_id: str,
    scope_id: str,
    user_id: str,
    now: str,
) -> int:
    """Converge owner_user_id='' duplicates of one entity onto ``user_id``."""
    changed = 0
    anchor_rows = connection.execute(
        "SELECT rowid FROM anchors WHERE entity_id=? AND scope_id=? "
        "AND owner_user_id<>?",
        (entity_id, scope_id, user_id),
    ).fetchall()
    for (rowid,) in anchor_rows:
        sentinel = f"__v13_self_owner__{rowid}__"
        connection.execute(
            "UPDATE anchors SET entity_id=?, owner_user_id=?, "
            "scope=CASE WHEN scope='' THEN ? ELSE scope END, updated_at=? "
            "WHERE rowid=?",
            (sentinel, user_id, user_id, now, rowid),
        )
        _merge_anchors(connection, sentinel, entity_id)
        changed += 1
    alias_rows = connection.execute(
        "SELECT rowid, alias_key, scope, alias, created_at, role, source "
        "FROM entity_aliases WHERE entity_id=? AND scope_id=? "
        "AND owner_user_id<>?",
        (entity_id, scope_id, user_id),
    ).fetchall()
    for row in alias_rows:
        rowid, alias_key, alias_scope, alias, created_at, role, source = row
        existing = connection.execute(
            "SELECT rowid, alias, created_at, role, source FROM entity_aliases "
            "WHERE alias_key=? AND scope=? AND scope_id=? AND owner_user_id=?",
            (alias_key, alias_scope, scope_id, user_id),
        ).fetchone()
        if existing is None:
            connection.execute(
                "UPDATE entity_aliases SET owner_user_id=? WHERE rowid=?",
                (user_id, rowid),
            )
        else:
            created_values = [str(item) for item in (existing[2], created_at) if item]
            connection.execute(
                "UPDATE entity_aliases SET alias=?, created_at=?, role=?, source=? "
                "WHERE rowid=?",
                (
                    str(existing[1] or alias or ""),
                    min(created_values) if created_values else "",
                    str(existing[3] or role or ""),
                    str(existing[4] or source or ""),
                    existing[0],
                ),
            )
            connection.execute("DELETE FROM entity_aliases WHERE rowid=?", (rowid,))
        changed += 1
    return changed


def _dedupe_alias_scopes(
    connection: sqlite3.Connection,
    entity_id: str,
    scope_id: str,
    user_id: str,
) -> int:
    """Drop unscoped alias duplicates when the user-scoped twin already exists."""
    changed = 0
    rows = connection.execute(
        "SELECT rowid, alias_key FROM entity_aliases WHERE entity_id=? "
        "AND scope_id=? AND owner_user_id=? AND scope=''",
        (entity_id, scope_id, user_id),
    ).fetchall()
    for rowid, alias_key in rows:
        existing = connection.execute(
            "SELECT rowid FROM entity_aliases WHERE alias_key=? AND scope=? "
            "AND scope_id=? AND owner_user_id=?",
            (alias_key, user_id, scope_id, user_id),
        ).fetchone()
        if existing is None:
            connection.execute(
                "UPDATE entity_aliases SET scope=? WHERE rowid=?",
                (user_id, rowid),
            )
        else:
            connection.execute("DELETE FROM entity_aliases WHERE rowid=?", (rowid,))
        changed += 1
    return changed


def _rewrite_merged_targets(
    connection: sqlite3.Connection,
    moved: dict[str, str],
    now: str,
) -> int:
    if not moved:
        return 0
    changed = 0
    rows = connection.execute(
        "SELECT entity_id, metadata FROM entities "
        "WHERE metadata IS NOT NULL AND metadata<>''"
    ).fetchall()
    for entity_id, raw in rows:
        meta = _parse_json_object(raw)
        target = str(meta.get("merged_into") or "")
        if target not in moved:
            continue
        meta["merged_into"] = moved[target]
        connection.execute(
            "UPDATE entities SET metadata=?, updated_at=? WHERE entity_id=?",
            (json.dumps(meta, ensure_ascii=False), now, str(entity_id)),
        )
        changed += 1
    anchor_rows = connection.execute(
        "SELECT rowid, metadata FROM anchors "
        "WHERE metadata IS NOT NULL AND metadata<>''"
    ).fetchall()
    for rowid, raw in anchor_rows:
        meta = _parse_json_object(raw)
        target = str(meta.get("merged_into") or "")
        if target not in moved:
            continue
        meta["merged_into"] = moved[target]
        connection.execute(
            "UPDATE anchors SET metadata=?, updated_at=? WHERE rowid=?",
            (json.dumps(meta, ensure_ascii=False), now, int(rowid)),
        )
        changed += 1
    return changed


def _reconcile_candidates(
    connection: sqlite3.Connection,
    scope_id: str,
    user_id: str,
    canonical: str,
) -> list[tuple[Any, ...]]:
    shared = anchor_facts.is_shared_scope_id(scope_id)
    select = (
        "SELECT e.entity_id, e.name, e.metadata FROM entities e WHERE e.scope_id=? AND "
    )
    rows: dict[str, tuple[Any, ...]] = {}
    queries: list[tuple[str, tuple[Any, ...]]] = [
        (
            select + "e.entity_id=?",
            (scope_id, canonical),
        ),
    ]
    if shared:
        queries.append(
            (
                select + "e.entity_id IN (?, ?) AND e.owner_user_id=?",
                (
                    scope_id,
                    anchor_facts.SELF_ENTITY_ID,
                    anchor_facts.legacy_self_entity_id(scope_id),
                    user_id,
                ),
            )
        )
    else:
        queries.append(
            (
                select + "e.entity_id IN (?, ?, ?)",
                (
                    scope_id,
                    canonical,
                    anchor_facts.SELF_ENTITY_ID,
                    anchor_facts.legacy_self_entity_id(scope_id),
                ),
            )
        )
        names = sorted(_SELF_NAMES)
        marks = ",".join("?" for _ in names)
        queries.append(
            (
                select + f"lower(trim(e.name)) IN ({marks})",
                (scope_id, *names),
            )
        )
    owner_clause = "a.owner_user_id=?" if shared else "a.owner_user_id IN (?, '')"
    queries.append(
        (
            select + "e.entity_id IN (SELECT a.entity_id FROM anchors a "
            "WHERE a.scope_id=? AND "
            + owner_clause
            + " AND (a.role=? OR (a.implicit=1 AND a.role='')))",
            (scope_id, scope_id, user_id, anchor_facts.SELF_ROLE),
        )
    )
    for sql, params in queries:
        for row in connection.execute(sql, params).fetchall():
            rows.setdefault(str(row[0]), row)
    result: list[tuple[Any, ...]] = []
    for row in rows.values():
        entity_id, name, _metadata = row
        if str(name or "").strip().lower().startswith("self#legacy:"):
            continue
        degraded = connection.execute(
            "SELECT 1 FROM anchors WHERE entity_id=? AND scope_id=? "
            "AND role='legacy_self' LIMIT 1",
            (entity_id, scope_id),
        ).fetchone()
        if degraded is not None:
            continue
        result.append(row)
    return result


def reconcile_self_scope(
    connection: sqlite3.Connection,
    scope_id: str,
    user_id: str,
    *,
    now: str | None = None,
) -> dict[str, int]:
    """Merge a scope's legacy self entities/rows onto the canonical self id.

    Idempotent: a healthy scope returns zero counts without touching rows.
    """
    scope = str(scope_id or "")
    user = str(user_id or "").strip()
    stats = {"updated": 0, "rebuilt": 0, "legacy": 0}
    if (
        not scope
        or not user
        or not _has_column(connection, "entities", "owner_user_id")
    ):
        return stats
    now_text = now or datetime.now().isoformat()
    canonical = anchor_facts.self_entity_id(scope, user)
    canonical_name = _canonical_self_name(scope, user)
    connection.execute("SAVEPOINT reconcile_self_v13")
    try:
        rows = _reconcile_candidates(connection, scope, user, canonical)
        legacy_ids: list[str] = []
        moved: dict[str, str] = {}
        for entity_id, name, metadata in rows:
            eid = str(entity_id)
            if eid == canonical:
                continue
            if _metadata_is_tombstone(metadata):
                continue
            legacy_ids.append(eid)
        _dedupe_owner_rows(connection, canonical, scope, user, now_text)
        for old_id in legacy_ids:
            _dedupe_owner_rows(connection, old_id, scope, user, now_text)
            _dedupe_alias_scopes(connection, old_id, scope, user)
            _move_entity_references(
                connection, old_id, canonical, user_id=user, scope_id=scope
            )
            moved[old_id] = canonical
            stats["updated"] += 1
            stats["rebuilt"] += 1
        _dedupe_owner_rows(connection, canonical, scope, user, now_text)
        while True:
            conflict = connection.execute(
                "SELECT entity_id, metadata FROM entities WHERE scope_id=? "
                "AND name=? AND owner_user_id=? AND entity_id<>?",
                (scope, canonical_name, user, canonical),
            ).fetchone()
            if conflict is None:
                break
            conflict_id = str(conflict[0])
            if _metadata_is_tombstone(conflict[1]):
                connection.execute(
                    "UPDATE entities SET name=?, updated_at=? WHERE entity_id=?",
                    (f"merged:{conflict_id}", now_text, conflict_id),
                )
                continue
            _dedupe_owner_rows(connection, conflict_id, scope, user, now_text)
            _move_entity_references(
                connection,
                conflict_id,
                canonical,
                user_id=user,
                scope_id=scope,
            )
            moved[conflict_id] = canonical
            stats["updated"] += 1
            stats["rebuilt"] += 1
        existing = connection.execute(
            "SELECT 1 FROM entities WHERE entity_id=?", (canonical,)
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, ?, 'person', '[]', '{}', ?, ?, ?, ?)",
                (canonical, canonical_name, now_text, now_text, scope, user),
            )
        else:
            connection.execute(
                "UPDATE entities SET name=?, owner_user_id=?, updated_at=? "
                "WHERE entity_id=?",
                (canonical_name, user, now_text, canonical),
            )
        connection.execute(
            "UPDATE anchors SET owner_user_id=?, "
            "scope=CASE WHEN scope='' THEN ? ELSE scope END "
            "WHERE entity_id=? AND scope_id=?",
            (user, user, canonical, scope),
        )
        connection.execute(
            "UPDATE entity_aliases SET owner_user_id=? "
            "WHERE entity_id=? AND scope_id=?",
            (user, canonical, scope),
        )
        _rewrite_merged_targets(connection, moved, now_text)
        connection.execute("RELEASE SAVEPOINT reconcile_self_v13")
    except BaseException:
        connection.execute("ROLLBACK TO SAVEPOINT reconcile_self_v13")
        connection.execute("RELEASE SAVEPOINT reconcile_self_v13")
        raise
    return stats


def _scope_needs_self_repair(
    connection: sqlite3.Connection, scope_id: str, user_id: str
) -> bool:
    canonical = anchor_facts.self_entity_id(scope_id, user_id)
    shared = anchor_facts.is_shared_scope_id(scope_id)
    owner_clause = "owner_user_id=?" if shared else "owner_user_id IN (?, '')"
    rows = connection.execute(
        "SELECT entity_id, owner_user_id FROM anchors WHERE scope_id=? "
        f"AND {owner_clause} "
        "AND (role=? OR (implicit=1 AND role=''))",
        (scope_id, user_id, anchor_facts.SELF_ROLE),
    ).fetchall()
    if len(rows) != 1:
        return True
    if str(rows[0][0]) != canonical or str(rows[0][1] or "") != user_id:
        return True
    entity = connection.execute(
        "SELECT name, owner_user_id FROM entities WHERE entity_id=?",
        (canonical,),
    ).fetchone()
    expected_name = _canonical_self_name(scope_id, user_id)
    if entity is None:
        return True
    if str(entity[0] or "") != expected_name or str(entity[1] or "") != user_id:
        return True
    alias_bad = connection.execute(
        "SELECT 1 FROM entity_aliases WHERE entity_id=? AND scope_id=? "
        "AND owner_user_id<>? LIMIT 1",
        (canonical, scope_id, user_id),
    ).fetchone()
    if alias_bad is not None:
        return True
    for entity_id, _name, metadata in _reconcile_candidates(
        connection, scope_id, user_id, canonical
    ):
        if str(entity_id) == canonical or _metadata_is_tombstone(metadata):
            continue
        return True
    return False


def repair_self_identity_v13(
    connection: sqlite3.Connection, *, now: str | None = None
) -> dict[str, int]:
    """Repair legacy self entities/rows after v13 (idempotent, cheap when healthy)."""
    stats = {"scopes": 0, "updated": 0, "rebuilt": 0, "legacy": 0}
    if not _has_column(connection, "entities", "owner_user_id"):
        return stats
    rows = connection.execute(
        "SELECT DISTINCT scope_id, owner_user_id FROM anchors "
        "WHERE (role=? OR (implicit=1 AND role='')) AND scope_id<>''",
        (anchor_facts.SELF_ROLE,),
    ).fetchall()
    targets: set[tuple[str, str]] = set()
    personal_owners: dict[str, set[str]] = {}
    personal_labels: dict[str, set[str]] = {}
    for scope_raw, owner_raw in rows:
        scope = str(scope_raw or "")
        owner = str(owner_raw or "").strip()
        if not scope:
            continue
        if anchor_facts.is_shared_scope_id(scope):
            if owner:
                targets.add((scope, owner))
        elif owner:
            personal_owners.setdefault(scope, set()).add(owner)
    for scope in personal_owners:
        label_rows = connection.execute(
            "SELECT DISTINCT scope FROM anchors WHERE scope_id=? AND role=? "
            "AND scope<>'' AND scope<>?",
            (scope, anchor_facts.SELF_ROLE, scope),
        ).fetchall()
        personal_labels[scope] = {
            str(label or "").strip() for label in label_rows if str(label or "").strip()
        }
    personal_scopes = {str(scope or "") for scope, _ in rows if str(scope or "")}
    for scope in personal_scopes:
        if anchor_facts.is_shared_scope_id(scope):
            continue
        owners = personal_owners.get(scope, set())
        if len(owners) == 1:
            targets.add((scope, next(iter(owners))))
            continue
        if len(owners) > 1:
            labels = personal_labels.get(scope, set())
            if len(labels) == 1:
                targets.add((scope, next(iter(labels))))
            continue
        labels = personal_labels.get(scope, set())
        if len(labels) == 1:
            targets.add((scope, next(iter(labels))))
            continue
        user = _personal_user(scope)
        if user:
            targets.add((scope, user))
    now_text = now or datetime.now().isoformat()
    for scope, user in sorted(targets):
        if not _scope_needs_self_repair(connection, scope, user):
            continue
        result = reconcile_self_scope(connection, scope, user, now=now_text)
        stats["scopes"] += 1
        stats["updated"] += result["updated"]
        stats["rebuilt"] += result["rebuilt"]
    return stats


def migrate_owner_user_v13(connection: sqlite3.Connection) -> dict[str, int]:
    """Populate owner_user_id and rebuild attributable shared self rows.

    Idempotent: rows that already carry owner_user_id or legacy_self role are skipped.
    """
    now = datetime.now().isoformat()
    connection.execute("SAVEPOINT migrate_owner_v13")
    stats = {"updated": 0, "rebuilt": 0, "legacy": 0}
    moved: list[tuple[str, str]] = []
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "entities" not in tables:
            connection.execute("RELEASE SAVEPOINT migrate_owner_v13")
            return stats
        ent_cols = _columns(connection, "entities")
        if "owner_user_id" not in ent_cols:
            connection.execute("RELEASE SAVEPOINT migrate_owner_v13")
            return stats
        rows = connection.execute(
            "SELECT entity_id, name, scope_id, owner_user_id FROM entities"
        ).fetchall()
        for entity_id, name, scope_id, owner in rows:
            eid = str(entity_id)
            scope = str(scope_id or "")
            if str(owner or "").strip():
                continue
            if not _is_self_entity(connection, eid, scope, str(name or "")):
                continue
            personal_user = ""
            if not anchor_facts.is_shared_scope_id(scope):
                candidates = _candidate_users(connection, eid, scope, str(name or ""))
                if len(candidates) == 1:
                    personal_user = next(iter(candidates))
                if not personal_user:
                    personal_user = _personal_user(scope)
            if personal_user:
                if not anchor_facts.is_shared_scope_id(scope):
                    meta_row = connection.execute(
                        "SELECT metadata FROM entities WHERE entity_id=?", (eid,)
                    ).fetchone()
                    if meta_row is not None and _metadata_is_tombstone(meta_row[0]):
                        connection.execute(
                            "UPDATE entities SET owner_user_id=? WHERE entity_id=?",
                            (personal_user, eid),
                        )
                        stats["updated"] += 1
                        continue
                    canonical_id = anchor_facts.self_entity_id(scope, personal_user)
                    anchored = (
                        connection.execute(
                            "SELECT 1 FROM anchors WHERE entity_id=? AND scope_id=? "
                            "LIMIT 1",
                            (eid, scope),
                        ).fetchone()
                        is not None
                    )
                    canonical_exists = (
                        connection.execute(
                            "SELECT 1 FROM entities WHERE entity_id=?",
                            (canonical_id,),
                        ).fetchone()
                        is not None
                    )
                    if not anchored and not canonical_exists:
                        connection.execute(
                            "UPDATE entities SET owner_user_id=? WHERE entity_id=?",
                            (personal_user, eid),
                        )
                        connection.execute(
                            "UPDATE anchors SET owner_user_id=? "
                            "WHERE entity_id=? AND scope_id=?",
                            (personal_user, eid, scope),
                        )
                        connection.execute(
                            "UPDATE entity_aliases SET owner_user_id=? "
                            "WHERE entity_id=? AND scope_id=?",
                            (personal_user, eid, scope),
                        )
                        stats["updated"] += 1
                        continue
                    if eid != canonical_id:
                        _dedupe_owner_rows(connection, eid, scope, personal_user, now)
                        _dedupe_alias_scopes(connection, eid, scope, personal_user)
                        _dedupe_owner_rows(
                            connection, canonical_id, scope, personal_user, now
                        )
                        _move_entity_references(
                            connection,
                            eid,
                            canonical_id,
                            user_id=personal_user,
                            scope_id=scope,
                        )
                        connection.execute(
                            "UPDATE entities SET owner_user_id=?, name=?, updated_at=? "
                            "WHERE entity_id=?",
                            (
                                personal_user,
                                _canonical_self_name(scope, personal_user),
                                now,
                                canonical_id,
                            ),
                        )
                        connection.execute(
                            "UPDATE anchors SET owner_user_id=?, "
                            "scope=CASE WHEN scope='' THEN ? ELSE scope END "
                            "WHERE entity_id=? AND scope_id=?",
                            (personal_user, personal_user, canonical_id, scope),
                        )
                        connection.execute(
                            "UPDATE entity_aliases SET owner_user_id=? "
                            "WHERE entity_id=? AND scope_id=?",
                            (personal_user, canonical_id, scope),
                        )
                        moved.append((eid, canonical_id))
                        stats["updated"] += 1
                        stats["rebuilt"] += 1
                        continue
                    _dedupe_owner_rows(
                        connection, canonical_id, scope, personal_user, now
                    )
                    connection.execute(
                        "UPDATE entities SET owner_user_id=?, name=?, updated_at=? "
                        "WHERE entity_id=?",
                        (
                            personal_user,
                            _canonical_self_name(scope, personal_user),
                            now,
                            canonical_id,
                        ),
                    )
                    connection.execute(
                        "UPDATE anchors SET owner_user_id=?, "
                        "scope=CASE WHEN scope='' THEN ? ELSE scope END "
                        "WHERE entity_id=? AND scope_id=?",
                        (personal_user, personal_user, canonical_id, scope),
                    )
                    connection.execute(
                        "UPDATE entity_aliases SET owner_user_id=? "
                        "WHERE entity_id=? AND scope_id=?",
                        (personal_user, canonical_id, scope),
                    )
                    stats["updated"] += 1
                    continue
                connection.execute(
                    "UPDATE entities SET owner_user_id=? WHERE entity_id=?",
                    (personal_user, eid),
                )
                connection.execute(
                    "UPDATE anchors SET owner_user_id=? WHERE entity_id=? AND scope_id=?",
                    (personal_user, eid, scope),
                )
                connection.execute(
                    "UPDATE entity_aliases SET owner_user_id=? WHERE entity_id=? AND scope_id=?",
                    (personal_user, eid, scope),
                )
                stats["updated"] += 1
                continue
            if not anchor_facts.is_shared_scope_id(scope):
                continue
            users = _candidate_users(connection, eid, scope, str(name or ""))
            if len(users) == 1:
                user_id = next(iter(users))
                target_id = anchor_facts.self_entity_id(scope, user_id)
                _rebuild_shared_self(connection, eid, scope, user_id, now)
                moved.append((eid, target_id))
                stats["updated"] += 1
                stats["rebuilt"] += 1
            else:
                _degrade_legacy_self(connection, eid, scope, now)
                stats["legacy"] += 1
        _rewrite_merged_targets(connection, dict(moved), now)
        _assert_integrity(connection, moved)
        connection.execute("RELEASE SAVEPOINT migrate_owner_v13")
    except BaseException:
        connection.execute("ROLLBACK TO SAVEPOINT migrate_owner_v13")
        connection.execute("RELEASE SAVEPOINT migrate_owner_v13")
        raise
    return stats
