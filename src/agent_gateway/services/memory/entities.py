"""Entity and fact extraction for the semantic layer."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.scope import (
    current_scope_filter,
    current_scope_ref,
    request_scope_id,
)
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import anchor_validation, store
from agent_gateway.services.memory import facts as fact_rules

logger = setup_logging("server")
BATCH = 10
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "agent-gateway/memory/entity")


def _unreferenced_entity_where(connection: sqlite3.Connection) -> str:
    """SQL predicate selecting entities without any reference.

    Reference sources are entity_mentions, anchors, entity_aliases, memory_edges,
    entity_merges (source_id/target_id) and entity_merge_proposals
    (source_id/target_id). Tables absent from an older schema are skipped.
    """
    tables = store.table_names(connection)
    clauses: list[str] = []
    if "entity_mentions" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM entity_mentions em "
            "WHERE em.entity_id=e.entity_id)"
        )
    if "anchors" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM anchors a WHERE a.entity_id=e.entity_id)"
        )
    if "entity_aliases" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM entity_aliases ea "
            "WHERE ea.entity_id=e.entity_id)"
        )
    if "memory_edges" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM memory_edges me "
            "WHERE me.from_id=e.entity_id OR me.to_id=e.entity_id)"
        )
    if "entity_merges" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM entity_merges m "
            "WHERE m.source_id=e.entity_id OR m.target_id=e.entity_id)"
        )
    if "entity_merge_proposals" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM entity_merge_proposals p "
            "WHERE p.source_id=e.entity_id OR p.target_id=e.entity_id)"
        )
    if not clauses:
        return "1=0"
    return " AND ".join(clauses)


def purge_unreferenced_entities(
    connection: sqlite3.Connection, *, dry_run: bool = False
) -> int:
    """Delete entities with no mention, anchor, alias or merge reference."""
    if "entities" not in store.table_names(connection):
        return 0
    where = _unreferenced_entity_where(connection)
    if dry_run:
        row = connection.execute(
            f"SELECT COUNT(*) FROM entities e WHERE {where}"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    cursor = connection.execute(
        f"DELETE FROM entities WHERE entity_id IN ("
        f"SELECT e.entity_id FROM entities e WHERE {where})"
    )
    return int(cursor.rowcount)


def purge_unreferenced_entities_db(
    db_path: str | None = None, *, dry_run: bool = False
) -> int:
    """Maintenance entry: clean unreferenced entities in one graph transaction."""
    with store.connect(db_path) as connection:
        return purge_unreferenced_entities(connection, dry_run=dry_run)


def normalize(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip()).casefold()


def _scope_id(connection: sqlite3.Connection | None = None) -> str:
    ref = current_scope_ref()
    if ref is not None:
        return ref.scope_id
    bound = current_scope_filter()
    if bound is not None:
        return bound.active_scope_id
    return request_scope_id(None, connection)


def entity_id(name: str, scope_id: str = "") -> str:
    key = normalize(name)
    if scope_id:
        key = f"{scope_id}|{key}"
    return str(uuid.uuid5(_NAMESPACE, key))


def _anchors_module() -> Any:
    from agent_gateway.services.memory import anchors

    return anchors


def _anchor_facts_module() -> Any:
    from agent_gateway.services.memory import anchor_facts

    return anchor_facts


def _canonical_entity_id(name: str, scope_id: str = "") -> str:
    canonical: str = _anchors_module().canonical_entity_id(name, scope_id)
    return canonical


def _refresh_changed_anchors(entity_ids: set[str], db_path: str | None) -> None:
    if not entity_ids:
        return
    for entity_id in sorted(entity_ids):
        try:
            from agent_gateway.services.memory import anchor_embeddings

            anchor_embeddings.refresh_anchor_embedding(entity_id, db_path=db_path)
        except Exception as e:  # noqa: BLE001 - alias refresh is best-effort
            logger.warning(f"[anchors] alias refresh failed for {entity_id}: {e}")
    try:
        from agent_gateway.services.memory import anchor_summary_refresh

        runtime = anchor_summary_refresh.current_refresh_runtime()
        if runtime is not None:
            runtime.notify_changed(entity_ids, db_path=db_path)
    except Exception as e:  # noqa: BLE001 - summary trigger is best-effort
        logger.warning(f"[anchor_summary] write trigger failed: {e}")


def parse_batch(raw: str) -> dict[str, dict[str, Any]]:
    parsed = llm_client.parse_json(raw)
    if not isinstance(parsed, dict):
        return {}
    data: dict[str, Any] = parsed
    out: dict[str, dict[str, Any]] = {}
    for item in data.get("memories") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        entities = [
            entry
            for entry in item.get("entities") or []
            if isinstance(entry, dict) and str(entry.get("name") or "").strip()
        ]
        facts = [
            entry
            for entry in item.get("facts") or []
            if isinstance(entry, dict)
            and str(entry.get("subject") or "").strip()
            and str(entry.get("predicate") or "").strip()
        ]
        out[str(item["id"])] = {"entities": entities, "facts": facts}
    return out


def render_memories(memories: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in memories:
        body = str(item.get("text") or "").strip()
        if body:
            lines.append(f"[{item['id']}]\n{body}")
    return "\n\n".join(lines)


async def extract_batch(
    memories: list[dict[str, Any]], *, lang: str = ""
) -> dict[str, dict[str, Any]]:
    if not memories or not llm_client.is_configured():
        return {}
    from agent_gateway.services.memory import facts as fact_rules

    prompt = prompt_loader.prompt(
        "entity_extract",
        memories_text=render_memories(memories),
        schema=fact_rules.schema_text(lang or prompt_loader.current_lang()),
    )
    raw = await llm_client.achat(
        prompt,
        temperature=0.1,
        disable_thinking=True,
        retry=llm_client.BACKGROUND_RETRY,
        label="Entity extraction failed",
    )
    known = {str(item.get("id")) for item in memories}
    return {
        key: value for key, value in parse_batch(str(raw or "")).items() if key in known
    }


def upsert_entities(
    connection: sqlite3.Connection,
    memory_id: str,
    parsed: dict[str, Any],
    *,
    now: str | None = None,
    changed: set[str] | None = None,
) -> int:
    now = now or datetime.now().isoformat()
    scope_id = _scope_id(connection)
    written = 0
    for entry in parsed.get("entities") or []:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        from agent_gateway.services.memory import entity_merge

        anchors = _anchors_module()
        anchor_facts = _anchor_facts_module()
        self_entry = anchor_facts.is_self_role(entry.get("role")) or (
            anchor_facts.is_reserved_self_name(name)
        )
        raw_aliases = entry.get("aliases")
        aliases = (
            [str(alias).strip() for alias in raw_aliases if str(alias).strip()]
            if isinstance(raw_aliases, list)
            else []
        )
        if self_entry:
            user_id = anchor_facts.current_user_id()
            key = (
                anchor_facts.self_entity_id(scope_id, user_id)
                if scope_id
                else anchor_facts.SELF_ENTITY_ID
            )
            canonical_name = anchor_facts.self_entity_name(scope_id, user_id)
            surfaces = [
                alias
                for alias in ([name] + aliases)
                if alias and not anchor_facts.is_reserved_self_name(alias)
            ]
            existing_self = connection.execute(
                "SELECT 1 FROM entities WHERE entity_id=?", (key,)
            ).fetchone()
            if existing_self is None:
                from agent_gateway.services.memory import self_migration_v13

                repair_user = user_id
                if (
                    not repair_user
                    and not anchor_facts.is_shared_scope_id(scope_id)
                    and scope_id.startswith("personal:")
                ):
                    repair_user = scope_id[len("personal:") :].split(":", 1)[-1].strip()
                if repair_user:
                    self_migration_v13.reconcile_self_scope(
                        connection, scope_id, repair_user, now=now
                    )
            connection.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, ?, ?, ?, '{}', ?, ?, ?, ?) "
                "ON CONFLICT(entity_id) DO UPDATE SET "
                "type=COALESCE(NULLIF(excluded.type, ''), entities.type), "
                "aliases=CASE WHEN excluded.aliases='[]' THEN entities.aliases "
                "ELSE excluded.aliases END, updated_at=excluded.updated_at, "
                "owner_user_id=CASE WHEN excluded.owner_user_id<>'' "
                "THEN excluded.owner_user_id ELSE entities.owner_user_id END",
                (
                    key,
                    canonical_name,
                    str(entry.get("type") or "person"),
                    json.dumps(surfaces, ensure_ascii=False),
                    now,
                    now,
                    scope_id,
                    user_id,
                ),
            )
            written_aliases = anchors.record_aliases(
                connection,
                key,
                surfaces,
                scope_id=scope_id,
                now=now,
                role=anchors.ALIAS_ROLE_SELF_REF,
                source=anchors.ALIAS_SOURCE_EXTRACT,
                owner_user_id=user_id,
            )
            if changed is not None and written_aliases:
                changed.add(key)
            connection.execute(
                "INSERT OR REPLACE INTO entity_mentions (entity_id, memory_id, role, "
                "confidence, created_at) VALUES (?, ?, ?, ?, ?)",
                (key, memory_id, "mention", 1.0, now),
            )
            written += 1
            continue
        existing = entity_merge.find_exact_entity(connection, name, scope_id=scope_id)
        key = existing or _canonical_entity_id(name, scope_id)
        canonical_name = name
        connection.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
            "created_at, updated_at, scope_id) VALUES (?, ?, ?, ?, '{}', ?, ?, ?) "
            "ON CONFLICT(entity_id) DO UPDATE SET "
            "type=COALESCE(NULLIF(excluded.type, ''), entities.type), "
            "aliases=CASE WHEN excluded.aliases='[]' THEN entities.aliases "
            "ELSE excluded.aliases END, updated_at=excluded.updated_at",
            (
                key,
                canonical_name,
                str(entry.get("type") or ""),
                json.dumps(aliases, ensure_ascii=False),
                now,
                now,
                scope_id,
            ),
        )
        written_aliases = anchors.record_aliases(
            connection,
            key,
            [name] + aliases,
            scope_id=scope_id,
            now=now,
            source=anchors.ALIAS_SOURCE_EXTRACT,
        )
        if changed is not None and written_aliases:
            changed.add(key)
        connection.execute(
            "INSERT OR REPLACE INTO entity_mentions (entity_id, memory_id, role, "
            "confidence, created_at) VALUES (?, ?, ?, ?, ?)",
            (key, memory_id, "mention", 1.0, now),
        )
        written += 1
    return written


def _evidence_ids(metadata: Any) -> list[str]:
    if not metadata:
        return []
    try:
        loaded = json.loads(metadata)
    except (TypeError, ValueError):
        return []
    items = loaded.get("evidence") if isinstance(loaded, dict) else None
    return [str(item) for item in items] if isinstance(items, list) else []


def _node_statuses(connection: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    unique = sorted({str(item) for item in ids if str(item)})
    statuses: dict[str, str] = {}
    for start in range(0, len(unique), 500):
        chunk = unique[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for node_id, status in connection.execute(
            "SELECT node_id, status FROM memory_nodes "
            f"WHERE node_id IN ({placeholders})",
            chunk,
        ).fetchall():
            statuses[str(node_id)] = str(status or "")
    return statuses


def _is_active_status(status: str | None) -> bool:
    return status is None or status == "" or status == "active"


_PENDING_RECONCILE_KEY = "reconcile_pending"
MAX_PENDING_RECONCILE_ATTEMPTS = 3


def _pending_entries(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        row = connection.execute(
            "SELECT value FROM network_meta WHERE key=?", (_PENDING_RECONCILE_KEY,)
        ).fetchone()
    except Exception:
        return []
    if not row:
        return []
    try:
        loaded = json.loads(row[0])
    except (TypeError, ValueError):
        return []
    return (
        [item for item in loaded if isinstance(item, dict)]
        if isinstance(loaded, list)
        else []
    )


def _store_pending_entries(
    connection: sqlite3.Connection, entries: list[dict[str, Any]]
) -> None:
    now = datetime.now().isoformat()
    if not entries:
        connection.execute(
            "DELETE FROM network_meta WHERE key=?", (_PENDING_RECONCILE_KEY,)
        )
        return
    connection.execute(
        "INSERT INTO network_meta (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (_PENDING_RECONCILE_KEY, json.dumps(entries, ensure_ascii=False), now),
    )


def record_pending_reconcile(
    memory_ids: list[str] | set[str], *, reason: str = "", db_path: str | None = None
) -> bool:
    ids = sorted({str(item) for item in memory_ids or [] if str(item)})
    if not ids:
        return False
    now = datetime.now().isoformat()
    try:
        with store.connect(db_path) as connection:
            entries = _pending_entries(connection)
            existing = {str(item.get("memory_id")): item for item in entries}
            for memory_id in ids:
                prior = existing.get(memory_id) or {}
                existing[memory_id] = {
                    "memory_id": memory_id,
                    "reason": reason or str(prior.get("reason") or ""),
                    "attempts": int(prior.get("attempts") or 0) + 1,
                    "recorded_at": str(prior.get("recorded_at") or now),
                    "updated_at": now,
                }
            _store_pending_entries(connection, list(existing.values()))
        return True
    except Exception as e:  # noqa: BLE001 - pending ledger must not block writes
        logger.warning(f"[graph] pending reconcile record failed: {e}")
        return False


def pending_reconciles(db_path: str | None = None) -> list[dict[str, Any]]:
    try:
        with store.connect(db_path) as connection:
            return _pending_entries(connection)
    except Exception:
        return []


def node_statuses(
    memory_ids: list[str] | set[str], db_path: str | None = None
) -> dict[str, str]:
    with store.connect(db_path) as connection:
        return _node_statuses(connection, list(memory_ids))


def _clear_pending_reconcile(
    connection: sqlite3.Connection, memory_ids: set[str]
) -> None:
    if not memory_ids:
        return
    entries = _pending_entries(connection)
    if not entries:
        return
    remaining = [
        item for item in entries if str(item.get("memory_id")) not in memory_ids
    ]
    if len(remaining) != len(entries):
        _store_pending_entries(connection, remaining)


def _load_fact_meta(existing: Any) -> dict[str, Any]:
    if not existing:
        return {}
    try:
        loaded = json.loads(existing)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _apply_fact_meta(meta: dict[str, Any], columns: dict[str, Any]) -> dict[str, Any]:
    if columns["polarity"]:
        meta["polarity"] = columns["polarity"]
    if columns["confidence"] is not None:
        meta["confidence"] = columns["confidence"]
    if columns["anchor_worthy"] is not None:
        meta["anchor_worthy"] = bool(columns["anchor_worthy"])
    if columns["anchor_reason"]:
        meta["anchor_reason"] = columns["anchor_reason"]
    if columns["functional"] is not None:
        meta["functional"] = bool(columns["functional"])
    meta["category"] = columns["category"]
    meta["slot"] = columns["slot"]
    return meta


def _fact_meta(
    fact: dict[str, Any],
    evidence: str,
    existing: Any = None,
    columns: dict[str, Any] | None = None,
) -> str:
    from agent_gateway.services.memory import facts as fact_rules

    meta = _load_fact_meta(existing)
    seen = _evidence_ids(existing)
    if not seen:
        raw = meta.get("evidence")
        seen = [str(item) for item in raw] if isinstance(raw, list) else []
    if evidence and evidence not in seen:
        seen.append(evidence)
    meta["evidence"] = seen
    columns = columns or fact_rules.fact_columns(fact)
    return json.dumps(_apply_fact_meta(meta, columns), ensure_ascii=False)


def _reopened_meta(
    existing: Any,
    evidence_items: list[str],
    now: str,
    dropped: list[str] | None = None,
) -> dict[str, Any]:
    meta = _load_fact_meta(existing)
    seen = list(dict.fromkeys(str(item) for item in evidence_items if str(item)))
    archived: dict[str, Any] = {}
    for key in ("closed_reason", "closed_at"):
        value = meta.pop(key, None)
        if value not in (None, ""):
            archived[key] = value
    for key in ("superseded_memory_ids", "superseded_evidence"):
        value = meta.pop(key, None)
        if value not in (None, "", []):
            archived[key] = value
    dropped_items = list(
        dict.fromkeys(str(item) for item in dropped or [] if str(item))
    )
    if dropped_items:
        archived["inactive_evidence"] = dropped_items
    if archived:
        history = meta.get("reopen_history")
        if not isinstance(history, list):
            history = []
        history.append(archived)
        meta["reopen_history"] = history
    meta["reopen_count"] = int(meta.get("reopen_count") or 0) + 1
    meta["reopened_at"] = now
    meta["evidence"] = seen
    return meta


def _reopen_meta_json(
    existing: Any,
    evidence_items: list[str],
    now: str,
    dropped: list[str] | None = None,
    columns: dict[str, Any] | None = None,
) -> str:
    meta = _reopened_meta(existing, evidence_items, now, dropped)
    if columns is not None:
        meta = _apply_fact_meta(meta, columns)
    return json.dumps(meta, ensure_ascii=False)


def _fact_edge_columns(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[1]) for row in connection.execute("PRAGMA table_info(memory_edges)")
    }


def resolve_slot_conflicts(
    connection: sqlite3.Connection,
    from_ids: Iterable[str],
    now: str,
    *,
    close_reason: str = "contradicted",
    increment_contradicts: bool = True,
    dry_run: bool = False,
    schema_tolerant: bool = False,
) -> int:
    """Close active facts that lose a single-value slot/predicate conflict."""
    columns = (
        _fact_edge_columns(connection)
        if schema_tolerant
        else set(fact_rules.FACT_COLUMN_KEYS)
    )
    v6 = {"slot", "confidence"} <= columns
    v7 = {"functional"} <= columns
    slot_expr = "slot" if v6 else "''"
    confidence_expr = "confidence" if v6 else "NULL"
    functional_expr = "functional" if v7 else "NULL"
    closed_count = 0
    subjects = sorted({str(item) for item in from_ids if str(item)})
    for from_id in subjects:
        rows = connection.execute(
            f"SELECT edge_id, to_id, predicate, {slot_expr}, {functional_expr}, "
            f"{confidence_expr}, supports, valid_from FROM memory_edges "
            "WHERE from_id=? AND type='fact' AND valid_to IS NULL",
            (from_id,),
        ).fetchall()
        groups: dict[tuple[str, str], list[Any]] = {}
        for row in rows:
            (
                edge_id,
                to_id,
                predicate,
                slot,
                functional,
                confidence,
                supports,
                valid_from,
            ) = row
            slot_key = fact_rules.normalize_slot(slot)
            if slot_key and fact_rules.is_functional(slot, functional):
                groups.setdefault(("slot", slot_key), []).append(row)
            if fact_rules.is_functional(slot, functional) and predicate:
                groups.setdefault(("predicate", str(predicate)), []).append(row)
        closed: set[int] = set()
        for group in groups.values():
            if len({str(row[1]) for row in group}) < 2:
                continue
            group.sort(
                key=lambda row: (
                    row[5] is not None,
                    row[5] or 0.0,
                    int(row[6] or 0),
                    str(row[7] or ""),
                    int(row[0]),
                ),
                reverse=True,
            )
            for row in group[1:]:
                edge_id = int(row[0])
                if edge_id in closed:
                    continue
                closed.add(edge_id)
                closed_count += 1
                if dry_run:
                    continue
                _close_fact_edge(
                    connection,
                    edge_id,
                    now,
                    close_reason,
                    increment_contradicts=increment_contradicts,
                )
    return closed_count


def _ensure_entity(
    connection: sqlite3.Connection,
    name: str,
    now: str,
    changed: set[str] | None = None,
    *,
    scope_id: str | None = None,
) -> str:
    """Return an existing entity id, inserting a bare row when the fact names it first."""
    from agent_gateway.services.memory import entity_merge

    anchors = _anchors_module()
    anchor_facts = _anchor_facts_module()
    scope = _scope_id(connection) if scope_id is None else scope_id
    anchor_facts = _anchor_facts_module()
    self_entry = anchor_facts.is_reserved_self_name(name)
    user_id = anchor_facts.current_user_id() if self_entry else ""
    if self_entry:
        self_id = (
            anchor_facts.self_entity_id(scope, user_id)
            if scope
            else anchor_facts.SELF_ENTITY_ID
        )
        key_candidate = self_id
    else:
        self_id = anchor_facts.SELF_ENTITY_ID
        key_candidate = _canonical_entity_id(name, scope)
    legacy_self = not scope and key_candidate == anchor_facts.SELF_ENTITY_ID
    if self_entry or legacy_self:
        existing = connection.execute(
            "SELECT entity_id FROM entities WHERE entity_id=?", (self_id,)
        ).fetchone()
        if existing is None:
            repair_user = user_id
            if (
                not repair_user
                and scope
                and not anchor_facts.is_shared_scope_id(scope)
                and scope.startswith("personal:")
            ):
                repair_user = scope[len("personal:") :].split(":", 1)[-1].strip()
            if scope and repair_user:
                from agent_gateway.services.memory import self_migration_v13

                self_migration_v13.reconcile_self_scope(
                    connection, scope, repair_user, now=now
                )
                existing = connection.execute(
                    "SELECT entity_id FROM entities WHERE entity_id=?", (self_id,)
                ).fetchone()
        key = str(existing[0]) if existing is not None else self_id
        written_aliases = anchors.record_aliases(
            connection,
            key,
            [name],
            scope_id=scope,
            now=now,
            role=anchors.ALIAS_ROLE_SELF_LABEL,
            source=anchors.ALIAS_SOURCE_RESERVED,
            owner_user_id=user_id,
        )
        if changed is not None and written_aliases:
            changed.add(key)
        if existing is not None:
            return key
        canonical_name = anchor_facts.self_entity_name(scope, user_id)
        connection.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
            "created_at, updated_at, scope_id, owner_user_id) "
            "VALUES (?, ?, '', '[]', '{}', ?, ?, ?, ?) "
            "ON CONFLICT(entity_id) DO NOTHING",
            (key, canonical_name.strip(), now, now, scope, user_id),
        )
        return key
    existing = entity_merge.find_exact_entity(connection, name, scope_id=scope)
    if existing is not None:
        written = anchors.record_aliases(
            connection, existing, [name], scope_id=scope, now=now
        )
        if changed is not None and written:
            changed.add(existing)
        return existing
    key = _canonical_entity_id(name, scope)
    written_aliases = anchors.record_aliases(
        connection,
        key,
        [name],
        scope_id=scope,
        now=now,
    )
    if changed is not None and written_aliases:
        changed.add(key)
    row = connection.execute(
        "SELECT entity_id FROM entities WHERE entity_id=?", (key,)
    ).fetchone()
    if row is not None:
        return str(row[0])
    connection.execute(
        "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
        "created_at, updated_at, scope_id) VALUES (?, ?, '', '[]', '{}', ?, ?, ?) "
        "ON CONFLICT(entity_id) DO NOTHING",
        (key, name.strip(), now, now, scope),
    )
    row = connection.execute(
        "SELECT entity_id FROM entities WHERE name=? AND scope_id=?", (name, scope)
    ).fetchone()
    return str(row[0]) if row is not None else key


def _merge_fact_columns(
    existing: tuple[Any, ...], incoming: dict[str, Any]
) -> dict[str, Any]:
    merged = fact_rules.merge_fact_columns(
        existing,
        tuple(incoming[key] for key in fact_rules.FACT_COLUMN_KEYS),
        prefer="incoming",
    )
    return dict(zip(fact_rules.FACT_COLUMN_KEYS, merged, strict=True))


def _close_fact_edge(
    connection: sqlite3.Connection,
    edge_id: int,
    now: str,
    reason: str,
    *,
    increment_contradicts: bool = False,
    extra_meta: dict[str, Any] | None = None,
) -> None:
    row = connection.execute(
        "SELECT metadata FROM memory_edges WHERE edge_id=?", (edge_id,)
    ).fetchone()
    meta: dict[str, Any] = {}
    if row and row[0]:
        try:
            loaded = json.loads(row[0])
            if isinstance(loaded, dict):
                meta = loaded
        except (TypeError, ValueError):
            meta = {}
    meta["closed_reason"] = reason
    meta["closed_at"] = now
    if extra_meta:
        meta.update(extra_meta)
    if increment_contradicts:
        connection.execute(
            "UPDATE memory_edges SET valid_to=?, contradicts=contradicts+1, "
            "metadata=? WHERE edge_id=?",
            (now, json.dumps(meta, ensure_ascii=False), edge_id),
        )
    else:
        connection.execute(
            "UPDATE memory_edges SET valid_to=?, metadata=? WHERE edge_id=?",
            (now, json.dumps(meta, ensure_ascii=False), edge_id),
        )


def close_conflicting_facts(
    connection: sqlite3.Connection,
    from_id: str,
    keep_edge_id: int | None,
    to_id: str,
    predicate: str,
    slot: str,
    functional: Any,
    now: str,
    *,
    reason: str = "contradicted",
) -> int:
    """Close active facts that the incoming functional/slot fact replaces."""
    from agent_gateway.services.memory import facts as fact_rules

    slot = fact_rules.normalize_slot(slot)
    incoming_functional = fact_rules.is_functional(slot, functional)
    rows = connection.execute(
        "SELECT edge_id, to_id, predicate, slot, functional FROM memory_edges "
        "WHERE from_id=? AND type='fact' AND valid_to IS NULL",
        (from_id,),
    ).fetchall()
    closed = 0
    for edge_id, row_to, row_predicate, row_slot, row_functional in rows:
        if keep_edge_id is not None and int(edge_id) == int(keep_edge_id):
            continue
        if str(row_to) == str(to_id):
            continue
        row_slot_functional = fact_rules.is_functional(row_slot, row_functional)
        same_slot = (
            bool(slot)
            and fact_rules.normalize_slot(row_slot) == slot
            and incoming_functional
            and row_slot_functional
        )
        same_functional_predicate = str(row_predicate or "") == predicate and (
            incoming_functional or row_slot_functional
        )
        if not (same_slot or same_functional_predicate):
            continue
        _close_fact_edge(
            connection,
            int(edge_id),
            now,
            reason,
            increment_contradicts=True,
        )
        closed += 1
    return closed


def merge_fact(
    connection: sqlite3.Connection,
    fact: dict[str, Any],
    evidence_memory_id: str,
    *,
    now: str | None = None,
    changed: set[str] | None = None,
) -> str:
    """Insert or reinforce one subject-predicate-object fact; returns the action."""
    now = now or datetime.now().isoformat()
    subject = str(fact.get("subject") or "").strip()
    predicate = str(fact.get("predicate") or "").strip()
    obj = str(fact.get("object") or "").strip()
    if not subject or not predicate or not obj:
        return "skipped"
    scope_id = _scope_id(connection)
    left = _ensure_entity(connection, subject, now, changed, scope_id=scope_id)
    right = _ensure_entity(connection, obj, now, changed, scope_id=scope_id)
    evidence = str(evidence_memory_id or "").strip()
    columns = fact_rules.fact_columns(fact)
    from agent_gateway.core.scope import legacy_unscoped_visible

    scope_clause = (
        "(scope_id=? OR scope_id='')" if legacy_unscoped_visible() else "scope_id=?"
    )
    row = connection.execute(
        "SELECT edge_id, valid_to, metadata, supports, category, slot, polarity, "
        "confidence, anchor_worthy, anchor_reason, functional FROM memory_edges "
        "WHERE from_id=? AND to_id=? AND type='fact' AND predicate=? "
        f"AND {scope_clause}",
        (left, right, predicate, scope_id),
    ).fetchone()
    if row is not None:
        edge_id = int(row[0])
        valid_to, raw_meta, old_supports = row[1], row[2], int(row[3] or 0)
        existing_cols = tuple(row[4:11])
        old_evidence = _evidence_ids(raw_meta)
        if valid_to is None:
            if evidence and evidence in old_evidence:
                return "duplicate"
            merged = _merge_fact_columns(existing_cols, columns)
            connection.execute(
                "UPDATE memory_edges SET supports=supports+1, metadata=?, "
                "category=?, slot=?, polarity=?, confidence=?, anchor_worthy=?, "
                "anchor_reason=?, functional=? WHERE edge_id=?",
                (
                    _fact_meta(fact, evidence, raw_meta, merged),
                    merged["category"],
                    merged["slot"],
                    merged["polarity"],
                    merged["confidence"],
                    merged["anchor_worthy"],
                    merged["anchor_reason"],
                    merged["functional"],
                    edge_id,
                ),
            )
            close_conflicting_facts(
                connection,
                left,
                edge_id,
                right,
                predicate,
                merged["slot"],
                merged["functional"],
                now,
            )
            return "updated"
        merged = _merge_fact_columns(existing_cols, columns)
        all_old_ids = list(dict.fromkeys(old_evidence))
        statuses = _node_statuses(
            connection,
            all_old_ids + ([evidence] if evidence else []),
        )
        active_old = [
            item for item in all_old_ids if _is_active_status(statuses.get(item))
        ]
        dropped = [item for item in all_old_ids if item not in active_old]
        active_evidence = list(active_old)
        if (
            evidence
            and _is_active_status(statuses.get(evidence))
            and evidence not in active_evidence
        ):
            active_evidence.append(evidence)
        support_count = (
            len(active_evidence) if active_evidence else max(1, old_supports)
        )
        connection.execute(
            "UPDATE memory_edges SET valid_to=NULL, valid_from=?, supports=?, "
            "contradicts=0, metadata=?, category=?, slot=?, polarity=?, "
            "confidence=?, anchor_worthy=?, anchor_reason=?, functional=? "
            "WHERE edge_id=?",
            (
                now,
                support_count,
                _reopen_meta_json(raw_meta, active_evidence, now, dropped, merged),
                merged["category"],
                merged["slot"],
                merged["polarity"],
                merged["confidence"],
                merged["anchor_worthy"],
                merged["anchor_reason"],
                merged["functional"],
                edge_id,
            ),
        )
        close_conflicting_facts(
            connection,
            left,
            edge_id,
            right,
            predicate,
            merged["slot"],
            merged["functional"],
            now,
        )
        return "inserted"
    close_conflicting_facts(
        connection,
        left,
        None,
        right,
        predicate,
        columns["slot"],
        columns["functional"],
        now,
    )
    connection.execute(
        "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
        "created_at, metadata, valid_from, supports, contradicts, category, "
        "slot, polarity, confidence, anchor_worthy, anchor_reason, functional, "
        "scope_id) VALUES (?, ?, 'fact', ?, 1.0, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            left,
            right,
            predicate,
            now,
            _fact_meta(fact, evidence),
            now,
            columns["category"],
            columns["slot"],
            columns["polarity"],
            columns["confidence"],
            columns["anchor_worthy"],
            columns["anchor_reason"],
            columns["functional"],
            scope_id,
        ),
    )
    return "inserted"


def reconcile_superseded_memories(
    memory_ids: list[str] | set[str],
    *,
    db_path: str | None = None,
    now: str | None = None,
    reason: str = "superseded",
) -> dict[str, int]:
    """Close facts supported only by retired memories; recompute mixed support."""
    retired = {str(item) for item in memory_ids or [] if str(item)}
    result: dict[str, int] = {"examined": 0, "closed": 0, "updated_support": 0}
    if not retired:
        return result
    now = now or datetime.now().isoformat()
    changed: set[str] = set()
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT edge_id, from_id, to_id, metadata, supports FROM memory_edges "
            "WHERE type='fact' AND valid_to IS NULL ORDER BY edge_id"
        ).fetchall()
        statuses: dict[str, str] = {}
        evidence_ids: set[str] = set()
        for _edge_id, _from_id, _to_id, raw, _supports in rows:
            evidence_ids.update(_evidence_ids(raw))
        statuses = _node_statuses(connection, list(evidence_ids))
        for edge_id, from_id, to_id, raw, supports in rows:
            evidence = _evidence_ids(raw)
            if not any(item in retired for item in evidence):
                continue
            result["examined"] += 1
            active: list[str] = []
            removed: list[str] = []
            for item in evidence:
                if item in retired or not _is_active_status(statuses.get(item)):
                    removed.append(item)
                    continue
                if item not in active:
                    active.append(item)
            changed.update(str(item) for item in (from_id, to_id) if item)
            if not active:
                _close_fact_edge(
                    connection,
                    int(edge_id),
                    now,
                    reason,
                    extra_meta={"superseded_memory_ids": removed},
                )
                result["closed"] += 1
                continue
            meta: dict[str, Any] = {}
            try:
                loaded = json.loads(raw) if raw else {}
                if isinstance(loaded, dict):
                    meta = loaded
            except (TypeError, ValueError):
                meta = {}
            meta["evidence"] = active
            prior = meta.get("superseded_evidence")
            prior_removed = (
                [str(item) for item in prior] if isinstance(prior, list) else []
            )
            meta["superseded_evidence"] = list(dict.fromkeys(prior_removed + removed))
            connection.execute(
                "UPDATE memory_edges SET supports=?, metadata=? WHERE edge_id=?",
                (
                    len(active),
                    json.dumps(meta, ensure_ascii=False),
                    int(edge_id),
                ),
            )
            result["updated_support"] += 1
        _clear_pending_reconcile(connection, retired)
    _refresh_changed_anchors(changed, db_path)
    return result


def _meta_list(raw: Any, key: str) -> list[str]:
    meta = _load_fact_meta(raw)
    value = meta.get(key)
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


def restore_fact_evidence(
    memory_ids: list[str] | set[str],
    *,
    db_path: str | None = None,
    now: str | None = None,
) -> dict[str, int]:
    """Restore facts whose evidence was retired and now is active again."""
    requested = {str(item) for item in memory_ids or [] if str(item)}
    result: dict[str, int] = {"restored": 0, "updated_support": 0}
    if not requested:
        return result
    now = now or datetime.now().isoformat()
    changed: set[str] = set()
    with store.connect(db_path) as connection:
        statuses = _node_statuses(connection, list(requested))
        restored = {item for item in requested if _is_active_status(statuses.get(item))}
        if not restored:
            return result
        closed_rows = connection.execute(
            "SELECT edge_id, from_id, to_id, metadata FROM memory_edges "
            "WHERE type='fact' AND valid_to IS NOT NULL ORDER BY edge_id"
        ).fetchall()
        for edge_id, from_id, to_id, raw in closed_rows:
            meta = _load_fact_meta(raw)
            reason = str(meta.get("closed_reason") or "")
            if reason in ("contradicted", "reconciled_conflict"):
                continue
            candidates: list[str] = []
            for source in (
                _evidence_ids(raw),
                _meta_list(raw, "superseded_memory_ids"),
                _meta_list(raw, "superseded_evidence"),
            ):
                for item in source:
                    if item not in candidates:
                        candidates.append(item)
            if not any(item in restored for item in candidates):
                continue
            statuses = _node_statuses(connection, candidates)
            active = [
                item for item in candidates if _is_active_status(statuses.get(item))
            ]
            if not any(item in restored for item in active):
                continue
            dropped = [item for item in candidates if item not in active]
            connection.execute(
                "UPDATE memory_edges SET valid_to=NULL, "
                "valid_from=COALESCE(valid_from, ?), supports=?, contradicts=0, "
                "metadata=? WHERE edge_id=?",
                (
                    now,
                    len(active),
                    _reopen_meta_json(raw, active, now, dropped),
                    int(edge_id),
                ),
            )
            changed.update(str(item) for item in (from_id, to_id) if item)
            result["restored"] += 1
        active_rows = connection.execute(
            "SELECT edge_id, from_id, to_id, metadata FROM memory_edges "
            "WHERE type='fact' AND valid_to IS NULL ORDER BY edge_id"
        ).fetchall()
        for edge_id, from_id, to_id, raw in active_rows:
            meta = _load_fact_meta(raw)
            superseded = meta.get("superseded_evidence")
            if not isinstance(superseded, list):
                continue
            restored_here = [str(item) for item in superseded if str(item) in restored]
            if not restored_here:
                continue
            evidence = _evidence_ids(raw)
            for item in restored_here:
                if item not in evidence:
                    evidence.append(item)
            remaining = [str(item) for item in superseded if str(item) not in restored]
            meta["evidence"] = evidence
            if remaining:
                meta["superseded_evidence"] = remaining
            else:
                meta.pop("superseded_evidence", None)
            connection.execute(
                "UPDATE memory_edges SET supports=?, metadata=? WHERE edge_id=?",
                (
                    len(evidence),
                    json.dumps(meta, ensure_ascii=False),
                    int(edge_id),
                ),
            )
            changed.update(str(item) for item in (from_id, to_id) if item)
            result["updated_support"] += 1
        _clear_pending_reconcile(connection, requested)
    _refresh_changed_anchors(changed, db_path)
    return result


def replay_pending_reconciles(
    db_path: str | None = None, *, now: str | None = None
) -> dict[str, int]:
    """Replay the pending ledger; unknown ids are retried then dropped with a warning."""
    entries = pending_reconciles(db_path)
    result: dict[str, int] = {
        "pending": len(entries),
        "replayed": 0,
        "restored": 0,
        "reconciled": 0,
        "failed": 0,
        "dropped": 0,
        "remaining": len(entries),
    }
    if not entries:
        return result
    reasons = {
        str(item.get("memory_id")): str(item.get("reason") or "")
        for item in entries
        if item.get("memory_id")
    }
    ids = sorted(reasons)
    statuses = node_statuses(ids, db_path=db_path)
    active_ids = [
        mid for mid in ids if mid in statuses and _is_active_status(statuses[mid])
    ]
    retired_ids = [
        mid for mid in ids if mid in statuses and not _is_active_status(statuses[mid])
    ]
    unknown_ids = [mid for mid in ids if mid not in statuses]
    if active_ids:
        try:
            restore_fact_evidence(active_ids, db_path=db_path, now=now)
            result["restored"] += len(active_ids)
            result["replayed"] += len(active_ids)
        except Exception as e:  # noqa: BLE001 - keep failed entries for retry
            logger.warning(f"[graph] pending reconcile restore failed: {e}")
            result["failed"] += len(active_ids)
    grouped: dict[str, list[str]] = {}
    for mid in retired_ids:
        grouped.setdefault(reasons.get(mid) or "reconciled", []).append(mid)
    for reason, group_ids in grouped.items():
        try:
            reconcile_superseded_memories(
                group_ids, db_path=db_path, now=now, reason=reason
            )
            result["reconciled"] += len(group_ids)
            result["replayed"] += len(group_ids)
        except Exception as e:  # noqa: BLE001 - keep failed entries for retry
            logger.warning(f"[graph] pending reconcile replay failed: {e}")
            result["failed"] += len(group_ids)
    dropped: list[tuple[str, int]] = []
    if unknown_ids:
        unknown_set = set(unknown_ids)
        stamp = now or datetime.now().isoformat()
        try:
            with store.connect(db_path) as connection:
                kept: list[dict[str, Any]] = []
                for item in _pending_entries(connection):
                    mid = str(item.get("memory_id") or "")
                    if mid in unknown_set:
                        attempts = int(item.get("attempts") or 0) + 1
                        if attempts >= MAX_PENDING_RECONCILE_ATTEMPTS:
                            dropped.append((mid, attempts))
                            continue
                        item["attempts"] = attempts
                        item["updated_at"] = stamp
                    kept.append(item)
                _store_pending_entries(connection, kept)
        except Exception as e:  # noqa: BLE001 - keep the ledger for the next retry
            logger.warning(f"[graph] pending reconcile unknown-id update failed: {e}")
            dropped = []
    for mid, attempts in dropped:
        logger.warning(
            "[graph] pending reconcile dropped unknown memory id after %s attempts: %s",
            attempts,
            mid,
        )
    result["dropped"] = len(dropped)
    result["failed"] += len(unknown_ids) - len(dropped)
    result["remaining"] = len(pending_reconciles(db_path))
    return result


def current_facts(connection: sqlite3.Connection, subject: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT to_id, predicate, supports, contradicts, valid_from FROM memory_edges "
        "WHERE from_id=? AND type='fact' AND valid_to IS NULL "
        "ORDER BY supports DESC, predicate",
        (_canonical_entity_id(subject),),
    ).fetchall()
    return [
        {
            "object": row[0],
            "predicate": row[1],
            "supports": row[2],
            "contradicts": row[3],
            "valid_from": row[4],
        }
        for row in rows
    ]


def store_facts(
    parsed: dict[str, dict[str, Any]],
    *,
    db_path: str | None = None,
    now: str | None = None,
    memory_texts: dict[str, str] | None = None,
) -> dict[str, int]:
    parsed = anchor_validation.validate_parsed_facts(
        parsed, db_path=db_path, memory_texts=memory_texts
    )
    counts = {"inserted": 0, "updated": 0, "skipped": 0}
    changed: set[str] = set()
    with store.connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for memory_id, item in parsed.items():
            for fact in item.get("facts") or []:
                action = merge_fact(
                    connection, fact, memory_id, now=now, changed=changed
                )
                counts[action] = counts.get(action, 0) + 1
        connection.commit()
    _refresh_changed_anchors(changed, db_path)
    return counts


def consolidate_facts(
    connection: sqlite3.Connection, *, min_support: int = 2, now: str | None = None
) -> int:
    """Promote supported, non-conflicting facts to full weight."""
    now = now or datetime.now().isoformat()
    rows = connection.execute(
        "SELECT edge_id FROM memory_edges WHERE valid_to IS NULL "
        "AND supports >= ? AND contradicts = 0",
        (max(1, int(min_support)),),
    ).fetchall()
    for (edge_id,) in rows:
        connection.execute(
            "UPDATE memory_edges SET weight=1.0 WHERE edge_id=?", (edge_id,)
        )
    return len(rows)


def store_batch(
    results: dict[str, dict[str, Any]],
    *,
    db_path: str | None = None,
    now: str | None = None,
) -> int:
    if not results:
        return 0
    total = 0
    changed: set[str] = set()
    with store.connect(db_path) as connection:
        for memory_id, parsed in results.items():
            total += upsert_entities(
                connection, memory_id, parsed, now=now, changed=changed
            )
    _refresh_changed_anchors(changed, db_path)
    return total
