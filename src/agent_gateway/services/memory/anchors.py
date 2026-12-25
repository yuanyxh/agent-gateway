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
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import parse_json_object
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
    is_self_entity,
    is_self_role,
    load_anchor_facts,
    normalize_alias,
    resolve_anchor_row,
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


def _ctx(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _layout(context: TenantContext | None) -> StorageLayout:
    return StorageLayout.from_config(_ctx(context))


def _sql_chunks(items: list[str], size: int = SQLITE_CHUNK) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def canonical_entity_id(name: str) -> str:
    if is_reserved_self_name(name):
        return SELF_ENTITY_ID
    return entity_store.entity_id(name)


def _now() -> str:
    return datetime.now().isoformat()


def record_aliases(
    connection: sqlite3.Connection,
    entity_id: str,
    aliases: Iterable[str] | None,
    *,
    scope: str = "",
    now: str | None = None,
    role: str = "",
    source: str = "",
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
            "(alias_key, scope, entity_id, alias, created_at, role, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, scope, str(entity_id), alias, now, role, source),
        )
        written += cursor.rowcount
        if role or source:
            connection.execute(
                "UPDATE entity_aliases SET "
                "role=CASE WHEN ?!='' THEN ? ELSE role END, "
                "source=CASE WHEN ?!='' THEN ? ELSE source END "
                "WHERE alias_key=? AND scope=? AND entity_id=?",
                (role, role, source, source, key, scope, str(entity_id)),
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
    now: str | None = None,
) -> bool:
    alias = str(alias or "").strip()
    key = normalize_alias(alias)
    if not alias or not key:
        return False
    now = now or _now()
    row = connection.execute(
        "SELECT entity_id, alias, role, source FROM entity_aliases "
        "WHERE alias_key=? AND scope=?",
        (key, scope),
    ).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO entity_aliases "
            "(alias_key, scope, entity_id, alias, created_at, role, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, scope, str(entity_id), alias, now, role, source),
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
        "WHERE alias_key=? AND scope=? AND entity_id=?",
        (alias, role, source, key, scope, str(entity_id)),
    )
    return True


def _sync_entity_aliases(
    connection: sqlite3.Connection, entity_id: str, now: str
) -> int:
    row = connection.execute(
        "SELECT name, aliases FROM entities WHERE entity_id=?", (entity_id,)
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
    return record_aliases(connection, entity_id, names, now=now)


def ensure_default_anchors(
    user_id: str,
    *,
    db_path: str | None = None,
    now: str | None = None,
    refresh_embedding: bool = True,
    context: TenantContext | None = None,
) -> str:
    now = now or _now()
    canonical = SELF_ENTITY_ID
    scope = str(user_id or "")
    alias_key = normalize_alias(SELF_ENTITY_NAME)
    with store.connect(db_path) as connection:
        entity = connection.execute(
            "SELECT 1 FROM entities WHERE entity_id=?", (canonical,)
        ).fetchone()
        anchor = connection.execute(
            "SELECT status, protected, implicit, scope, kind, priority, embedding, "
            "role FROM anchors WHERE entity_id=?",
            (canonical,),
        ).fetchone()
        canonical_alias = connection.execute(
            "SELECT entity_id FROM entity_aliases WHERE alias_key=? AND scope=?",
            (alias_key, scope),
        ).fetchone()
        complete = (
            entity is not None
            and anchor is not None
            and str(anchor[0] or "") == "active"
            and bool(anchor[1])
            and bool(anchor[2])
            and str(anchor[3] or "") == scope
            and str(anchor[4] or "") == "person"
            and int(anchor[5] or 0) >= 10
            and is_self_role(anchor[7])
            and canonical_alias is not None
            and str(canonical_alias[0]) == canonical
        )
        embedding_missing = anchor is None or anchor[6] is None
        if not complete:
            connection.execute(
                "INSERT OR IGNORE INTO entities "
                "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                "VALUES (?, ?, 'person', '[]', '{}', ?, ?)",
                (canonical, SELF_ENTITY_NAME, now, now),
            )
            connection.execute(
                "INSERT INTO anchors "
                "(entity_id, kind, scope, priority, status, protected, implicit, "
                "role, use_count, created_at, updated_at, metadata) "
                "VALUES (?, 'person', ?, 10, 'active', 1, 1, ?, 0, ?, ?, '{}') "
                "ON CONFLICT(entity_id, scope_id) DO UPDATE SET "
                "kind=CASE WHEN anchors.kind='' THEN 'person' ELSE anchors.kind END, "
                "scope=excluded.scope, priority=MAX(anchors.priority, 10), "
                "status='active', protected=1, implicit=1, role=?, "
                "updated_at=excluded.updated_at",
                (canonical, scope, SELF_ROLE, now, now, SELF_ROLE),
            )
            connection.execute(
                "INSERT INTO entity_aliases "
                "(alias_key, scope, entity_id, alias, created_at, role, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(alias_key, scope_id, scope) DO UPDATE SET "
                "entity_id=excluded.entity_id, alias=excluded.alias, "
                "role=excluded.role, source=excluded.source",
                (
                    alias_key,
                    scope,
                    canonical,
                    SELF_ENTITY_NAME,
                    now,
                    ALIAS_ROLE_SELF_LABEL,
                    ALIAS_SOURCE_RESERVED,
                ),
            )
            if scope:
                connection.execute(
                    "INSERT INTO entity_aliases "
                    "(alias_key, scope, entity_id, alias, created_at, role, source) "
                    "VALUES (?, '', ?, ?, ?, ?, ?) "
                    "ON CONFLICT(alias_key, scope_id, scope) DO UPDATE SET "
                    "entity_id=excluded.entity_id, alias=excluded.alias, "
                    "role=excluded.role, source=excluded.source",
                    (
                        alias_key,
                        canonical,
                        SELF_ENTITY_NAME,
                        now,
                        ALIAS_ROLE_SELF_LABEL,
                        ALIAS_SOURCE_RESERVED,
                    ),
                )
    if (
        refresh_embedding
        and config.memory_anchors_fuzzy_match(context)
        and embedding_missing
    ):
        _maybe_refresh_embedding(canonical, db_path=db_path, context=context)
    return canonical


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
            "SELECT 1 FROM entities WHERE entity_id=?", (entity_id,)
        ).fetchone()
        if exists is None:
            return False
        if not explicit:
            metric = _entity_metrics(connection, {entity_id}).get(entity_id)
            if not metric or not _meets_threshold(metric, context):
                return False
        _sync_entity_aliases(connection, entity_id, now)
        connection.execute(
            "INSERT INTO anchors "
            "(entity_id, kind, scope, priority, status, protected, implicit, "
            "use_count, created_at, updated_at, metadata) "
            "VALUES (?, ?, ?, ?, 'active', 0, 0, 0, ?, ?, '{}') "
            "ON CONFLICT(entity_id, scope_id) DO UPDATE SET "
            "kind=COALESCE(NULLIF(excluded.kind, ''), anchors.kind), "
            "scope=CASE WHEN excluded.scope!='' THEN excluded.scope "
            "ELSE anchors.scope END, "
            "priority=MAX(anchors.priority, excluded.priority), "
            "status='active', updated_at=excluded.updated_at",
            (entity_id, kind, str(scope or ""), int(priority), now, now),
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
) -> dict[str, Any]:
    now = now or _now()
    promoted_ids: list[str] = []
    self_id = SELF_ENTITY_ID
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT entity_id, status, protected, implicit FROM anchors"
        ).fetchall()
        anchors = {
            str(row[0]): {
                "status": str(row[1] or ""),
                "protected": bool(row[2]),
                "implicit": bool(row[3]),
            }
            for row in rows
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
            candidates = set(metrics)
        else:
            candidates = {str(i) for i in entity_ids if i}
            metrics = _entity_metrics(connection, candidates | existing_active)
        candidates.discard(self_id)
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
            connection.execute(
                "INSERT INTO anchors "
                "(entity_id, kind, scope, priority, status, protected, implicit, "
                "use_count, created_at, updated_at, metadata) "
                "VALUES (?, '', '', 5, 'active', 0, 0, 0, ?, ?, '{}') "
                "ON CONFLICT(entity_id, scope_id) DO UPDATE SET "
                "status='active', updated_at=excluded.updated_at",
                (eid, now, now),
            )
            promoted += 1
            promoted_ids.append(eid)
        demoted = 0
        for eid in existing_active - keep:
            connection.execute(
                "UPDATE anchors SET status='inactive', updated_at=? WHERE entity_id=?",
                (now, eid),
            )
            demoted += 1
        active = connection.execute(
            "SELECT COUNT(*) FROM anchors WHERE status='active' AND implicit=0"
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
    connection: sqlite3.Connection, user_id: str
) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = connection.execute(
        "SELECT ea.alias_key, ea.alias, ea.entity_id, e.name, a.kind, "
        "a.priority, a.use_count, a.implicit, a.role, ea.role "
        "FROM entity_aliases ea "
        "JOIN anchors a ON a.entity_id=ea.entity_id "
        "JOIN entities e ON e.entity_id=a.entity_id "
        "WHERE a.status='active' AND (a.scope='' OR a.scope=?) "
        "ORDER BY a.priority DESC, a.use_count DESC, ea.entity_id ASC "
        "LIMIT ?",
        (
            str(user_id or ""),
            max(
                1,
                int(
                    config.yaml_value("memory.anchors.aliasScanLimit", ALIAS_SCAN_LIMIT)
                ),
            ),
        ),
    ).fetchall()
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
) -> list[dict[str, Any]]:
    if fuzzy_floor is None:
        fuzzy_floor = config.memory_anchors_fuzzy_floor(context)
    raw = str(text or "").strip()
    if not raw:
        return []
    limit = max(1, min(20, int(limit)))
    normalized = normalize_alias(raw)
    best: dict[str, dict[str, Any]] = {}
    with store.connect(db_path) as connection:
        rows = _fetch_alias_rows(connection, user_id)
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
    rows = connection.execute(
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.use_count, "
        "a.embedding, a.embedding_model, a.implicit, a.role FROM anchors a "
        "JOIN entities e ON e.entity_id=a.entity_id "
        "WHERE a.status='active' AND a.embedding IS NOT NULL "
        "ORDER BY a.priority DESC, a.use_count DESC, a.entity_id ASC "
        "LIMIT ?",
        (candidate_limit,),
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
    anchor: str,
    *,
    user_id: str = "",
    max_related: int = 3,
    touch: bool = False,
    include_related_profiles: bool = False,
    related_max_hops: int = RELATED_MAX_HOPS,
    related_max_facts_per_anchor: int = RELATED_FACTS_PER_ANCHOR,
    db_path: str | None = None,
) -> dict[str, Any] | None:
    with store.connect(db_path) as connection:
        row = resolve_anchor_row(connection, anchor, user_id)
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
        related: list[dict[str, Any]] = []
        now_dt = datetime.now().astimezone()
        facts, evidence, unjudged_count, non_anchor_count = load_anchor_facts(
            connection, entity_id, now_dt
        )
        seen_related: set[tuple[str, str]] = set()
        limit_related = max(0, int(max_related))
        valid_related: list[dict[str, Any]] = []
        for edge in iter_neighbor_edges(connection, entity_id, now_dt):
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
                        else str(edge["name"] or rel_id)
                    ),
                    "kind": str(edge["kind"] or ""),
                    "predicate": predicate,
                    "supports": int(edge["supports"] or 0),
                }
            )
        related_total = len(valid_related)
        related = valid_related[:limit_related] if limit_related else []
        related_truncated = related_total > len(related)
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
                "WHERE entity_id=?",
                (_now(), entity_id),
            )
    profile: dict[str, Any] = {
        "entity_id": entity_id,
        "name": name,
        "kind": kind,
        "priority": priority,
        "facts": facts,
        "memories": memories,
        "related": related,
        "unjudged_count": unjudged_count,
        "non_anchor_count": non_anchor_count,
        "truncated": related_truncated,
    }
    if related_truncated:
        profile["related_truncated"] = True
        profile["related_remaining"] = max(0, related_total - len(related))
    if include_related_profiles:
        expanded = related_anchor_profiles(
            entity_id,
            max_anchors=limit_related,
            max_hops=related_max_hops,
            max_facts_per_anchor=related_max_facts_per_anchor,
            db_path=db_path,
        )
        profile["related_profiles"] = expanded["profiles"]
        profile["related_profiles_truncated"] = bool(expanded["truncated"])
        profile["related_profiles_remaining"] = int(expanded["remaining"])
    return profile


def list_anchors(
    query: str = "",
    *,
    limit: int = 20,
    include_implicit: bool = False,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    limit = max(1, min(100, int(limit)))
    filters = ["a.status='active'"]
    params: list[object] = []
    if not include_implicit:
        filters.append("a.implicit=0")
    text = str(query or "").strip()
    if text:
        key = f"%{normalize_alias(text)}%"
        filters.append(
            "(lower(e.name) LIKE ? OR EXISTS (SELECT 1 FROM entity_aliases ea "
            "WHERE ea.entity_id=a.entity_id AND ea.alias_key LIKE ?))"
        )
        params.extend([key, key])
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
        "AND me.anchor_worthy IS NULL), a.role "
        "FROM anchors a JOIN entities e ON e.entity_id=a.entity_id "
        f"WHERE {' AND '.join(filters)} "
        "ORDER BY a.priority DESC, a.use_count DESC, e.name ASC, a.entity_id ASC "
        "LIMIT ?"
    )
    params.append(limit)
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
            views = anchor_summary_store.summary_views(
                anchor_ids, facts_by_anchor=facts_by_anchor, db_path=db_path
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
            runtime.schedule_access(stale_ids, trigger="access", db_path=db_path)
    return result
