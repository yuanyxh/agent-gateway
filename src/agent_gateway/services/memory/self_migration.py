"""Idempotent consolidation of split self-anchor entities and aliases."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from agent_gateway.core.types import parse_json_object
from agent_gateway.services.memory import anchors, entity_merge, store
from agent_gateway.services.memory import anchor_facts
from agent_gateway.services.memory.anchor_facts import LEGACY_SELF_ENTITY_NAME

# Frozen v7 stored-row compatibility; migration-only, not runtime classification.
_V7_LEGACY_SELF_REF_ALIASES = ("我", "自己", "me", "my", "i", "myself")
_V7_LEGACY_SELF_ENTITY_NAMES = (LEGACY_SELF_ENTITY_NAME, "我", "user")


def _v7_legacy_self_ref_keys() -> frozenset[str]:
    return frozenset(
        anchor_facts.normalize_alias(alias) for alias in _V7_LEGACY_SELF_REF_ALIASES
    )


_V7_LEGACY_SELF_REF_KEYS = _v7_legacy_self_ref_keys()


def _now() -> str:
    return datetime.now().isoformat()


def normalize_identity_values(
    user_id: str = "", aliases: list[str] | tuple[str, ...] = ()
) -> tuple[list[str], set[str]]:
    raw_values: list[str] = []
    for value in [user_id, *list(aliases or [])]:
        text = str(value or "").strip()
        if text and text not in raw_values:
            raw_values.append(text)
    keys = {anchor_facts.normalize_alias(text) for text in raw_values if text}
    return raw_values, {key for key in keys if key}


def _match_keys(identity_keys: set[str]) -> set[str]:
    keys = set(identity_keys)
    keys.add(anchor_facts.SELF_ENTITY_NAME)
    keys.add(anchor_facts.SELF_ROLE)
    keys.update(
        anchor_facts.normalize_alias(name) for name in _V7_LEGACY_SELF_ENTITY_NAMES
    )
    return {key for key in keys if key}


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if exists is None:
        return set()
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _candidate_ids(
    connection: sqlite3.Connection, identity_keys: set[str]
) -> list[str]:
    match_keys = _match_keys(identity_keys)
    found: set[str] = set()
    anchor_columns = _table_columns(connection, "anchors")
    if "entity_id" in anchor_columns:
        filters = []
        params: list[object] = []
        if "implicit" in anchor_columns:
            filters.append("implicit=1")
        if "role" in anchor_columns:
            filters.append("role=?")
            params.append(anchor_facts.SELF_ROLE)
        if filters:
            for (entity_id,) in connection.execute(
                f"SELECT entity_id FROM anchors WHERE {' OR '.join(filters)}",
                params,
            ):
                found.add(str(entity_id))
    for entity_id, name in connection.execute("SELECT entity_id, name FROM entities"):
        if anchor_facts.normalize_alias(name) in match_keys:
            found.add(str(entity_id))
    found.discard(anchor_facts.SELF_ENTITY_ID)
    if not found:
        return []
    ids = sorted(found)
    placeholders = ",".join("?" for _ in ids)
    rows = connection.execute(
        f"SELECT entity_id, metadata FROM entities WHERE entity_id IN ({placeholders})",
        ids,
    ).fetchall()
    merged = {
        str(row[0]) for row in rows if parse_json_object(row[1]).get("merged_into")
    }
    return sorted(item for item in ids if item not in merged)


def _candidate_names(
    connection: sqlite3.Connection, ids: list[str]
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for entity_id in ids:
        row = connection.execute(
            "SELECT name FROM entities WHERE entity_id=?", (entity_id,)
        ).fetchone()
        if row is not None:
            result.append({"entity_id": entity_id, "name": str(row[0] or "")})
    return result


def candidate_ids(connection: sqlite3.Connection, identity_keys: set[str]) -> list[str]:
    return _candidate_ids(connection, identity_keys)


def _classify_alias(
    alias_key: str, alias: str, identity_keys: set[str]
) -> tuple[str, str]:
    key = anchor_facts.normalize_alias(alias_key or alias)
    if key in identity_keys:
        return anchors.ALIAS_ROLE_SELF_NAME, anchors.ALIAS_SOURCE_IDENTITY
    if key in _V7_LEGACY_SELF_REF_KEYS:
        return anchors.ALIAS_ROLE_SELF_REF, anchors.ALIAS_SOURCE_LEGACY
    return anchors.ALIAS_ROLE_SELF_LABEL, anchors.ALIAS_SOURCE_LEGACY


def _classify_target_aliases(
    connection: sqlite3.Connection, identity_keys: set[str], now: str
) -> int:
    changed = 0
    rows = connection.execute(
        "SELECT alias_key, owner_user_id, scope_id, alias, role, source "
        "FROM entity_aliases WHERE entity_id=?",
        (anchor_facts.SELF_ENTITY_ID,),
    ).fetchall()
    for alias_key, alias_owner, alias_scope_id, alias, role, source in rows:
        key = anchor_facts.normalize_alias(str(alias_key or alias))
        target_role, target_source = _classify_alias(
            key, str(alias or ""), identity_keys
        )
        current_role = str(role or "")
        current_source = str(source or "")
        if key in identity_keys and current_role != anchors.ALIAS_ROLE_SELF_REF:
            new_role = target_role
        elif current_role:
            new_role = current_role
        else:
            new_role = target_role
        if key in identity_keys and new_role == anchors.ALIAS_ROLE_SELF_NAME:
            new_source = anchors.ALIAS_SOURCE_IDENTITY
        elif current_source:
            new_source = current_source
        else:
            new_source = target_source
        if (new_role, new_source) == (current_role, current_source):
            continue
        connection.execute(
            "UPDATE entity_aliases SET role=?, source=? "
            "WHERE alias_key=? AND scope_id=? AND owner_user_id=? AND entity_id=?",
            (
                new_role,
                new_source,
                alias_key,
                str(alias_scope_id or ""),
                str(alias_owner or ""),
                anchor_facts.SELF_ENTITY_ID,
            ),
        )
        changed += 1
    return changed


def _merge_identity_aliases(
    connection: sqlite3.Connection,
    raw_values: list[str],
    identity_keys: set[str],
    user_id: str,
    now: str,
) -> int:
    changed = 0
    for value in raw_values:
        key = anchor_facts.normalize_alias(value)
        if not key:
            continue
        owners = [""]
        if user_id:
            owners.append(str(user_id))
        for owner in dict.fromkeys(owners):
            if anchors.record_self_alias(
                connection,
                anchor_facts.SELF_ENTITY_ID,
                value,
                role=(
                    anchors.ALIAS_ROLE_SELF_NAME
                    if key in identity_keys
                    else anchors.ALIAS_ROLE_SELF_LABEL
                ),
                source=(
                    anchors.ALIAS_SOURCE_IDENTITY
                    if key in identity_keys
                    else anchors.ALIAS_SOURCE_LEGACY
                ),
                owner_user_id=owner,
                now=now,
            ):
                changed += 1
    return changed


def _free_self_name(connection: sqlite3.Connection, now: str) -> bool:
    conflict = connection.execute(
        "SELECT entity_id, metadata FROM entities WHERE name=? AND entity_id!=?",
        (anchor_facts.SELF_ENTITY_NAME, anchor_facts.SELF_ENTITY_ID),
    ).fetchone()
    if conflict is None:
        return True
    meta = parse_json_object(conflict[1])
    if str(meta.get("merged_into") or "") != anchor_facts.SELF_ENTITY_ID:
        return False
    connection.execute(
        "UPDATE entities SET name=?, updated_at=? WHERE entity_id=?",
        (f"merged:{conflict[0]}", now, str(conflict[0])),
    )
    return True


def _finalize_target(
    connection: sqlite3.Connection,
    identity_keys: set[str],
    user_id: str,
    raw_values: list[str],
    now: str,
) -> dict[str, Any]:
    old_row = connection.execute(
        "SELECT name FROM entities WHERE entity_id=?", (anchor_facts.SELF_ENTITY_ID,)
    ).fetchone()
    old_name = str(old_row[0] or "").strip() if old_row else ""
    stats: dict[str, int] = {
        "aliases_added": 0,
        "aliases_updated": 0,
        "renamed": 0,
        "anchor_updated": 0,
    }
    canonical_owners = [""]
    if user_id:
        canonical_owners.append(str(user_id))
    for owner in dict.fromkeys(canonical_owners):
        if anchors.record_self_alias(
            connection,
            anchor_facts.SELF_ENTITY_ID,
            anchor_facts.SELF_ENTITY_NAME,
            role=anchors.ALIAS_ROLE_SELF_LABEL,
            source=anchors.ALIAS_SOURCE_RESERVED,
            owner_user_id=owner,
            now=now,
        ):
            stats["aliases_added"] += 1
    if old_name and anchor_facts.normalize_alias(
        old_name
    ) != anchor_facts.normalize_alias(anchor_facts.SELF_ENTITY_NAME):
        role, source = _classify_alias(old_name, old_name, identity_keys)
        if anchors.record_self_alias(
            connection,
            anchor_facts.SELF_ENTITY_ID,
            old_name,
            role=role,
            source=source,
            owner_user_id="",
            now=now,
        ):
            stats["aliases_added"] += 1
    stats["aliases_added"] += _merge_identity_aliases(
        connection, raw_values, identity_keys, user_id, now
    )
    connection.execute(
        "INSERT OR IGNORE INTO entities "
        "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
        "VALUES (?, ?, 'person', '[]', '{}', ?, ?)",
        (anchor_facts.SELF_ENTITY_ID, anchor_facts.SELF_ENTITY_NAME, now, now),
    )
    if (
        old_name
        and old_name != anchor_facts.SELF_ENTITY_NAME
        and _free_self_name(connection, now)
    ):
        connection.execute(
            "UPDATE entities SET name=?, updated_at=? WHERE entity_id=?",
            (anchor_facts.SELF_ENTITY_NAME, now, anchor_facts.SELF_ENTITY_ID),
        )
        stats["renamed"] = 1
    anchor_row = connection.execute(
        "SELECT status, protected, implicit, role FROM anchors WHERE entity_id=?",
        (anchor_facts.SELF_ENTITY_ID,),
    ).fetchone()
    desired = ("active", 1, 1, anchor_facts.SELF_ROLE)
    if (
        anchor_row is None
        or tuple(
            (
                str(anchor_row[0]),
                int(anchor_row[1]),
                int(anchor_row[2]),
                str(anchor_row[3]),
            )
        )
        != desired
    ):
        connection.execute(
            "INSERT INTO anchors "
            "(entity_id, kind, priority, status, protected, implicit, role, "
            "use_count, created_at, updated_at, metadata, owner_user_id) "
            "VALUES (?, 'person', 10, 'active', 1, 1, ?, 0, ?, ?, '{}', ?) "
            "ON CONFLICT(entity_id, scope_id, owner_user_id) DO UPDATE SET "
            "kind=CASE WHEN anchors.kind='' THEN 'person' ELSE anchors.kind END, "
            "priority=MAX(anchors.priority, 10), status='active', protected=1, "
            "implicit=1, role=?, updated_at=excluded.updated_at",
            (
                anchor_facts.SELF_ENTITY_ID,
                anchor_facts.SELF_ROLE,
                now,
                now,
                str(user_id or ""),
                anchor_facts.SELF_ROLE,
            ),
        )
        stats["anchor_updated"] = 1
    stats["aliases_updated"] += _classify_target_aliases(connection, identity_keys, now)
    return stats


def _plan_page(
    connection: sqlite3.Connection,
    identity_keys: set[str],
    cursor: str,
    limit: int,
    summary: dict[str, Any],
) -> list[str]:
    all_ids = _candidate_ids(connection, identity_keys)
    after_cursor = [item for item in all_ids if not cursor or item > str(cursor)]
    page = after_cursor[:limit] if limit and limit > 0 else after_cursor
    remaining = max(0, len(after_cursor) - len(page))
    summary.update(
        {
            "candidates": len(after_cursor),
            "selected": len(page),
            "planned_merges": len(page),
            "candidate_names": _candidate_names(connection, page),
            "truncated": remaining > 0,
            "remaining": remaining,
            "next_cursor": page[-1] if remaining > 0 and page else "",
        }
    )
    return page


def migrate_self_identity(
    db_path: str,
    *,
    user_id: str = "",
    aliases: list[str] | tuple[str, ...] = (),
    dry_run: bool = False,
    limit: int = 0,
    cursor: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    now = now or _now()
    raw_values, identity_keys = normalize_identity_values(user_id, aliases)
    summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "default_anchor": anchor_facts.SELF_ENTITY_ID,
        "self_name": anchor_facts.SELF_ENTITY_NAME,
        "identity_aliases": raw_values,
        "candidates": 0,
        "selected": 0,
        "planned_merges": 0,
        "merged": 0,
        "mentions": 0,
        "edges": 0,
        "aliases": 0,
        "aliases_added": 0,
        "aliases_updated": 0,
        "renamed": 0,
        "anchor_updated": 0,
        "cursor": str(cursor or ""),
        "next_cursor": "",
        "truncated": False,
        "remaining": 0,
        "candidate_names": [],
    }
    if dry_run:
        with store.readonly_connect(db_path) as connection:
            _plan_page(connection, identity_keys, cursor, limit, summary)
        return summary
    with store.connect(db_path) as connection:
        page = _plan_page(connection, identity_keys, cursor, limit, summary)
    anchors.ensure_default_anchors(
        user_id, db_path=db_path, now=now, refresh_embedding=False
    )
    for source_id in page:
        result = entity_merge.merge_entities(
            source_id,
            anchor_facts.SELF_ENTITY_ID,
            decision="auto",
            reason="self_identity_migration",
            db_path=db_path,
            refresh_embedding=False,
            allow_blocked_target=True,
        )
        summary["mentions"] += int(result.get("mentions") or 0)
        summary["edges"] += int(result.get("edges") or 0)
        summary["aliases"] += int(result.get("aliases") or 0)
        with store.connect(db_path) as connection:
            row = connection.execute(
                "SELECT metadata FROM entities WHERE entity_id=?", (source_id,)
            ).fetchone()
        if (
            row is not None
            and str(parse_json_object(row[0]).get("merged_into") or "")
            == anchor_facts.SELF_ENTITY_ID
        ):
            summary["merged"] += 1
    with store.connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        stats = _finalize_target(connection, identity_keys, user_id, raw_values, now)
        connection.commit()
    for key in ("aliases_added", "aliases_updated", "renamed", "anchor_updated"):
        summary[key] = int(stats.get(key) or 0)
    return summary
