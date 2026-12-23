"""Memory anchors: implicit self anchor, promotion, resolution and profiles."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

import numpy as np

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.services.memory import entities as entity_store
from agent_gateway.services.memory import fact_relevance
from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store

logger = setup_logging("server")

SELF_ROLE = "self"
SELF_ENTITY_NAME = "self"
LEGACY_SELF_ENTITY_NAME = "用户"
SELF_ENTITY_ID = entity_store.entity_id(LEGACY_SELF_ENTITY_NAME)
IMPLICIT_SELF_NAME = SELF_ENTITY_NAME
ALIAS_ROLE_SELF_REF = "self_ref"
ALIAS_ROLE_SELF_NAME = "self_name"
ALIAS_ROLE_SELF_LABEL = "self_label"
ALIAS_SOURCE_EXTRACT = "entity_extract"
ALIAS_SOURCE_LEGACY = "legacy"
ALIAS_SOURCE_IDENTITY = "identity"
ALIAS_SOURCE_RESERVED = "reserved"
ALIAS_SCAN_LIMIT = 2000
EMBED_BATCH = 100
RELATED_MAX_HOPS = 3
RELATED_MAX_NODES = 30
RELATED_MAX_FACTS = 60
RELATED_FACTS_PER_ANCHOR = 10


def normalize_alias(text: str) -> str:
    return entity_store.normalize(text)


_UNJUDGED_WARNED: set[str] = set()
SQLITE_CHUNK = 500


def _sql_chunks(items: list[str], size: int = SQLITE_CHUNK) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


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


def canonical_entity_id(name: str) -> str:
    if is_reserved_self_name(name):
        return SELF_ENTITY_ID
    return entity_store.entity_id(name)


def _now() -> str:
    return datetime.now().isoformat()


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _is_current(valid_from: Any, valid_to: Any, now_dt: datetime | None = None) -> bool:
    if valid_to not in (None, ""):
        return False
    start = _parse_iso(valid_from)
    if start is None:
        return True
    current = now_dt or datetime.now().astimezone()
    return start.astimezone(timezone.utc) <= current.astimezone(timezone.utc)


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
                "ON CONFLICT(entity_id) DO UPDATE SET "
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
                "ON CONFLICT(alias_key, scope) DO UPDATE SET "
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
                    "ON CONFLICT(alias_key, scope) DO UPDATE SET "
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
    if refresh_embedding and config.memory_anchors_fuzzy_match() and embedding_missing:
        _maybe_refresh_embedding(canonical, db_path=db_path)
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


def _meets_threshold(metric: dict[str, int]) -> bool:
    if metric["mentions"] < config.memory_anchors_min_mentions():
        return False
    return bool(
        metric["degree"] >= config.memory_anchors_min_fact_degree()
        or metric["importance"] >= config.memory_anchors_min_importance()
    )


def _score(metric: dict[str, int]) -> float:
    mentions_weight = config.yaml_value("memory.anchors.score.mentionsWeight", 1.0)
    degree_weight = config.yaml_value("memory.anchors.score.degreeWeight", 0.5)
    importance_weight = config.yaml_value("memory.anchors.score.importanceWeight", 0.1)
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
            if not metric or not _meets_threshold(metric):
                return False
        _sync_entity_aliases(connection, entity_id, now)
        connection.execute(
            "INSERT INTO anchors "
            "(entity_id, kind, scope, priority, status, protected, implicit, "
            "use_count, created_at, updated_at, metadata) "
            "VALUES (?, ?, ?, ?, 'active', 0, 0, 0, ?, ?, '{}') "
            "ON CONFLICT(entity_id) DO UPDATE SET "
            "kind=COALESCE(NULLIF(excluded.kind, ''), anchors.kind), "
            "scope=CASE WHEN excluded.scope!='' THEN excluded.scope "
            "ELSE anchors.scope END, "
            "priority=MAX(anchors.priority, excluded.priority), "
            "status='active', updated_at=excluded.updated_at",
            (entity_id, kind, str(scope or ""), int(priority), now, now),
        )
    if refresh_embedding:
        refresh_anchor_embedding(entity_id, db_path=db_path, now=now)
    try:
        from agent_gateway.services.memory import anchor_summary

        anchor_summary.on_anchor_facts_changed([entity_id], db_path=db_path)
    except Exception as e:  # noqa: BLE001 - summary trigger is best-effort
        logger.warning(f"[anchor_summary] promote trigger failed: {e}")
    return True


def auto_promote(
    entity_ids: list[str] | None = None,
    *,
    db_path: str | None = None,
    now: str | None = None,
    refresh_embedding: bool = True,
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
            if not metric or not _meets_threshold(metric):
                continue
            eligible.append((_score(metric), eid))
        ranked_ids = existing_active | {eid for _, eid in eligible}
        ranked = sorted(
            (
                (
                    _score(
                        metrics.get(eid, {"mentions": 0, "degree": 0, "importance": 0})
                    ),
                    eid,
                )
                for eid in ranked_ids
            ),
            key=lambda item: (-item[0], item[1]),
        )
        keep = {eid for _, eid in ranked[: config.memory_anchors_auto_max()]}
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
                "ON CONFLICT(entity_id) DO UPDATE SET "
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
            refresh_anchor_embedding(eid, db_path=db_path, now=now)
    if promoted_ids:
        try:
            from agent_gateway.services.memory import anchor_summary

            anchor_summary.on_anchor_facts_changed(promoted_ids, db_path=db_path)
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
) -> list[dict[str, Any]]:
    if fuzzy_floor is None:
        fuzzy_floor = config.memory_anchors_fuzzy_floor()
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
                    connection, raw, results, limit, fuzzy_floor, recall=recall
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
) -> list[dict[str, Any]]:
    try:
        from agent_gateway.core import embedder as server_embed

        model = server_embed.EMBEDDER_MODEL
        query = server_embed.embed_query(text)
    except Exception as e:  # noqa: BLE001 - fuzzy is an enhancement
        logger.warning(f"[anchors] fuzzy query embed failed: {e}")
        return []
    if query is None:
        return []
    query = np.asarray(query, dtype=np.float32)
    seen = {item["entity_id"] for item in existing}
    candidate_limit = max(
        1, int(config.yaml_value("memory.anchors.fuzzyCandidateLimit", 200))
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


def _resolve_anchor_row(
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


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        loaded = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _evidence_ids(raw: Any) -> list[str]:
    meta = _json_dict(raw)
    items = meta.get("evidence")
    if not isinstance(items, list):
        return []
    return [str(item) for item in items if str(item)]


def _load_anchor_facts(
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
        if not _is_current(valid_from, None, now_dt):
            continue
        if anchor_worthy is None:
            unjudged_count += 1
            continue
        if int(anchor_worthy) != 1:
            non_anchor_count += 1
            continue
        ev = _evidence_ids(metadata)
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


def _anchor_neighbors(
    connection: sqlite3.Connection, entity_id: str, now_dt: datetime
) -> list[tuple[str, dict[str, Any]]]:
    rows: list[tuple[Any, ...]] = []
    rows.extend(
        connection.execute(
            "SELECT me.edge_id, me.to_id, e.name, a.kind, a.role, a.implicit, "
            "me.predicate, me.supports, me.valid_from, 'out' FROM memory_edges me "
            "JOIN anchors a ON a.entity_id=me.to_id AND a.status='active' "
            "JOIN entities e ON e.entity_id=me.to_id "
            "WHERE me.from_id=? AND me.type='fact' AND me.valid_to IS NULL "
            "AND me.anchor_worthy=1",
            (entity_id,),
        ).fetchall()
    )
    rows.extend(
        connection.execute(
            "SELECT me.edge_id, me.from_id, e.name, a.kind, a.role, a.implicit, "
            "me.predicate, me.supports, me.valid_from, 'in' FROM memory_edges me "
            "JOIN anchors a ON a.entity_id=me.from_id AND a.status='active' "
            "JOIN entities e ON e.entity_id=me.from_id "
            "WHERE me.to_id=? AND me.type='fact' AND me.valid_to IS NULL "
            "AND me.anchor_worthy=1",
            (entity_id,),
        ).fetchall()
    )
    candidates: list[tuple[int, int, str, str, str, str, str]] = []
    for (
        edge_id,
        neighbor_id,
        name,
        kind,
        role,
        implicit,
        predicate,
        supports,
        valid_from,
        direction,
    ) in rows:
        neighbor = str(neighbor_id)
        if neighbor == entity_id or not _is_current(valid_from, None, now_dt):
            continue
        display = display_name(
            neighbor, str(name or ""), role=str(role or ""), implicit=bool(implicit)
        )
        candidates.append(
            (
                int(supports or 0),
                int(edge_id),
                neighbor,
                display,
                str(kind or ""),
                str(predicate or ""),
                str(direction),
            )
        )
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    seen: set[str] = set()
    result: list[tuple[str, dict[str, Any]]] = []
    for supports, edge_id, neighbor, display, kind, predicate, direction in candidates:
        if neighbor in seen:
            continue
        seen.add(neighbor)
        result.append(
            (
                neighbor,
                {
                    "edge_id": edge_id,
                    "direction": direction,
                    "predicate": predicate,
                    "name": display,
                    "kind": kind,
                    "supports": supports,
                },
            )
        )
    return result


def related_anchor_profiles(
    entity_id: str,
    *,
    max_anchors: int,
    max_hops: int = RELATED_MAX_HOPS,
    max_nodes: int = RELATED_MAX_NODES,
    max_facts: int = RELATED_MAX_FACTS,
    max_facts_per_anchor: int = RELATED_FACTS_PER_ANCHOR,
    db_path: str | None = None,
) -> dict[str, Any]:
    hops = max(1, min(int(max_hops), RELATED_MAX_HOPS))
    fanout = max(0, min(20, int(max_anchors)))
    node_cap = max(1, min(int(max_nodes), RELATED_MAX_NODES))
    fact_cap = max(0, min(int(max_facts), RELATED_MAX_FACTS))
    per_anchor = max(1, min(int(max_facts_per_anchor), RELATED_FACTS_PER_ANCHOR))
    if fanout <= 0 or fact_cap <= 0:
        return {"profiles": [], "truncated": False, "remaining": 0}
    now_dt = datetime.now().astimezone()
    visited: set[str] = {str(entity_id)}
    deferred: set[str] = set()
    frontier: list[tuple[str, list[dict[str, Any]]]] = [(str(entity_id), [])]
    profiles: list[dict[str, Any]] = []
    truncated = False
    remaining = 0
    total_facts = 0
    with store.connect(db_path) as connection:
        for depth in range(1, hops + 1):
            next_frontier: list[tuple[str, list[dict[str, Any]]]] = []
            for parent_id, parent_path in frontier:
                taken = 0
                for neighbor_id, info in _anchor_neighbors(
                    connection, parent_id, now_dt
                ):
                    if neighbor_id in visited or neighbor_id in deferred:
                        continue
                    if taken >= fanout or len(profiles) >= node_cap:
                        deferred.add(neighbor_id)
                        truncated = True
                        remaining += 1
                        continue
                    taken += 1
                    visited.add(neighbor_id)
                    hop = {
                        "edge_id": info["edge_id"],
                        "direction": info["direction"],
                        "predicate": info["predicate"],
                        "from_entity_id": (
                            parent_id if info["direction"] == "out" else neighbor_id
                        ),
                        "to_entity_id": (
                            neighbor_id if info["direction"] == "out" else parent_id
                        ),
                    }
                    via_path = [*parent_path, hop]
                    facts, _evidence, _unjudged, _non_anchor = _load_anchor_facts(
                        connection, neighbor_id, now_dt
                    )
                    limit = min(per_anchor, max(0, fact_cap - total_facts))
                    kept = facts[:limit]
                    fact_remaining = max(0, len(facts) - limit)
                    total_facts += len(kept)
                    if fact_remaining:
                        truncated = True
                        remaining += fact_remaining
                    profiles.append(
                        {
                            "entity_id": neighbor_id,
                            "name": info["name"],
                            "kind": info["kind"],
                            "depth": depth,
                            "via_path": via_path,
                            "facts": kept,
                            "truncated": fact_remaining > 0,
                            "remaining": fact_remaining,
                        }
                    )
                    next_frontier.append((neighbor_id, via_path))
            frontier = next_frontier
            if not frontier:
                break
    return {"profiles": profiles, "truncated": truncated, "remaining": remaining}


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
        row = _resolve_anchor_row(connection, anchor, user_id)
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
        facts, evidence, unjudged_count, non_anchor_count = _load_anchor_facts(
            connection, entity_id, now_dt
        )
        related_rows = connection.execute(
            "SELECT me.to_id, e.name, a.kind, me.predicate, me.supports, "
            "me.valid_from FROM memory_edges me "
            "JOIN anchors a ON a.entity_id=me.to_id AND a.status='active' "
            "JOIN entities e ON e.entity_id=me.to_id "
            "WHERE me.from_id=? AND me.type='fact' AND me.valid_to IS NULL "
            "AND me.anchor_worthy=1 "
            "UNION ALL "
            "SELECT me.from_id, e.name, a.kind, me.predicate, me.supports, "
            "me.valid_from FROM memory_edges me "
            "JOIN anchors a ON a.entity_id=me.from_id AND a.status='active' "
            "JOIN entities e ON e.entity_id=me.from_id "
            "WHERE me.to_id=? AND me.type='fact' AND me.valid_to IS NULL "
            "AND me.anchor_worthy=1 "
            "ORDER BY supports DESC, valid_from DESC",
            (entity_id, entity_id),
        ).fetchall()
        seen_related: set[tuple[str, str]] = set()
        limit_related = max(0, int(max_related))
        valid_related: list[dict[str, Any]] = []
        for (
            rel_id,
            rel_name,
            rel_kind,
            predicate,
            supports,
            valid_from,
        ) in related_rows:
            if str(rel_id) == entity_id or not _is_current(valid_from, None, now_dt):
                continue
            key = (str(rel_id), str(predicate or ""))
            if key in seen_related:
                continue
            seen_related.add(key)
            valid_related.append(
                {
                    "entity_id": str(rel_id),
                    "name": (
                        SELF_ENTITY_NAME
                        if str(rel_id) == SELF_ENTITY_ID
                        else str(rel_name or rel_id)
                    ),
                    "kind": str(rel_kind or ""),
                    "predicate": str(predicate or ""),
                    "supports": int(supports or 0),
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
                meta = _json_dict(metadata)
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
    from agent_gateway.services.memory import anchor_summary

    result: list[dict[str, Any]] = []
    stale_ids: list[str] = []
    for row in rows:
        item: dict[str, Any] = {
            "entity_id": str(row[0]),
            "name": display_name(
                str(row[0]),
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
        try:
            view = anchor_summary.summary_view(item["entity_id"], db_path=db_path)
        except Exception:
            view = None
        if view is None:
            item["summary_preview"] = None
            item["summary_truncated"] = False
            item["summary_stale"] = None
            item["summary_generating"] = False
            item["summary_status"] = None
            item["summary_updated_at"] = None
            if item["fact_count"] > 0:
                stale_ids.append(item["entity_id"])
        else:
            preview, truncated = anchor_summary.preview_text(view)
            item["summary_preview"] = preview or None
            item["summary_truncated"] = truncated
            item["summary_stale"] = bool(view["stale"])
            item["summary_generating"] = bool(view["generating"])
            item["summary_status"] = view["status"]
            item["summary_updated_at"] = view["updated_at"]
            if view["stale"] and not view["generating"]:
                stale_ids.append(item["entity_id"])
        result.append(item)
    if stale_ids:
        anchor_summary.schedule_refresh(stale_ids, trigger="access", db_path=db_path)
    return result


def select_relevant_facts(
    facts: list[dict[str, Any]],
    query_text: str,
    *,
    limit: int,
    meta: dict[str, Any] | None = None,
    db_path: str | None = None,
    persist_vectors: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    return fact_relevance.select_relevant(
        facts,
        query_text,
        limit=limit,
        db_path=db_path,
        meta=meta,
        persist_vectors=persist_vectors,
    )


def recall_anchors(
    text: str,
    *,
    user_id: str = "",
    limit: int = 3,
    max_related: int = 3,
    max_chars: int = 2000,
    fuzzy: bool = True,
    fuzzy_floor: float | None = None,
    touch: bool = True,
    query_text: str = "",
    db_path: str | None = None,
    meta: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    resolved_db_path = str(db_path or store.graph_db_path())
    resolved = resolve_anchors(
        text,
        user_id=user_id,
        limit=limit,
        fuzzy=fuzzy,
        fuzzy_floor=fuzzy_floor,
        recall=True,
        db_path=resolved_db_path,
    )
    judgment = store.anchor_judgment_stats(resolved_db_path)
    if judgment.get("unjudged"):
        warn_key = str(db_path or store.graph_db_path())
        if warn_key not in _UNJUDGED_WARNED:
            _UNJUDGED_WARNED.add(warn_key)
            logger.warning(
                "[anchors] anchor_worthy is NULL for %s/%s active fact edges "
                "(ratio=%s); automatic rejudge will process them with "
                "bounded retry/backoff",
                judgment.get("unjudged", 0),
                judgment.get("total", 0),
                judgment.get("ratio", 0.0),
            )
    max_facts = config.memory_anchors_recall_max_facts()
    profiles: list[dict[str, Any]] = []
    facts_remaining = 0
    candidates_truncated = False
    candidates_remaining = 0
    related_truncated = False
    related_remaining = 0
    relevance_filtered = 0
    limit_remaining = 0
    unjudged_count = 0
    relevance_details: list[dict[str, Any]] = []
    relevance_engines: set[str] = set()
    relevance_degraded = False
    for item in resolved:
        profile = anchor_profile(
            item["entity_id"],
            user_id=user_id,
            max_related=max_related,
            touch=touch,
            db_path=resolved_db_path,
        )
        if profile is None:
            continue
        unjudged_count += int(profile.get("unjudged_count") or 0)
        profile["facts"] = [
            fact
            for fact in profile.get("facts") or []
            if int(fact.get("evidence_count") or 0) > 0
        ]
        selection_meta: dict[str, Any] = {}
        profile["facts"], degraded = select_relevant_facts(
            profile["facts"],
            query_text,
            limit=max_facts,
            meta=selection_meta,
            db_path=resolved_db_path,
            persist_vectors=bool(touch),
        )
        selection_detail = selection_meta.get("relevance")
        if isinstance(selection_detail, dict):
            detail = dict(selection_detail)
            detail["anchor"] = profile.get("name")
            relevance_details.append(detail)
            relevance_engines.add(str(detail.get("engine") or ""))
            relevance_degraded = relevance_degraded or bool(detail.get("degraded"))
        facts_remaining += int(selection_meta.get("facts_remaining") or 0)
        candidates_truncated = candidates_truncated or bool(
            selection_meta.get("candidates_truncated")
        )
        candidates_remaining += int(selection_meta.get("candidates_remaining") or 0)
        relevance_filtered += int(selection_meta.get("relevance_filtered") or 0)
        limit_remaining += int(selection_meta.get("limit_remaining") or 0)
        if profile.get("related_truncated"):
            related_truncated = True
        related_remaining += int(profile.get("related_remaining") or 0)
        if degraded:
            profile["relevance_degraded"] = True
        profile["matched_alias"] = item.get("matched_alias") or profile["name"]
        profile["match_kind"] = item.get("match_kind") or "alias"
        profile["score"] = item.get("score")
        profiles.append(profile)
    pre_totals = {
        key: sum(len(profile.get(key) or []) for profile in profiles)
        for key in ("facts", "memories", "related")
    }
    trimmed, used = _trim_profiles(profiles, max_chars)
    if meta is not None:
        post_totals = {
            key: sum(len(profile.get(key) or []) for profile in trimmed)
            for key in ("facts", "memories", "related")
        }
        dropped = {
            key: pre_totals[key] - post_totals[key]
            for key in ("facts", "memories", "related")
        }
        dropped["profiles"] = max(0, len(profiles) - len(trimmed))
        meta["all_dropped"] = bool(profiles) and not trimmed
        meta["dropped"] = dropped
        meta["remaining"] = facts_remaining + related_remaining
        anchor_reasons: list[str] = []
        if bool(meta["all_dropped"]) or any(dropped.values()):
            anchor_reasons.append("chars")
        if (
            facts_remaining > 0
            or related_remaining > 0
            or limit_remaining > 0
            or candidates_truncated
            or related_truncated
        ):
            anchor_reasons.append("limit")
        if relevance_filtered > 0:
            anchor_reasons.append("relevance")
        meta["truncated"] = bool(anchor_reasons)
        meta["truncated_by"] = ",".join(anchor_reasons) if anchor_reasons else None
        meta["facts_remaining"] = facts_remaining
        meta["candidates_remaining"] = candidates_remaining
        meta["related_truncated"] = related_truncated
        meta["related_remaining"] = related_remaining
        meta["relevance_filtered"] = relevance_filtered
        meta["limit_remaining"] = limit_remaining
        meta["unjudged_count"] = unjudged_count
        meta["anchor_judgment"] = judgment
        meta["unjudged_fact_count"] = int(judgment.get("unjudged") or 0)
        meta["unjudged_fact_ratio"] = float(judgment.get("ratio") or 0.0)
        meta["anchor_backfill_required"] = bool(judgment.get("needs_backfill"))
        if len(relevance_engines) == 1:
            relevance_engine = next(iter(relevance_engines))
        elif relevance_engines:
            relevance_engine = "mixed"
        else:
            relevance_engine = "none"
        meta["relevance_engine"] = relevance_engine
        meta["relevance_degraded"] = relevance_degraded
        meta["relevance"] = {
            "engine": relevance_engine,
            "degraded": relevance_degraded,
            "anchors": relevance_details,
        }
    return trimmed, used


def _json_len(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _trim_profiles(
    profiles: list[dict[str, Any]], max_chars: int
) -> tuple[list[dict[str, Any]], int]:
    if not profiles:
        return [], 0
    if max_chars <= 0:
        return profiles, _json_len(profiles)
    result: list[dict[str, Any]] = []
    for item in profiles:
        copy = dict(item)
        copy["facts"] = []
        copy["memories"] = []
        copy["related"] = []
        copy["truncated"] = bool(item.get("truncated"))
        result.append(copy)
    truncated = False
    while len(result) > 1 and _json_len(result) > max_chars:
        result.pop()
        truncated = True
    if result and truncated:
        result[-1]["truncated"] = True
    current = _json_len(result)
    stop = False
    for key in ("facts", "memories", "related"):
        for index, original in enumerate(profiles):
            if index >= len(result) or stop:
                break
            for entry in original.get(key) or []:
                item_len = len(json.dumps(entry, ensure_ascii=False)) + 2
                if current + item_len > max_chars:
                    result[index]["truncated"] = True
                    truncated = True
                    stop = True
                    break
                result[index][key].append(entry)
                current += item_len
            if stop:
                break
        if stop:
            break
    final_len = _json_len(result)
    while len(result) > 1 and final_len > max_chars:
        result.pop()
        result[-1]["truncated"] = True
        final_len = _json_len(result)
    if final_len > max_chars:
        for index, item in enumerate(result):
            for key in ("related", "memories", "facts"):
                while item.get(key) and final_len > max_chars:
                    item[key].pop()
                    item["truncated"] = True
                    final_len = _json_len(result)
        while result and final_len > max_chars:
            result.pop()
            final_len = _json_len(result)
    return result, final_len


def _anchor_text(
    connection: sqlite3.Connection, entity_id: str
) -> tuple[str, list[str]]:
    row = connection.execute(
        "SELECT e.name, e.aliases FROM entities e WHERE e.entity_id=?",
        (entity_id,),
    ).fetchone()
    if row is None:
        return "", []
    name = (
        SELF_ENTITY_NAME
        if str(entity_id) == SELF_ENTITY_ID
        else str(row[0] or "").strip()
    )
    aliases: list[str] = []
    if name:
        aliases.append(name)
    raw_aliases: list[str] = []
    try:
        parsed = json.loads(row[1]) if row[1] else []
    except (TypeError, ValueError):
        parsed = []
    if isinstance(parsed, list):
        raw_aliases.extend(str(item).strip() for item in parsed if str(item).strip())
    for (alias,) in connection.execute(
        "SELECT alias FROM entity_aliases WHERE entity_id=?", (entity_id,)
    ):
        alias = str(alias or "").strip()
        if alias:
            raw_aliases.append(alias)
    for alias in raw_aliases:
        if alias not in aliases:
            aliases.append(alias)
    return name, aliases


def _store_embedding(
    connection: sqlite3.Connection,
    entity_id: str,
    vector: np.ndarray,
    model: str,
    now: str,
) -> None:
    blob = np.asarray(vector, dtype=np.float32).tobytes()
    connection.execute(
        "UPDATE anchors SET embedding=?, embedding_model=?, updated_at=? "
        "WHERE entity_id=?",
        (blob, model, now, entity_id),
    )


def refresh_anchor_embedding(
    entity_id: str, *, db_path: str | None = None, now: str | None = None
) -> bool:
    try:
        return _refresh_anchor_embedding(entity_id, db_path=db_path, now=now)
    except Exception as e:  # noqa: BLE001 - embedding refresh is best-effort
        logger.warning(f"[anchors] embedding refresh failed for {entity_id}: {e}")
        return False


def _refresh_anchor_embedding(
    entity_id: str, *, db_path: str | None = None, now: str | None = None
) -> bool:
    now = now or _now()
    with store.connect(db_path) as connection:
        name, aliases = _anchor_text(connection, entity_id)
        if not name:
            return False
        text = " ".join([name] + [alias for alias in aliases if alias != name])
        exists = connection.execute(
            "SELECT 1 FROM anchors WHERE entity_id=?", (entity_id,)
        ).fetchone()
    if exists is None or not text.strip():
        return False
    try:
        from agent_gateway.core import embedder as server_embed

        vectors = server_embed.embed_texts([text])
        if not vectors:
            return False
        vector = np.asarray(vectors[0], dtype=np.float32)
        model = server_embed.EMBEDDER_MODEL
    except Exception as e:  # noqa: BLE001 - vector backfill must degrade
        logger.warning(f"[anchors] embedding failed for {entity_id}: {e}")
        return False
    with store.connect(db_path) as connection:
        _store_embedding(connection, entity_id, vector, model, now)
    return True


def _maybe_refresh_embedding(entity_id: str, *, db_path: str | None = None) -> None:
    try:
        from agent_gateway.core import embedder as server_embed

        if server_embed.embedder_loaded():
            refresh_anchor_embedding(entity_id, db_path=db_path)
    except Exception as e:  # noqa: BLE001 - embedding is best-effort
        logger.warning(f"[anchors] embedding refresh skipped for {entity_id}: {e}")


def backfill_anchor_embeddings(
    *,
    force: bool = False,
    limit: int = 0,
    db_path: str | None = None,
    batch_size: int = 0,
) -> dict[str, int]:
    created = _now()
    size = int(batch_size) if int(batch_size) > 0 else EMBED_BATCH
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT a.entity_id, a.embedding, a.embedding_model, e.name, e.aliases "
            "FROM anchors a JOIN entities e ON e.entity_id=a.entity_id "
            "WHERE a.status='active' ORDER BY a.priority DESC, a.entity_id ASC"
        ).fetchall()
    try:
        from agent_gateway.core import embedder as server_embed

        model = server_embed.EMBEDDER_MODEL
    except Exception as e:  # noqa: BLE001 - missing embedder degrades
        logger.warning(f"[anchors] embedding backfill unavailable: {e}")
        return {"updated": 0, "skipped": len(rows), "failed": 0}
    pending: list[tuple[str, str]] = []
    skipped = 0
    for entity_id, embedding, embed_model, name, _raw_aliases in rows:
        if not force and embedding is not None and embed_model == model:
            skipped += 1
            continue
        pending.append((str(entity_id), str(name or "")))
        if limit and len(pending) >= limit:
            break
    updated = 0
    failed = 0
    for start in range(0, len(pending), size):
        batch = pending[start : start + size]
        with store.connect(db_path) as connection:
            texts = []
            for entity_id, name in batch:
                _, aliases = _anchor_text(connection, entity_id)
                combined = " ".join(
                    [name] + [alias for alias in aliases if alias and alias != name]
                )
                texts.append(combined.strip())
        try:
            from agent_gateway.core import embedder as server_embed

            vectors = server_embed.embed_texts(texts)
        except Exception as e:  # noqa: BLE001 - batch failure must not stop next batch
            logger.warning(f"[anchors] embedding batch failed: {e}")
            vectors = []
        if not vectors:
            failed += len(batch)
            continue
        with store.connect(db_path) as connection:
            for (entity_id, _name), vector in zip(batch, vectors):
                vec = np.asarray(vector, dtype=np.float32)
                if vec.shape[0] != server_embed.EMBEDDER_DIMS:
                    failed += 1
                    continue
                _store_embedding(connection, entity_id, vec, model, created)
                updated += 1
    return {"updated": updated, "skipped": skipped, "failed": failed}
