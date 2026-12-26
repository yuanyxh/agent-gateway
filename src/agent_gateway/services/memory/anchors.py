"""Memory anchors: implicit self anchor, promotion, resolution and profiles."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import datetime
from functools import lru_cache
from typing import Any

import numpy as np

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.scope import (
    active_scope_id,
    current_principal,
    current_scope_filter,
    current_scope_ref,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import parse_json_object
from agent_gateway.core.principal import ScopeFilter, ScopeRef
from agent_gateway.services.memory import entities as entity_store
from agent_gateway.services.memory import store
from agent_gateway.services.memory.anchor_embeddings import (
    _maybe_refresh_embedding,
    refresh_anchor_embedding,
)
from agent_gateway.services.memory.anchor_facts import (
    SELF_ENTITY_ID,
    SELF_ENTITY_NAME,
    SELF_ROLE,
    display_name,
    is_reserved_self_name,
    is_shared_scope_id,
    is_self_entity,
    is_self_role,
    load_anchor_facts,
    normalize_alias,
    resolve_anchor_row,
    self_entity_id,
    self_entity_name,
)
from agent_gateway.services.memory.anchor_relations import (
    RELATED_FACTS_PER_ANCHOR,
    RELATED_MAX_HOPS,
    iter_neighbor_edges,
    related_anchor_profiles,
)

logger = setup_logging("server")

IMPLICIT_SELF_NAME = SELF_ENTITY_NAME
ALIAS_ROLE_SELF_REF = "self_ref"
ALIAS_ROLE_SELF_NAME = "self_name"
ALIAS_ROLE_SELF_LABEL = "self_label"
ALIAS_SOURCE_EXTRACT = "entity_extract"
ALIAS_SOURCE_LEGACY = "legacy"
ALIAS_SOURCE_IDENTITY = "identity"
ALIAS_SOURCE_RESERVED = "reserved"
ALIAS_SCAN_LIMIT = 2000


SQLITE_CHUNK = 500


def anchor_facts_user_id(context: TenantContext | None = None) -> str:
    from agent_gateway.services.memory import anchor_facts

    return anchor_facts.current_user_id(context=context)


def _ctx(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _bound_scope_id(
    context: TenantContext | None = None,
    connection: sqlite3.Connection | None = None,
) -> str:
    ref = current_scope_ref()
    if ref is not None:
        return ref.scope_id
    bound = current_scope_filter()
    if bound is not None:
        return bound.active_scope_id
    return active_scope_id(context, connection)


def _scope_filter(
    scope_filter: ScopeFilter | None = None,
    context: TenantContext | None = None,
    connection: sqlite3.Connection | None = None,
) -> ScopeFilter | None:
    if scope_filter is not None:
        return scope_filter
    bound = current_scope_filter()
    if bound is not None:
        return bound
    return None


def _scope_filter_from_id(scope_id: str | None) -> ScopeFilter | None:
    text = str(scope_id or "").strip()
    if not text:
        return None
    tenant = "local"
    if text.startswith("tenant_public:"):
        tenant = text.split(":", 1)[1]
    elif text.startswith("tenant:"):
        tenant = text.split(":", 1)[1]
    elif text.startswith("personal:"):
        rest = text.split(":", 1)[1]
        if ":" in rest:
            tenant = rest.split(":", 1)[0]
    try:
        return ScopeFilter(
            tenant_id=tenant,
            readable_scope_ids=(text,),
            active_scope_id=text,
            mode="personal",
        )
    except Exception:  # noqa: BLE001 - scope strings come from stored rows
        return None


def _layout(context: TenantContext | None) -> StorageLayout:
    return StorageLayout.from_config(_ctx(context))


def _sql_chunks(items: list[str], size: int = SQLITE_CHUNK) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def canonical_entity_id(name: str, scope_id: str = "", user_id: str = "") -> str:
    if is_reserved_self_name(name):
        return self_entity_id(scope_id, user_id) if scope_id else SELF_ENTITY_ID
    return entity_store.entity_id(name, scope_id)


def _now() -> str:
    return datetime.now().isoformat()


def record_aliases(
    connection: sqlite3.Connection,
    entity_id: str,
    aliases: Iterable[str] | None,
    *,
    scope: str = "",
    scope_id: str = "",
    now: str | None = None,
    role: str = "",
    source: str = "",
    owner_user_id: str = "",
) -> int:
    now = now or _now()
    written = 0
    for raw in aliases or []:
        alias = str(raw or "").strip()
        key = normalize_alias(alias)
        if not alias or not key:
            continue
        cursor = connection.execute(
            "INSERT OR IGNORE INTO entity_aliases "
            "(alias_key, scope, scope_id, entity_id, alias, created_at, role, "
            "source, owner_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                scope,
                scope_id,
                str(entity_id),
                alias,
                now,
                role,
                source,
                str(owner_user_id or ""),
            ),
        )
        written += cursor.rowcount
        if role or source:
            connection.execute(
                "UPDATE entity_aliases SET "
                "role=CASE WHEN ?!='' THEN ? ELSE role END, "
                "source=CASE WHEN ?!='' THEN ? ELSE source END "
                "WHERE alias_key=? AND scope=? AND scope_id=? AND entity_id=? "
                "AND owner_user_id=?",
                (
                    role,
                    role,
                    source,
                    source,
                    key,
                    scope,
                    scope_id,
                    str(entity_id),
                    str(owner_user_id or ""),
                ),
            )
    return written


def record_self_alias(
    connection: sqlite3.Connection,
    entity_id: str,
    alias: str,
    *,
    role: str,
    source: str,
    scope: str = "",
    scope_id: str = "",
    now: str | None = None,
    owner_user_id: str = "",
) -> bool:
    alias = str(alias or "").strip()
    key = normalize_alias(alias)
    if not alias or not key:
        return False
    now = now or _now()
    row = connection.execute(
        "SELECT entity_id, alias, role, source FROM entity_aliases "
        "WHERE alias_key=? AND scope=? AND scope_id=? AND owner_user_id=?",
        (key, scope, scope_id, str(owner_user_id or "")),
    ).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO entity_aliases "
            "(alias_key, scope, scope_id, entity_id, alias, created_at, role, "
            "source, owner_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                scope,
                scope_id,
                str(entity_id),
                alias,
                now,
                role,
                source,
                str(owner_user_id or ""),
            ),
        )
        return True
    if str(row[0]) != str(entity_id):
        return False
    if (str(row[1]), str(row[2] or ""), str(row[3] or "")) == (
        alias,
        role,
        source,
    ):
        return False
    connection.execute(
        "UPDATE entity_aliases SET alias=?, role=?, source=? "
        "WHERE alias_key=? AND scope=? AND scope_id=? AND entity_id=? "
        "AND owner_user_id=?",
        (
            alias,
            role,
            source,
            key,
            scope,
            scope_id,
            str(entity_id),
            str(owner_user_id or ""),
        ),
    )
    return True


def _sync_entity_aliases(
    connection: sqlite3.Connection, entity_id: str, now: str
) -> int:
    row = connection.execute(
        "SELECT name, aliases, scope_id, owner_user_id FROM entities WHERE entity_id=?",
        (entity_id,),
    ).fetchone()
    if row is None:
        return 0
    names = [str(row[0] or "").strip()]
    try:
        parsed = json.loads(row[1]) if row[1] else []
    except (TypeError, ValueError):
        parsed = []
    if isinstance(parsed, list):
        names.extend(str(item).strip() for item in parsed if str(item).strip())
    return record_aliases(
        connection,
        entity_id,
        names,
        scope_id=str(row[2] or ""),
        now=now,
        owner_user_id=str(row[3] or ""),
    )


def ensure_default_anchors(
    user_id: str | sqlite3.Connection = "",
    scope: ScopeRef | None = None,
    *,
    db_path: str | None = None,
    now: str | None = None,
    refresh_embedding: bool = True,
    context: TenantContext | None = None,
    connection: sqlite3.Connection | None = None,
) -> str:
    now = now or _now()
    explicit = connection
    if isinstance(user_id, sqlite3.Connection):
        explicit = user_id
        user = scope.user_id if scope is not None else str(_ctx(context).user_id)
    else:
        user = str(user_id or _ctx(context).user_id or "")
    canonical_id: str = self_entity_id("")
    embedding_missing = True
    scope_value = ""
    legacy_ctx = context
    if legacy_ctx is None:
        from agent_gateway.core.tenant import current_tenant_context

        legacy_ctx = current_tenant_context()
    unscoped_local = legacy_ctx is None or (
        str(getattr(legacy_ctx, "tenant_id", "") or "") == "local"
        and not str(getattr(legacy_ctx, "user_id", "") or "").strip()
    )
    legacy = (
        scope is None
        and explicit is None
        and unscoped_local
        and current_scope_ref() is None
        and current_scope_filter() is None
        and current_principal() is None
    )

    def _ensure(conn: sqlite3.Connection) -> None:
        nonlocal canonical_id, embedding_missing, scope_value
        if legacy:
            scope_value = ""
            label = user or ""
            canonical_id = SELF_ENTITY_ID
            owner = ""
        elif scope is not None:
            scope_value = scope.scope_id
            label = scope.user_id or user
            canonical_id = self_entity_id(scope_value, label)
            owner = label or ""
        else:
            scope_value = _bound_scope_id(context, conn)
            if is_shared_scope_id(scope_value):
                if not user:
                    raise ValueError("shared scope self identity requires a user_id")
                label = user
            else:
                label = user or scope_value
            canonical_id = self_entity_id(scope_value, user if user else "")
            owner = label or ""
        alias_key = normalize_alias(SELF_ENTITY_NAME)
        entity = conn.execute(
            "SELECT 1 FROM entities WHERE entity_id=?", (canonical_id,)
        ).fetchone()
        if entity is None and scope_value and owner:
            from agent_gateway.services.memory import self_migration_v13

            self_migration_v13.reconcile_self_scope(conn, scope_value, owner, now=now)
            entity = conn.execute(
                "SELECT 1 FROM entities WHERE entity_id=?", (canonical_id,)
            ).fetchone()
        anchor = conn.execute(
            "SELECT status, protected, implicit, scope, kind, priority, embedding, "
            "role FROM anchors WHERE entity_id=? AND scope_id=? AND owner_user_id=?",
            (canonical_id, scope_value, owner),
        ).fetchone()
        canonical_alias = conn.execute(
            "SELECT entity_id FROM entity_aliases "
            "WHERE alias_key=? AND scope=? AND scope_id=? AND owner_user_id=?",
            (alias_key, label, scope_value, owner),
        ).fetchone()
        complete = (
            entity is not None
            and anchor is not None
            and str(anchor[0] or "") == "active"
            and bool(anchor[1])
            and bool(anchor[2])
            and str(anchor[3] or "") == label
            and str(anchor[4] or "") == "person"
            and int(anchor[5] or 0) >= 10
            and is_self_role(anchor[7])
            and canonical_alias is not None
            and str(canonical_alias[0]) == canonical_id
        )
        embedding_missing = anchor is None or anchor[6] is None
        if complete:
            return
        entity_name = self_entity_name(
            scope_value, label if is_shared_scope_id(scope_value) else ""
        )
        conn.execute(
            "INSERT INTO entities "
            "(entity_id, name, type, aliases, metadata, created_at, updated_at, "
            "scope_id, owner_user_id) VALUES (?, ?, 'person', '[]', '{}', ?, ?, ?, ?) "
            "ON CONFLICT(entity_id) DO NOTHING",
            (canonical_id, entity_name, now, now, scope_value, owner),
        )
        conn.execute(
            "INSERT INTO anchors "
            "(entity_id, kind, scope, priority, status, protected, implicit, "
            "role, use_count, created_at, updated_at, metadata, scope_id, "
            "owner_user_id) "
            "VALUES (?, 'person', ?, 10, 'active', 1, 1, ?, 0, ?, ?, '{}', ?, ?) "
            "ON CONFLICT(entity_id, scope_id, owner_user_id) DO UPDATE SET "
            "kind=CASE WHEN anchors.kind='' THEN 'person' ELSE anchors.kind END, "
            "scope=excluded.scope, priority=MAX(anchors.priority, 10), "
            "status='active', protected=1, implicit=1, role=?, "
            "owner_user_id=excluded.owner_user_id, "
            "updated_at=excluded.updated_at",
            (
                canonical_id,
                label,
                SELF_ROLE,
                now,
                now,
                scope_value,
                owner,
                SELF_ROLE,
            ),
        )
        conn.execute(
            "INSERT INTO entity_aliases "
            "(alias_key, scope, scope_id, entity_id, alias, created_at, role, "
            "source, owner_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(alias_key, scope_id, scope, owner_user_id) DO UPDATE SET "
            "entity_id=excluded.entity_id, alias=excluded.alias, "
            "role=excluded.role, source=excluded.source",
            (
                alias_key,
                label,
                scope_value,
                canonical_id,
                SELF_ENTITY_NAME,
                now,
                ALIAS_ROLE_SELF_LABEL,
                ALIAS_SOURCE_RESERVED,
                owner,
            ),
        )
        if label and not is_shared_scope_id(scope_value):
            conn.execute(
                "INSERT INTO entity_aliases "
                "(alias_key, scope, scope_id, entity_id, alias, created_at, role, "
                "source, owner_user_id) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(alias_key, scope_id, scope, owner_user_id) DO UPDATE SET "
                "entity_id=excluded.entity_id, alias=excluded.alias, "
                "role=excluded.role, source=excluded.source",
                (
                    alias_key,
                    scope_value,
                    canonical_id,
                    SELF_ENTITY_NAME,
                    now,
                    ALIAS_ROLE_SELF_LABEL,
                    ALIAS_SOURCE_RESERVED,
                    owner,
                ),
            )

    if explicit is not None:
        _ensure(explicit)
    else:
        with store.connect(db_path) as opened:
            _ensure(opened)
    if (
        refresh_embedding
        and (explicit is None or db_path is not None)
        and config.memory_anchors_fuzzy_match(context)
        and embedding_missing
    ):
        _maybe_refresh_embedding(canonical_id, db_path=db_path, context=context)
    return canonical_id


def _entity_metrics(
    connection: sqlite3.Connection, entity_ids: set[str] | None = None
) -> dict[str, dict[str, int]]:
    metrics: dict[str, dict[str, int]] = {}
    if entity_ids is not None:
        ids = sorted(str(item) for item in entity_ids if item)
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        mention_rows = connection.execute(
            "SELECT em.entity_id, COUNT(*), MAX(CASE WHEN json_valid(n.metadata) "
            "THEN CAST(COALESCE(json_extract(n.metadata, '$.importance'), 5) AS INTEGER) "
            "ELSE 5 END) FROM entity_mentions em "
            "JOIN memory_nodes n ON n.node_id=em.memory_id AND n.status='active' "
            f"WHERE em.entity_id IN ({placeholders}) GROUP BY em.entity_id",
            ids,
        ).fetchall()
        degree: dict[str, int] = {}
        for column in ("from_id", "to_id"):
            for entity_id, count in connection.execute(
                f"SELECT {column}, COUNT(*) FROM memory_edges "
                "WHERE type='fact' AND valid_to IS NULL AND "
                f"{column} IN ({placeholders}) GROUP BY {column}",
                ids,
            ):
                key = str(entity_id)
                degree[key] = degree.get(key, 0) + int(count or 0)
    else:
        mention_rows = connection.execute(
            "SELECT em.entity_id, COUNT(*), MAX(CASE WHEN json_valid(n.metadata) "
            "THEN CAST(COALESCE(json_extract(n.metadata, '$.importance'), 5) AS INTEGER) "
            "ELSE 5 END) FROM entity_mentions em "
            "JOIN memory_nodes n ON n.node_id=em.memory_id AND n.status='active' "
            "GROUP BY em.entity_id"
        ).fetchall()
        degree = {}
        for column in ("from_id", "to_id"):
            for entity_id, count in connection.execute(
                f"SELECT {column}, COUNT(*) FROM memory_edges "
                "WHERE type='fact' AND valid_to IS NULL GROUP BY "
                f"{column}"
            ):
                key = str(entity_id)
                degree[key] = degree.get(key, 0) + int(count or 0)
    for entity_id, mentions, importance in mention_rows:
        metrics[str(entity_id)] = {
            "mentions": int(mentions or 0),
            "degree": 0,
            "importance": int(importance or 5),
        }
    for entity_id, value in degree.items():
        metrics.setdefault(entity_id, {"mentions": 0, "degree": 0, "importance": 5})[
            "degree"
        ] = value
    return metrics


def _meets_threshold(
    metric: dict[str, int], context: TenantContext | None = None
) -> bool:
    if metric["mentions"] < config.memory_anchors_min_mentions(context):
        return False
    return bool(
        metric["degree"] >= config.memory_anchors_min_fact_degree(context)
        or metric["importance"] >= config.memory_anchors_min_importance(context)
    )


def _score(metric: dict[str, int], context: TenantContext | None = None) -> float:
    mentions_weight = config.yaml_value(
        "memory.anchors.score.mentionsWeight", 1.0, context=context
    )
    degree_weight = config.yaml_value(
        "memory.anchors.score.degreeWeight", 0.5, context=context
    )
    importance_weight = config.yaml_value(
        "memory.anchors.score.importanceWeight", 0.1, context=context
    )
    return (
        float(mentions_weight) * float(metric["mentions"])
        + float(degree_weight) * float(metric["degree"])
        + float(importance_weight) * float(metric["importance"])
    )


def promote_entity(
    entity_id: str,
    *,
    explicit: bool = False,
    kind: str = "",
    scope: str = "",
    priority: int = 5,
    db_path: str | None = None,
    now: str | None = None,
    refresh_embedding: bool = True,
    context: TenantContext | None = None,
) -> bool:
    now = now or _now()
    entity_id = str(entity_id or "")
    if not entity_id:
        return False
    with store.connect(db_path) as connection:
        exists = connection.execute(
            "SELECT scope_id, owner_user_id FROM entities WHERE entity_id=?",
            (entity_id,),
        ).fetchone()
        if exists is None:
            return False
        entity_scope = str(exists[0] or "")
        entity_owner = str(exists[1] or "")
        if not explicit:
            metric = _entity_metrics(connection, {entity_id}).get(entity_id)
            if not metric or not _meets_threshold(metric, context):
                return False
        _sync_entity_aliases(connection, entity_id, now)
        connection.execute(
            "INSERT INTO anchors "
            "(entity_id, kind, scope, priority, status, protected, implicit, "
            "use_count, created_at, updated_at, metadata, scope_id, owner_user_id) "
            "VALUES (?, ?, ?, ?, 'active', 0, 0, 0, ?, ?, '{}', ?, ?) "
            "ON CONFLICT(entity_id, scope_id, owner_user_id) DO UPDATE SET "
            "kind=COALESCE(NULLIF(excluded.kind, ''), anchors.kind), "
            "scope=CASE WHEN excluded.scope!='' THEN excluded.scope "
            "ELSE anchors.scope END, "
            "priority=MAX(anchors.priority, excluded.priority), "
            "status='active', updated_at=excluded.updated_at",
            (
                entity_id,
                kind,
                str(scope or ""),
                int(priority),
                now,
                now,
                entity_scope,
                entity_owner,
            ),
        )
    if refresh_embedding:
        refresh_anchor_embedding(entity_id, db_path=db_path, now=now, context=context)
    try:
        from agent_gateway.services.memory import anchor_summary_refresh

        runtime = anchor_summary_refresh.current_refresh_runtime()
        if runtime is not None:
            runtime.notify_changed([entity_id], db_path=db_path)
    except Exception as e:  # noqa: BLE001 - summary trigger is best-effort
        logger.warning(f"[anchor_summary] promote trigger failed: {e}")
    return True


def auto_promote(
    entity_ids: list[str] | None = None,
    *,
    db_path: str | None = None,
    now: str | None = None,
    refresh_embedding: bool = True,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
) -> dict[str, Any]:
    now = now or _now()
    promoted_ids: list[str] = []
    self_id = SELF_ENTITY_ID
    effective_scope = _scope_filter(scope_filter, context)
    if (
        effective_scope is None
        and current_scope_filter() is None
        and current_principal() is None
    ):
        effective_scope = None
    elif effective_scope is None:
        active = _bound_scope_id(context)
        effective_scope = _scope_filter_from_id(active)
    allowed = (
        set(effective_scope.readable_scope_ids) if effective_scope is not None else None
    )
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT entity_id, status, protected, implicit, scope_id FROM anchors"
        ).fetchall()
        anchors = {
            str(row[0]): {
                "status": str(row[1] or ""),
                "protected": bool(row[2]),
                "implicit": bool(row[3]),
                "scope_id": str(row[4] or ""),
            }
            for row in rows
            if allowed is None or str(row[4] or "") in allowed
        }
        entity_scopes = {
            str(row[0]): str(row[1] or "")
            for row in connection.execute("SELECT entity_id, scope_id FROM entities")
            if allowed is None or str(row[1] or "") in allowed
        }
        entity_owners = {
            str(row[0]): str(row[1] or "")
            for row in connection.execute(
                "SELECT entity_id, owner_user_id FROM entities"
            )
        }
        existing_active = {
            eid
            for eid, row in anchors.items()
            if row["status"] == "active"
            and not row["protected"]
            and not row["implicit"]
        }
        if entity_ids is None:
            metrics = _entity_metrics(connection)
            candidates = {eid for eid in metrics if eid in entity_scopes}
        else:
            candidates = {str(i) for i in entity_ids if i and str(i) in entity_scopes}
            metrics = _entity_metrics(connection, candidates | existing_active)
        self_ids = {self_id}
        self_ids.update(
            str(row[0])
            for row in connection.execute(
                "SELECT entity_id FROM anchors WHERE role='self' "
                "UNION SELECT entity_id FROM entities "
                "WHERE lower(name) IN ('self', '用户')"
            )
        )
        candidates -= self_ids
        examined = len(candidates)
        eligible: list[tuple[float, str]] = []
        for eid in candidates:
            if eid in existing_active:
                continue
            info = anchors.get(eid)
            if info and (info["protected"] or info["implicit"]):
                continue
            metric = metrics.get(eid)
            if not metric or not _meets_threshold(metric, context):
                continue
            eligible.append((_score(metric, context), eid))
        ranked_ids = existing_active | {eid for _, eid in eligible}
        ranked = sorted(
            (
                (
                    _score(
                        metrics.get(eid, {"mentions": 0, "degree": 0, "importance": 0}),
                        context,
                    ),
                    eid,
                )
                for eid in ranked_ids
            ),
            key=lambda item: (-item[0], item[1]),
        )
        keep = {eid for _, eid in ranked[: config.memory_anchors_auto_max(context)]}
        promoted = 0
        for _, eid in eligible:
            if eid not in keep:
                continue
            _sync_entity_aliases(connection, eid, now)
            scope_value = entity_scopes.get(eid, "")
            connection.execute(
                "INSERT INTO anchors "
                "(entity_id, kind, scope, priority, status, protected, implicit, "
                "use_count, created_at, updated_at, metadata, scope_id, "
                "owner_user_id) "
                "VALUES (?, '', '', 5, 'active', 0, 0, 0, ?, ?, '{}', ?, ?) "
                "ON CONFLICT(entity_id, scope_id, owner_user_id) DO UPDATE SET "
                "status='active', updated_at=excluded.updated_at",
                (eid, now, now, scope_value, entity_owners.get(eid, "")),
            )
            promoted += 1
            promoted_ids.append(eid)
        demoted = 0
        for eid in existing_active - keep:
            if allowed is None:
                connection.execute(
                    "UPDATE anchors SET status='inactive', updated_at=? WHERE entity_id=?",
                    (now, eid),
                )
            else:
                marks = ",".join("?" for _ in allowed)
                connection.execute(
                    f"UPDATE anchors SET status='inactive', updated_at=? "
                    f"WHERE entity_id=? AND scope_id IN ({marks})",
                    (now, eid, *sorted(allowed)),
                )
            demoted += 1
        if allowed is None:
            active = connection.execute(
                "SELECT COUNT(*) FROM anchors WHERE status='active' AND implicit=0"
            ).fetchone()[0]
        else:
            marks = ",".join("?" for _ in allowed)
            active = connection.execute(
                f"SELECT COUNT(*) FROM anchors WHERE status='active' AND implicit=0 "
                f"AND scope_id IN ({marks})",
                tuple(sorted(allowed)),
            ).fetchone()[0]
    if refresh_embedding:
        for eid in promoted_ids:
            refresh_anchor_embedding(eid, db_path=db_path, now=now, context=context)
    if promoted_ids:
        try:
            from agent_gateway.services.memory import anchor_summary_refresh

            runtime = anchor_summary_refresh.current_refresh_runtime()
            if runtime is not None:
                runtime.notify_changed(promoted_ids, db_path=db_path)
        except Exception as e:  # noqa: BLE001 - summary trigger is best-effort
            logger.warning(f"[anchor_summary] auto promote trigger failed: {e}")
    return {
        "promoted": promoted,
        "demoted": demoted,
        "examined": examined,
        "active": int(active or 0),
    }


def _merge_evidence_metadata(first: Any, second: Any) -> str:
    merged: dict[str, Any] = {}
    for raw in (first, second):
        try:
            loaded = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            merged.update(loaded)
    evidence: list[str] = []
    for raw in (first, second):
        try:
            loaded = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            loaded = {}
        items = loaded.get("evidence") if isinstance(loaded, dict) else None
        if isinstance(items, list):
            for item in items:
                text = str(item)
                if text and text not in evidence:
                    evidence.append(text)
    if evidence:
        merged["evidence"] = evidence[-50:]
    return json.dumps(merged, ensure_ascii=False)


def merge_anchors(
    source_entity_id: str,
    target_entity_id: str,
    *,
    db_path: str | None = None,
    refresh_embedding: bool = True,
) -> dict[str, Any]:
    from agent_gateway.services.memory import entity_merge

    merged: dict[str, Any] = entity_merge.merge_entities(
        source_entity_id,
        target_entity_id,
        decision="auto",
        reason="merge_anchors",
        db_path=db_path,
        refresh_embedding=refresh_embedding,
        allow_blocked_target=True,
    )
    return merged


def _fetch_alias_rows(
    connection: sqlite3.Connection,
    user_id: str,
    scope_filter: ScopeFilter | None = None,
) -> list[tuple[Any, ...]]:
    from agent_gateway.core.scope import legacy_unscoped_visible

    legacy = legacy_unscoped_visible()
    clauses = ["a.status='active'", "a.role != 'legacy_self'"]
    params: list[Any] = []
    if scope_filter is not None:
        allowed = list(scope_filter.readable_scope_ids)
        marks = ",".join("?" for _ in allowed)
        legacy_tail = " OR a.scope_id=''" if legacy else ""
        clauses.append(f"(a.scope_id IN ({marks}){legacy_tail})")
        params.extend(allowed)
        alias_tail = " OR ea.scope_id=''" if legacy else ""
        alias_clause = f"(ea.scope_id IN ({marks}){alias_tail})"
        params.extend(allowed)
        self_user = str(user_id or "").strip()
        if self_user and any(is_shared_scope_id(item) for item in allowed):
            alias_clause += (
                " AND (a.role<>'self' OR a.scope_id LIKE 'personal:%' "
                "OR (a.owner_user_id<>'' AND a.owner_user_id=?) "
                "OR (a.owner_user_id='' AND ea.scope=?))"
            )
            params.extend([self_user, self_user])
    else:
        clauses.append("(a.scope='' OR a.scope=?)")
        params.append(str(user_id or ""))
        alias_clause = "1=1"
    alias_match = (
        "(ea.scope_id='' OR a.scope_id='' OR ea.scope_id=a.scope_id)"
        if legacy
        else "ea.scope_id=a.scope_id"
    )
    entity_match = (
        "(e.scope_id='' OR a.scope_id='' OR e.scope_id=a.scope_id)"
        if legacy
        else "e.scope_id=a.scope_id"
    )
    limit = max(
        1,
        int(config.yaml_value("memory.anchors.aliasScanLimit", ALIAS_SCAN_LIMIT)),
    )
    sql = (
        "SELECT ea.alias_key, ea.alias, ea.entity_id, e.name, a.kind, "
        "a.priority, a.use_count, a.implicit, a.role, ea.role "
        "FROM entity_aliases ea "
        "JOIN anchors a ON a.entity_id=ea.entity_id "
        f"AND {alias_match} "
        "JOIN entities e ON e.entity_id=a.entity_id "
        f"AND {entity_match} "
        f"WHERE {' AND '.join(clauses)} AND {alias_clause} "
        "ORDER BY a.priority DESC, a.use_count DESC, ea.entity_id ASC "
        "LIMIT ?"
    )
    params.append(limit)
    rows: list[tuple[Any, ...]] = connection.execute(sql, params).fetchall()
    return rows


def _has_cjk_char(text: str) -> bool:
    return any(_is_han_char(ch) or "぀" <= ch <= "ヿ" for ch in text)


def _is_han_char(ch: str) -> bool:
    return "㐀" <= ch <= "鿿"


def _has_hangul_char(text: str) -> bool:
    return any("가" <= ch <= "힣" for ch in text)


@lru_cache(maxsize=256)
def _han_tokens(text: str) -> tuple[str, ...]:
    try:
        import jieba
    except ImportError:
        return ()
    jieba.setLogLevel(logging.WARNING)
    return tuple(jieba.lcut(text, HMM=False))


def _han_boundary_match(alias_key: str, text: str) -> bool:
    tokens = _han_tokens(text)
    if tokens:
        return alias_key in tokens
    start = 0
    while True:
        index = text.find(alias_key, start)
        if index < 0:
            return False
        before = text[index - 1] if index > 0 else ""
        after_index = index + len(alias_key)
        after = text[after_index] if after_index < len(text) else ""
        if not (before and _is_han_char(before)) and not (
            after and _is_han_char(after)
        ):
            return True
        start = index + 1


def _alias_matches(alias_key: str, text: str, *, self_ref: bool = False) -> bool:
    if not alias_key:
        return False
    if len(alias_key) < 2 and not self_ref:
        return False
    import re

    if alias_key.isascii():
        pattern = rf"(?<![a-z0-9]){re.escape(alias_key)}(?![a-z0-9])"
        return re.search(pattern, text) is not None
    if len(alias_key) == 1 and _is_han_char(alias_key):
        return _han_boundary_match(alias_key, text)
    if _has_cjk_char(alias_key):
        return alias_key in text
    if _has_hangul_char(alias_key):
        pattern = rf"(?<![가-힣]){re.escape(alias_key)}"
        return re.search(pattern, text) is not None
    pattern = rf"(?<!\w){re.escape(alias_key)}(?!\w)"
    return re.search(pattern, text) is not None


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom > 1e-10 else 0.0


def resolve_anchors(
    text: str,
    *,
    user_id: str = "",
    limit: int = 3,
    fuzzy: bool = True,
    fuzzy_floor: float | None = None,
    recall: bool = False,
    db_path: str | None = None,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
) -> list[dict[str, Any]]:
    if fuzzy_floor is None:
        fuzzy_floor = config.memory_anchors_fuzzy_floor(context)
    raw = str(text or "").strip()
    if not raw:
        return []
    limit = max(1, min(20, int(limit)))
    normalized = normalize_alias(raw)
    best: dict[str, dict[str, Any]] = {}
    effective_scope = _scope_filter(scope_filter)
    self_user = str(user_id or "").strip() or anchor_facts_user_id(context)
    with store.connect(db_path) as connection:
        rows = _fetch_alias_rows(connection, self_user, effective_scope)
        for (
            alias_key,
            alias,
            entity_id,
            name,
            kind,
            priority,
            use_count,
            implicit,
            anchor_role,
            alias_role,
        ) in rows:
            self_anchor = is_self_entity(
                str(entity_id), role=str(anchor_role or ""), implicit=bool(implicit)
            )
            if recall and self_anchor and str(alias_role or "") != ALIAS_ROLE_SELF_REF:
                continue
            if not _alias_matches(
                str(alias_key),
                normalized,
                self_ref=str(alias_role or "") == ALIAS_ROLE_SELF_REF,
            ):
                continue
            match_len = len(str(alias_key))
            current = best.get(str(entity_id))
            if current is None or match_len > current["_len"]:
                best[str(entity_id)] = {
                    "entity_id": str(entity_id),
                    "name": display_name(
                        str(entity_id),
                        str(name),
                        role=str(anchor_role or ""),
                        implicit=bool(implicit),
                    ),
                    "kind": str(kind or ""),
                    "matched_alias": str(alias),
                    "priority": int(priority or 0),
                    "match_kind": "alias",
                    "score": float(match_len),
                    "_len": match_len,
                    "_use_count": int(use_count or 0),
                }
        results = sorted(
            best.values(),
            key=lambda item: (
                -item["_len"],
                -item["priority"],
                -item["_use_count"],
                item["entity_id"],
            ),
        )[:limit]
        if fuzzy and len(results) < limit:
            results.extend(
                _fuzzy_matches(
                    connection,
                    raw,
                    results,
                    limit,
                    fuzzy_floor,
                    recall=recall,
                    context=context,
                    scope_filter=effective_scope,
                    user_id=self_user,
                )
            )
    for item in results:
        item.pop("_len", None)
        item.pop("_use_count", None)
    return results


def _fuzzy_matches(
    connection: sqlite3.Connection,
    text: str,
    existing: list[dict[str, Any]],
    limit: int,
    fuzzy_floor: float,
    *,
    recall: bool = False,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
    user_id: str = "",
) -> list[dict[str, Any]]:
    try:
        from agent_gateway.core import embedder as server_embed

        layout = _layout(context)
        model = layout.embedder_model
        query = server_embed.embed_query(text, layout)
    except Exception as e:  # noqa: BLE001 - fuzzy is an enhancement
        logger.warning(f"[anchors] fuzzy query embed failed: {e}")
        return []
    if query is None:
        return []
    query = np.asarray(query, dtype=np.float32)
    seen = {item["entity_id"] for item in existing}
    candidate_limit = max(
        1,
        int(
            config.yaml_value(
                "memory.anchors.fuzzyCandidateLimit", 200, context=context
            )
        ),
    )
    from agent_gateway.core.scope import legacy_unscoped_visible

    legacy = legacy_unscoped_visible()
    fuzzy_clauses = [
        "a.status='active'",
        "a.role != 'legacy_self'",
        "a.embedding IS NOT NULL",
    ]
    fuzzy_params: list[Any] = []
    if scope_filter is not None:
        allowed = list(scope_filter.readable_scope_ids)
        marks = ",".join("?" for _ in allowed)
        legacy_tail = " OR a.scope_id=''" if legacy else ""
        fuzzy_clauses.append(f"(a.scope_id IN ({marks}){legacy_tail})")
        fuzzy_params.extend(allowed)
        if str(user_id or "").strip() and any(
            is_shared_scope_id(item) for item in allowed
        ):
            fuzzy_clauses.append(
                "(a.role<>'self' OR a.scope_id LIKE 'personal:%' "
                "OR a.scope_id='' "
                "OR (a.owner_user_id<>'' AND a.owner_user_id=?) "
                "OR (a.owner_user_id='' AND a.scope=?))"
            )
            fuzzy_params.extend([str(user_id).strip(), str(user_id).strip()])
    fuzzy_params.append(candidate_limit)
    entity_match = (
        "(e.scope_id='' OR a.scope_id='' OR e.scope_id=a.scope_id)"
        if legacy
        else "e.scope_id=a.scope_id"
    )
    rows = connection.execute(
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.use_count, "
        "a.embedding, a.embedding_model, a.implicit, a.role FROM anchors a "
        "JOIN entities e ON e.entity_id=a.entity_id "
        f"AND {entity_match} "
        f"WHERE {' AND '.join(fuzzy_clauses)} "
        "ORDER BY a.priority DESC, a.use_count DESC, a.entity_id ASC "
        "LIMIT ?",
        fuzzy_params,
    ).fetchall()
    scored: list[dict[str, Any]] = []
    mismatched = 0
    for (
        entity_id,
        name,
        kind,
        priority,
        use_count,
        blob,
        embed_model,
        implicit,
        anchor_role,
    ) in rows:
        entity_id = str(entity_id)
        if entity_id in seen:
            continue
        if recall and is_self_entity(
            entity_id, role=str(anchor_role or ""), implicit=bool(implicit)
        ):
            continue
        if str(embed_model or "") != model:
            mismatched += 1
            continue
        vector = np.frombuffer(blob, dtype=np.float32)
        if vector.shape[0] != query.shape[0]:
            mismatched += 1
            continue
        cosine = _cosine(query, vector)
        if cosine < fuzzy_floor:
            continue
        shown_name = display_name(
            entity_id,
            str(name),
            role=str(anchor_role or ""),
            implicit=bool(implicit),
        )
        scored.append(
            {
                "entity_id": entity_id,
                "name": shown_name,
                "kind": str(kind or ""),
                "matched_alias": shown_name,
                "priority": int(priority or 0),
                "match_kind": "fuzzy",
                "score": round(float(cosine), 4),
                "_use_count": int(use_count or 0),
            }
        )
    if mismatched:
        logger.warning(
            f"[anchors] skipped {mismatched} anchor embeddings from another model/dims"
        )
    scored.sort(
        key=lambda item: (
            -item["score"],
            -item["priority"],
            -item["_use_count"],
            item["entity_id"],
        )
    )
    return scored[: max(0, limit - len(existing))]


def anchor_profile(
    anchor: str | sqlite3.Connection,
    anchor_id: str | None = None,
    scope_filter: ScopeFilter | None = None,
    *,
    user_id: str = "",
    max_related: int = 3,
    touch: bool = False,
    include_related_profiles: bool = False,
    related_max_hops: int = RELATED_MAX_HOPS,
    related_max_facts_per_anchor: int = RELATED_FACTS_PER_ANCHOR,
    db_path: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any] | None:
    explicit: sqlite3.Connection | None = None
    target = str(anchor)
    if isinstance(anchor, sqlite3.Connection):
        explicit = anchor
        target = str(anchor_id or "")
        if scope_filter is None and isinstance(anchor_id, ScopeFilter):
            scope_filter = anchor_id
            target = ""
    if scope_filter is None and scope_id is not None:
        scope_filter = _scope_filter_from_id(scope_id)
    effective_scope = _scope_filter(scope_filter)

    def _run(connection: sqlite3.Connection) -> dict[str, Any] | None:
        row = resolve_anchor_row(
            connection,
            target,
            user_id,
            scope_filter=effective_scope,
            scope_id=scope_id,
        )
        if row is None:
            return None
        entity_id, name, kind, priority = (
            str(row[0]),
            display_name(
                str(row[0]),
                str(row[1]),
                role=str(row[5] or ""),
                implicit=bool(row[6]),
            ),
            str(row[2] or ""),
            int(row[3] or 0),
        )
        anchor_scope = str(row[7] or "") if len(row) > 7 else str(scope_id or "")
        now_dt = datetime.now().astimezone()
        facts, evidence, unjudged_count, non_anchor_count = load_anchor_facts(
            connection,
            entity_id,
            now_dt,
            scope_id=anchor_scope or None,
        )
        seen_related: set[tuple[str, str]] = set()
        limit_related = max(0, int(max_related))
        valid_related: list[dict[str, Any]] = []
        for edge in iter_neighbor_edges(connection, entity_id, now_dt, effective_scope):
            rel_id = str(edge["neighbor_id"])
            predicate = str(edge["predicate"])
            key = (rel_id, predicate)
            if key in seen_related:
                continue
            seen_related.add(key)
            valid_related.append(
                {
                    "entity_id": rel_id,
                    "name": (
                        SELF_ENTITY_NAME
                        if rel_id == SELF_ENTITY_ID
                        or str(edge["name"] or "")
                        .strip()
                        .lower()
                        .startswith(f"{SELF_ENTITY_NAME}#")
                        else str(edge["name"] or rel_id)
                    ),
                    "kind": str(edge["kind"] or ""),
                    "predicate": predicate,
                    "supports": int(edge["supports"] or 0),
                }
            )
        related_total = len(valid_related)
        related_items = valid_related[:limit_related] if limit_related else []
        related_truncated = related_total > len(related_items)
        memories: list[dict[str, Any]] = []
        if evidence:
            nodes = []
            for chunk in _sql_chunks(evidence):
                placeholders = ",".join("?" for _ in chunk)
                nodes.extend(
                    connection.execute(
                        "SELECT node_id, title, metadata, created_at FROM memory_nodes "
                        f"WHERE status='active' AND node_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
            nodes.sort(key=lambda row: str(row[3] or ""), reverse=True)
            for node_id, title, metadata, created_at in nodes:
                meta = parse_json_object(metadata)
                content = str(meta.get("fact") or title or "")
                memories.append(
                    {
                        "id": str(node_id),
                        "content": content,
                        "created_at": str(created_at or ""),
                    }
                )
        if touch:
            connection.execute(
                "UPDATE anchors SET use_count=use_count+1, last_used_at=? "
                "WHERE entity_id=? AND scope_id=?",
                (_now(), entity_id, anchor_scope),
            )
        profile: dict[str, Any] = {
            "entity_id": entity_id,
            "name": name,
            "kind": kind,
            "priority": priority,
            "facts": facts,
            "memories": memories,
            "related": related_items,
            "unjudged_count": unjudged_count,
            "non_anchor_count": non_anchor_count,
            "truncated": related_truncated,
        }
        if related_truncated:
            profile["related_truncated"] = True
            profile["related_remaining"] = max(0, related_total - len(related_items))
        if include_related_profiles:
            expanded = related_anchor_profiles(
                entity_id,
                max_anchors=limit_related,
                max_hops=related_max_hops,
                max_facts_per_anchor=related_max_facts_per_anchor,
                db_path=db_path,
                scope_filter=effective_scope,
                scope_id=anchor_scope or None,
                connection=connection,
            )
            profile["related_profiles"] = expanded["profiles"]
            profile["related_profiles_truncated"] = bool(expanded["truncated"])
            profile["related_profiles_remaining"] = int(expanded["remaining"])
        return profile

    if explicit is not None:
        return _run(explicit)
    with store.connect(db_path) as connection:
        return _run(connection)


def list_anchors(
    query: str | sqlite3.Connection = "",
    scope_filter: ScopeFilter | None = None,
    *,
    limit: int = 20,
    include_implicit: bool = False,
    db_path: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    explicit = connection
    if isinstance(query, sqlite3.Connection):
        explicit = query
        text = str(scope_filter) if isinstance(scope_filter, str) else ""
        if isinstance(scope_filter, ScopeFilter):
            pass
    else:
        text = str(query or "")
    effective_scope = _scope_filter(
        scope_filter if isinstance(scope_filter, ScopeFilter) else None
    )
    limit = max(1, min(100, int(limit)))
    filters = ["a.status='active'", "a.role != 'legacy_self'"]
    params: list[object] = []
    if not include_implicit:
        filters.append("a.implicit=0")
    from agent_gateway.core.scope import legacy_unscoped_visible

    legacy = legacy_unscoped_visible()
    if effective_scope is not None:
        allowed = list(effective_scope.readable_scope_ids)
        marks = ",".join("?" for _ in allowed)
        legacy_tail = " OR a.scope_id=''" if legacy else ""
        filters.append(f"(a.scope_id IN ({marks}){legacy_tail})")
        params.extend(allowed)
        list_user = anchor_facts_user_id()
        if list_user and any(is_shared_scope_id(item) for item in allowed):
            filters.append(
                "(a.role<>'self' OR a.scope_id LIKE 'personal:%' "
                "OR a.scope_id='' "
                "OR (a.owner_user_id<>'' AND a.owner_user_id=?) "
                "OR (a.owner_user_id='' AND a.scope=?))"
            )
            params.extend([list_user, list_user])
    text = text.strip()
    if text:
        key = f"%{normalize_alias(text)}%"
        filters.append(
            "(lower(e.name) LIKE ? OR EXISTS (SELECT 1 FROM entity_aliases ea "
            "WHERE ea.entity_id=a.entity_id AND ea.alias_key LIKE ?))"
        )
        params.extend([key, key])
    entity_match = (
        "(e.scope_id='' OR a.scope_id='' OR e.scope_id=a.scope_id)"
        if legacy
        else "e.scope_id=a.scope_id"
    )
    sql = (
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.implicit, a.use_count, "
        "a.last_used_at, "
        "(SELECT COUNT(*) FROM memory_edges me WHERE me.type='fact' "
        "AND me.valid_to IS NULL AND (me.from_id=a.entity_id OR me.to_id=a.entity_id) "
        "AND me.anchor_worthy=1), "
        "(SELECT COUNT(*) FROM memory_edges me WHERE me.type='fact' "
        "AND me.valid_to IS NULL AND (me.from_id=a.entity_id OR me.to_id=a.entity_id)), "
        "(SELECT COUNT(*) FROM entity_mentions em JOIN memory_nodes n "
        "ON n.node_id=em.memory_id AND n.status='active' WHERE em.entity_id=a.entity_id), "
        "(SELECT COUNT(*) FROM memory_edges me WHERE me.type='fact' "
        "AND me.valid_to IS NULL AND (me.from_id=a.entity_id OR me.to_id=a.entity_id) "
        "AND me.anchor_worthy IS NULL), a.role, a.scope_id "
        "FROM anchors a JOIN entities e ON e.entity_id=a.entity_id "
        f"AND {entity_match} "
        f"WHERE {' AND '.join(filters)} "
        "ORDER BY a.priority DESC, a.use_count DESC, e.name ASC, a.entity_id ASC "
        "LIMIT ?"
    )
    params.append(limit)
    if explicit is not None:
        rows = explicit.execute(sql, params).fetchall()
    else:
        with store.connect(db_path) as connection:
            rows = connection.execute(sql, params).fetchall()
    from agent_gateway.services.memory import (
        anchor_facts,
        anchor_summary_refresh,
        anchor_summary_store,
    )

    anchor_ids = [str(row[0]) for row in rows]
    facts_by_anchor: dict[str, list[dict[str, Any]]] = {}
    views: dict[str, dict[str, Any] | None] = {}
    if anchor_ids:
        try:
            facts_by_anchor = anchor_facts.summary_facts_batch(
                anchor_ids, db_path=db_path
            )
            by_scope: dict[str, list[str]] = {}
            for row in rows:
                by_scope.setdefault(str(row[12] or ""), []).append(str(row[0]))
            for scope_value, ids in by_scope.items():
                views.update(
                    anchor_summary_store.summary_views(
                        ids,
                        facts_by_anchor=facts_by_anchor,
                        db_path=db_path,
                        scope_id=scope_value,
                    )
                )
        except Exception:
            views = {anchor_id: None for anchor_id in anchor_ids}
    result: list[dict[str, Any]] = []
    stale_ids: list[str] = []
    for row in rows:
        entity_id = str(row[0])
        item: dict[str, Any] = {
            "entity_id": entity_id,
            "name": display_name(
                entity_id,
                str(row[1]),
                role=str(row[11] or ""),
                implicit=bool(row[4]),
            ),
            "kind": str(row[2] or ""),
            "priority": int(row[3] or 0),
            "implicit": bool(row[4]),
            "use_count": int(row[5] or 0),
            "last_used_at": row[6],
            "fact_count": int(row[7] or 0),
            "total_fact_count": int(row[8] or 0),
            "mention_count": int(row[9] or 0),
            "unjudged_count": int(row[10] or 0),
        }
        view = views.get(entity_id)
        has_subject_facts = bool(facts_by_anchor.get(entity_id))
        if view is None:
            item["summary_preview"] = None
            item["summary_truncated"] = False
            item["summary_stale"] = None
            item["summary_generating"] = False
            item["summary_status"] = None
            item["summary_updated_at"] = None
            if has_subject_facts:
                stale_ids.append(entity_id)
        else:
            preview, truncated = anchor_summary_store.preview_text(view)
            item["summary_preview"] = preview or None
            item["summary_truncated"] = truncated
            item["summary_stale"] = bool(view["stale"])
            item["summary_generating"] = bool(view["generating"])
            item["summary_status"] = view["status"]
            item["summary_updated_at"] = view["updated_at"]
            if view["stale"] and not view["generating"] and has_subject_facts:
                stale_ids.append(entity_id)
        result.append(item)
    if stale_ids:
        runtime = anchor_summary_refresh.current_refresh_runtime()
        if runtime is not None:
            runtime.schedule_access(
                stale_ids,
                trigger="access",
                db_path=db_path,
                scope_id=(
                    effective_scope.active_scope_id
                    if effective_scope is not None
                    else None
                ),
            )
    return result
