"""Memory anchors: implicit self anchor, promotion, resolution and profiles."""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from datetime import datetime, timezone

import numpy as np

from agent_gateway.core import config, prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import entities as entity_store
from agent_gateway.services.memory import facts as fact_rules
from agent_gateway.services.memory import store

logger = setup_logging("server")

IMPLICIT_SELF_NAME = "用户"
IMPLICIT_SELF_ALIASES = ("我", "用户", "自己", "me", "i", "user")
_SINGLE_CHAR_ALIASES = frozenset({"我"})
ALIAS_SCAN_LIMIT = 2000
EMBED_BATCH = 100


def normalize_alias(text: str) -> str:
    return entity_store.normalize(text)


_SELF_ALIAS_KEYS = frozenset(normalize_alias(a) for a in IMPLICIT_SELF_ALIASES)
RECALL_SELF_ALIASES = frozenset({"我", "自己", "me", "my", "i", "myself"})
_RECALL_SELF_KEYS = frozenset(normalize_alias(a) for a in RECALL_SELF_ALIASES)
RELEVANCE_MAX_CANDIDATES = 20
RELEVANCE_TIMEOUT = 2.5
RELEVANCE_CACHE_SIZE = 128
RELEVANCE_CACHE_TTL = 600
_RELEVANCE_CACHE: "OrderedDict[tuple, tuple[float, list[int]]]" = OrderedDict()


def is_self_alias(name: str) -> bool:
    return normalize_alias(name) in _SELF_ALIAS_KEYS


def canonical_entity_id(name: str) -> str:
    canonical = IMPLICIT_SELF_NAME if is_self_alias(name) else name
    return entity_store.entity_id(canonical)


def _now() -> str:
    return datetime.now().isoformat()


def _parse_iso(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _is_current(valid_from, valid_to, now_dt: datetime | None = None) -> bool:
    if valid_to not in (None, ""):
        return False
    start = _parse_iso(valid_from)
    if start is None:
        return True
    current = now_dt or datetime.now().astimezone()
    return start.astimezone(timezone.utc) <= current.astimezone(timezone.utc)


def record_aliases(
    connection,
    entity_id: str,
    aliases,
    *,
    scope: str = "",
    now: str | None = None,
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
            "(alias_key, scope, entity_id, alias, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, scope, str(entity_id), alias, now),
        )
        written += cursor.rowcount
    return written


def _sync_entity_aliases(connection, entity_id: str, now: str) -> int:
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
    canonical = entity_store.entity_id(IMPLICIT_SELF_NAME)
    scope = str(user_id or "")
    alias_keys = [normalize_alias(alias) for alias in IMPLICIT_SELF_ALIASES]
    with store.connect(db_path) as connection:
        entity = connection.execute(
            "SELECT 1 FROM entities WHERE entity_id=?", (canonical,)
        ).fetchone()
        anchor = connection.execute(
            "SELECT status, protected, implicit, scope, kind, priority, embedding "
            "FROM anchors WHERE entity_id=?",
            (canonical,),
        ).fetchone()
        placeholders = ",".join("?" for _ in alias_keys)
        alias_count = connection.execute(
            "SELECT COUNT(*) FROM entity_aliases "
            f"WHERE scope=? AND entity_id=? AND alias_key IN ({placeholders})",
            (scope, canonical, *alias_keys),
        ).fetchone()[0]
        complete = (
            entity is not None
            and anchor is not None
            and str(anchor[0] or "") == "active"
            and bool(anchor[1])
            and bool(anchor[2])
            and str(anchor[3] or "") == scope
            and str(anchor[4] or "") == "person"
            and int(anchor[5] or 0) >= 10
            and int(alias_count or 0) == len(alias_keys)
        )
        if complete:
            embedding_missing = anchor[6] is None
        else:
            connection.execute(
                "INSERT OR IGNORE INTO entities "
                "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                "VALUES (?, ?, 'person', '[]', '{}', ?, ?)",
                (canonical, IMPLICIT_SELF_NAME, now, now),
            )
            connection.execute(
                "INSERT INTO anchors "
                "(entity_id, kind, scope, priority, status, protected, implicit, "
                "use_count, created_at, updated_at, metadata) "
                "VALUES (?, 'person', ?, 10, 'active', 1, 1, 0, ?, ?, '{}') "
                "ON CONFLICT(entity_id) DO UPDATE SET "
                "kind=excluded.kind, scope=excluded.scope, "
                "priority=MAX(anchors.priority, 10), status='active', "
                "protected=1, implicit=1, updated_at=excluded.updated_at",
                (canonical, scope, now, now),
            )
            for alias in IMPLICIT_SELF_ALIASES:
                key = normalize_alias(alias)
                connection.execute(
                    "INSERT INTO entity_aliases "
                    "(alias_key, scope, entity_id, alias, created_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(alias_key, scope) DO UPDATE SET "
                    "entity_id=excluded.entity_id, alias=excluded.alias",
                    (key, scope, canonical, alias, now),
                )
            embedding_missing = True
    if refresh_embedding and config.memory_anchors_fuzzy_match() and embedding_missing:
        _maybe_refresh_embedding(canonical, db_path=db_path)
    return canonical


def _entity_metrics(connection, entity_ids: set[str] | None = None) -> dict[str, dict]:
    metrics: dict[str, dict] = {}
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


def _meets_threshold(metric: dict) -> bool:
    if metric["mentions"] < config.memory_anchors_min_mentions():
        return False
    return (
        metric["degree"] >= config.memory_anchors_min_fact_degree()
        or metric["importance"] >= config.memory_anchors_min_importance()
    )


def _score(metric: dict) -> float:
    return (
        float(metric["mentions"])
        + 0.5 * float(metric["degree"])
        + 0.1 * float(metric["importance"])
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
    return True


def auto_promote(
    entity_ids: list[str] | None = None,
    *,
    db_path: str | None = None,
    now: str | None = None,
    refresh_embedding: bool = True,
) -> dict:
    now = now or _now()
    promoted_ids: list[str] = []
    self_id = canonical_entity_id(IMPLICIT_SELF_NAME)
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
    return {
        "promoted": promoted,
        "demoted": demoted,
        "examined": examined,
        "active": int(active or 0),
    }


def _merge_evidence_metadata(first, second) -> str:
    merged: dict = {}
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
) -> dict:
    from agent_gateway.services.memory import entity_merge

    return entity_merge.merge_entities(
        source_entity_id,
        target_entity_id,
        decision="auto",
        reason="merge_anchors",
        db_path=db_path,
        refresh_embedding=refresh_embedding,
        allow_blocked_target=True,
    )


def _legacy_merge_anchors(
    source_entity_id: str,
    target_entity_id: str,
    *,
    db_path: str | None = None,
    refresh_embedding: bool = True,
) -> dict:
    source = str(source_entity_id or "")
    target = str(target_entity_id or "")
    if not source or not target or source == target:
        return {"mentions": 0, "edges": 0, "aliases": 0}
    now = _now()
    with store.connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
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
            "SELECT alias_key, scope, alias, created_at FROM entity_aliases "
            "WHERE entity_id=?",
            (source,),
        ).fetchall()
        for alias_key, scope, alias, created_at in alias_rows:
            existing_alias = connection.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias_key=? AND scope=?",
                (alias_key, scope),
            ).fetchone()
            if existing_alias is not None:
                connection.execute(
                    "DELETE FROM entity_aliases WHERE alias_key=? AND scope=?",
                    (alias_key, scope),
                )
                if str(existing_alias[0]) == target:
                    continue
            cursor = connection.execute(
                "INSERT INTO entity_aliases "
                "(alias_key, scope, entity_id, alias, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (alias_key, scope, target, alias, created_at),
            )
            aliases += cursor.rowcount
        connection.execute("DELETE FROM entity_aliases WHERE entity_id=?", (source,))
        source_name = connection.execute(
            "SELECT name FROM entities WHERE entity_id=?", (source,)
        ).fetchone()
        if source_name:
            alias = str(source_name[0] or "").strip()
            key = normalize_alias(alias)
            if key:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO entity_aliases "
                    "(alias_key, scope, entity_id, alias, created_at) "
                    "VALUES (?, '', ?, ?, ?)",
                    (key, target, alias, now),
                )
                aliases += cursor.rowcount
        edges = 0
        edge_rows = connection.execute(
            "SELECT edge_id, from_id, to_id, type, predicate, weight, metadata, "
            "valid_from, valid_to, supports, contradicts FROM memory_edges "
            "WHERE from_id=? OR to_id=?",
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
            ) = row
            new_from = target if from_id == source else from_id
            new_to = target if to_id == source else to_id
            if new_from == new_to:
                connection.execute(
                    "DELETE FROM memory_edges WHERE edge_id=?", (edge_id,)
                )
                edges += 1
                continue
            existing = connection.execute(
                "SELECT edge_id, metadata, valid_from, valid_to, supports, "
                "contradicts, weight FROM memory_edges "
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
                ) = existing
                starts = [x for x in (keep_from, valid_from) if x]
                merged_from = min(starts) if starts else None
                active = keep_to in (None, "") or valid_to in (None, "")
                ends = [x for x in (keep_to, valid_to) if x]
                merged_to = None if active else (max(ends) if ends else None)
                connection.execute(
                    "UPDATE memory_edges SET weight=?, metadata=?, valid_from=?, "
                    "valid_to=?, supports=?, contradicts=? WHERE edge_id=?",
                    (
                        max(float(keep_weight or 0), float(weight or 0)),
                        _merge_evidence_metadata(keep_meta, metadata),
                        merged_from,
                        merged_to,
                        int(keep_supports or 0) + int(supports or 0),
                        int(keep_contradicts or 0) + int(contradicts or 0),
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
        source_anchor = connection.execute(
            "SELECT metadata FROM anchors WHERE entity_id=?", (source,)
        ).fetchone()
        if source_anchor is not None:
            meta = _merge_evidence_metadata(source_anchor[0], None)
            try:
                parsed = json.loads(meta)
            except ValueError:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            parsed["merged_into"] = target
            connection.execute(
                "UPDATE anchors SET status='merged', metadata=?, updated_at=? "
                "WHERE entity_id=?",
                (json.dumps(parsed, ensure_ascii=False), now, source),
            )
        target_anchor = connection.execute(
            "SELECT 1 FROM anchors WHERE entity_id=?", (target,)
        ).fetchone()
        if target_anchor is None:
            connection.execute(
                "INSERT INTO anchors "
                "(entity_id, kind, scope, priority, status, protected, implicit, "
                "use_count, created_at, updated_at, metadata) "
                "VALUES (?, '', '', 5, 'active', 0, 0, 0, ?, ?, '{}')",
                (target, now, now),
            )
        elif source_anchor is not None:
            connection.execute(
                "UPDATE anchors SET status='active', updated_at=? WHERE entity_id=?",
                (now, target),
            )
        connection.commit()
    if refresh_embedding:
        refresh_anchor_embedding(target, db_path=db_path, now=now)
    return {
        "mentions": int(mentions or 0),
        "edges": int(edges or 0),
        "aliases": int(aliases or 0),
    }


def _fetch_alias_rows(connection, user_id: str) -> list[tuple]:
    return connection.execute(
        "SELECT ea.alias_key, ea.alias, ea.entity_id, e.name, a.kind, "
        "a.priority, a.use_count, a.implicit FROM entity_aliases ea "
        "JOIN anchors a ON a.entity_id=ea.entity_id "
        "JOIN entities e ON e.entity_id=a.entity_id "
        "WHERE a.status='active' AND (a.scope='' OR a.scope=?) "
        "ORDER BY a.priority DESC, a.use_count DESC, ea.entity_id ASC "
        "LIMIT ?",
        (str(user_id or ""), ALIAS_SCAN_LIMIT),
    ).fetchall()


def _alias_matches(alias_key: str, text: str) -> bool:
    if not alias_key:
        return False
    if len(alias_key) < 2 and alias_key not in _SINGLE_CHAR_ALIASES:
        return False
    if alias_key.isascii():
        import re

        pattern = rf"(?<![a-z0-9]){re.escape(alias_key)}(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return alias_key in text


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom > 1e-10 else 0.0


def resolve_anchors(
    text: str,
    *,
    user_id: str = "",
    limit: int = 3,
    fuzzy: bool = True,
    fuzzy_floor: float = 0.55,
    recall: bool = False,
    db_path: str | None = None,
) -> list[dict]:
    raw = str(text or "").strip()
    if not raw:
        return []
    limit = max(1, min(20, int(limit)))
    normalized = normalize_alias(raw)
    best: dict[str, dict] = {}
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
        ) in rows:
            if recall and implicit and str(alias_key) not in _RECALL_SELF_KEYS:
                continue
            if not _alias_matches(str(alias_key), normalized):
                continue
            match_len = len(str(alias_key))
            current = best.get(str(entity_id))
            if current is None or match_len > current["_len"]:
                best[str(entity_id)] = {
                    "entity_id": str(entity_id),
                    "name": str(name),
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
    connection,
    text: str,
    existing: list[dict],
    limit: int,
    fuzzy_floor: float,
    *,
    recall: bool = False,
) -> list[dict]:
    try:
        from agent_gateway.services.mcp import server_embed

        model = server_embed.EMBEDDER_MODEL
        query = server_embed.embed_query(text)
    except Exception as e:  # noqa: BLE001 - fuzzy is an enhancement
        logger.warning(f"[anchors] fuzzy query embed failed: {e}")
        return []
    if query is None:
        return []
    query = np.asarray(query, dtype=np.float32)
    seen = {item["entity_id"] for item in existing}
    rows = connection.execute(
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.use_count, "
        "a.embedding, a.embedding_model, a.implicit FROM anchors a "
        "JOIN entities e ON e.entity_id=a.entity_id "
        "WHERE a.status='active' AND a.embedding IS NOT NULL "
        "ORDER BY a.priority DESC, a.use_count DESC, a.entity_id ASC "
        "LIMIT 200"
    ).fetchall()
    scored: list[dict] = []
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
    ) in rows:
        entity_id = str(entity_id)
        if entity_id in seen:
            continue
        if recall and implicit:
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
        scored.append(
            {
                "entity_id": entity_id,
                "name": str(name),
                "kind": str(kind or ""),
                "matched_alias": str(name),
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


def _resolve_anchor_row(connection, anchor: str, user_id: str):
    text = str(anchor or "").strip()
    if not text:
        return None
    key = normalize_alias(text)
    return connection.execute(
        "SELECT a.entity_id, e.name, a.kind, a.priority, a.status FROM anchors a "
        "JOIN entities e ON e.entity_id=a.entity_id WHERE a.status='active' AND ("
        "a.entity_id=? OR e.name=? COLLATE NOCASE OR EXISTS ("
        "SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=a.entity_id "
        "AND ea.alias_key=? AND (ea.scope='' OR ea.scope=?))) "
        "ORDER BY CASE WHEN a.entity_id=? THEN 0 ELSE 1 END, "
        "a.priority DESC, a.use_count DESC, a.entity_id ASC LIMIT 1",
        (text, text, key, str(user_id or ""), text),
    ).fetchone()


def _json_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        loaded = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _evidence_ids(raw) -> list[str]:
    meta = _json_dict(raw)
    items = meta.get("evidence")
    if not isinstance(items, list):
        return []
    return [str(item) for item in items if str(item)]


def anchor_profile(
    anchor: str,
    *,
    user_id: str = "",
    max_related: int = 3,
    touch: bool = False,
    db_path: str | None = None,
) -> dict | None:
    with store.connect(db_path) as connection:
        row = _resolve_anchor_row(connection, anchor, user_id)
        if row is None:
            return None
        entity_id, name, kind, priority = (
            str(row[0]),
            str(row[1]),
            str(row[2] or ""),
            int(row[3] or 0),
        )
        facts: list[dict] = []
        evidence: list[str] = []
        related: list[dict] = []
        now_dt = datetime.now().astimezone()
        fact_rows = connection.execute(
            "SELECT me.edge_id, me.to_id, me.predicate, me.supports, "
            "me.contradicts, me.metadata, me.valid_from, e.name, me.category, "
            "me.slot, me.polarity, me.confidence FROM memory_edges me "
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
        ) in fact_rows:
            if not _is_current(valid_from, None, now_dt):
                continue
            ev = _evidence_ids(metadata)
            for item in ev:
                if item not in evidence:
                    evidence.append(item)
            facts.append(
                {
                    "edge_id": int(edge_id),
                    "predicate": str(predicate or ""),
                    "object": str(to_name or to_id),
                    "object_id": str(to_id),
                    "supports": int(supports or 0),
                    "contradicts": int(contradicts or 0),
                    "confidence": confidence,
                    "category": str(category or "other"),
                    "slot": str(slot or ""),
                    "polarity": str(polarity or ""),
                    "personal": fact_rules.is_personal(category),
                    "evidence_count": len(ev),
                    "valid_from": valid_from,
                }
            )
        facts.sort(
            key=lambda item: fact_rules.profile_sort_key(
                category=item["category"],
                confidence=item["confidence"],
                valid_from=item["valid_from"],
                supports=item["supports"],
                evidence_count=item["evidence_count"],
                edge_id=item["edge_id"],
            )
        )
        related_rows = connection.execute(
            "SELECT me.to_id, e.name, a.kind, me.predicate, me.supports, "
            "me.valid_from FROM memory_edges me "
            "JOIN anchors a ON a.entity_id=me.to_id AND a.status='active' "
            "JOIN entities e ON e.entity_id=me.to_id "
            "WHERE me.from_id=? AND me.type='fact' AND me.valid_to IS NULL "
            "UNION ALL "
            "SELECT me.from_id, e.name, a.kind, me.predicate, me.supports, "
            "me.valid_from FROM memory_edges me "
            "JOIN anchors a ON a.entity_id=me.from_id AND a.status='active' "
            "JOIN entities e ON e.entity_id=me.from_id "
            "WHERE me.to_id=? AND me.type='fact' AND me.valid_to IS NULL "
            "ORDER BY supports DESC, valid_from DESC",
            (entity_id, entity_id),
        ).fetchall()
        seen_related: set[tuple[str, str]] = set()
        limit_related = max(0, int(max_related))
        if limit_related:
            for (
                rel_id,
                rel_name,
                rel_kind,
                predicate,
                supports,
                valid_from,
            ) in related_rows:
                if str(rel_id) == entity_id or not _is_current(
                    valid_from, None, now_dt
                ):
                    continue
                key = (str(rel_id), str(predicate or ""))
                if key in seen_related:
                    continue
                seen_related.add(key)
                related.append(
                    {
                        "entity_id": str(rel_id),
                        "name": str(rel_name or rel_id),
                        "kind": str(rel_kind or ""),
                        "predicate": str(predicate or ""),
                        "supports": int(supports or 0),
                    }
                )
                if len(related) >= limit_related:
                    break
        memories: list[dict] = []
        if evidence:
            placeholders = ",".join("?" for _ in evidence)
            nodes = connection.execute(
                "SELECT node_id, title, metadata, created_at FROM memory_nodes "
                f"WHERE status='active' AND node_id IN ({placeholders}) "
                "ORDER BY created_at DESC",
                evidence,
            ).fetchall()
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
    return {
        "entity_id": entity_id,
        "name": name,
        "kind": kind,
        "priority": priority,
        "facts": facts,
        "memories": memories,
        "related": related,
        "truncated": False,
    }


def list_anchors(
    query: str = "",
    *,
    limit: int = 20,
    include_implicit: bool = False,
    db_path: str | None = None,
) -> list[dict]:
    limit = max(1, min(100, int(limit)))
    filters = ["a.status='active'"]
    params: list = []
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
        "AND me.valid_to IS NULL AND (me.from_id=a.entity_id OR me.to_id=a.entity_id)), "
        "(SELECT COUNT(*) FROM entity_mentions em JOIN memory_nodes n "
        "ON n.node_id=em.memory_id AND n.status='active' WHERE em.entity_id=a.entity_id) "
        "FROM anchors a JOIN entities e ON e.entity_id=a.entity_id "
        f"WHERE {' AND '.join(filters)} "
        "ORDER BY a.priority DESC, a.use_count DESC, e.name ASC, a.entity_id ASC "
        "LIMIT ?"
    )
    params.append(limit)
    with store.connect(db_path) as connection:
        rows = connection.execute(sql, params).fetchall()
    return [
        {
            "entity_id": str(row[0]),
            "name": str(row[1]),
            "kind": str(row[2] or ""),
            "priority": int(row[3] or 0),
            "implicit": bool(row[4]),
            "use_count": int(row[5] or 0),
            "last_used_at": row[6],
            "fact_count": int(row[7] or 0),
            "mention_count": int(row[8] or 0),
        }
        for row in rows
    ]


def _fact_line(fact: dict) -> str:
    return " | ".join(
        (
            str(fact.get("edge_id")),
            str(fact.get("predicate") or ""),
            str(fact.get("object") or ""),
            str(fact.get("category") or ""),
            "" if fact.get("confidence") is None else str(fact.get("confidence")),
            str(fact.get("valid_from") or ""),
        )
    )


def _relevance_cache_key(query_text: str, facts: list[dict]) -> tuple:
    signature = tuple(
        (fact.get("edge_id"), fact.get("predicate"), fact.get("object"))
        for fact in facts
    )
    return (str(query_text or "").strip(), signature)


def _judge_relevant_facts(query_text: str, candidates: list[dict]) -> list[int] | None:
    key = _relevance_cache_key(query_text, candidates)
    now = time.monotonic()
    cached = _RELEVANCE_CACHE.get(key)
    if cached is not None:
        stamped, ids = cached
        if now - stamped <= RELEVANCE_CACHE_TTL:
            _RELEVANCE_CACHE.move_to_end(key)
            return list(ids)
        _RELEVANCE_CACHE.pop(key, None)
    if not llm_client.is_configured():
        return None
    facts_text = "\n".join(_fact_line(fact) for fact in candidates)
    try:
        prompt = prompt_loader.prompt(
            "anchor_relevance", query_text=query_text, facts_text=facts_text
        )
        raw = llm_client.chat(
            prompt,
            temperature=0.0,
            timeout=RELEVANCE_TIMEOUT,
            disable_thinking=True,
            label="Anchor relevance failed",
        )
    except Exception as e:  # noqa: BLE001 - relevance is an enhancement
        logger.warning(f"[anchors] relevance judge failed: {e}")
        return None
    parsed = llm_client.parse_json(raw)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("relevant"), list):
        logger.warning("[anchors] relevance judge returned invalid JSON")
        return None
    allowed = {int(fact["edge_id"]) for fact in candidates}
    ids: list[int] = []
    for value in parsed["relevant"]:
        try:
            edge_id = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if edge_id in allowed and edge_id not in ids:
            ids.append(edge_id)
    _RELEVANCE_CACHE[key] = (now, ids)
    while len(_RELEVANCE_CACHE) > RELEVANCE_CACHE_SIZE:
        _RELEVANCE_CACHE.popitem(last=False)
    return list(ids)


def select_relevant_facts(
    facts: list[dict],
    query_text: str,
    *,
    limit: int,
    core_slots: frozenset[str] | set[str] = fact_rules.CORE_SLOTS,
) -> tuple[list[dict], bool]:
    if not facts or int(limit) <= 0:
        return [], False
    limit = int(limit)
    core = [fact for fact in facts if fact.get("slot") in core_slots][:3]
    core_ids = {fact.get("edge_id") for fact in core}
    rest = [fact for fact in facts if fact.get("edge_id") not in core_ids]
    candidates = rest[:RELEVANCE_MAX_CANDIDATES]
    fallback = (core + candidates)[:limit]
    if (
        not str(query_text or "").strip()
        or not config.memory_anchors_recall_relevance()
        or not candidates
    ):
        return fallback, False
    ids = _judge_relevant_facts(query_text, candidates)
    if ids is None:
        return fallback, True
    by_id = {fact.get("edge_id"): fact for fact in candidates}
    selected = list(core)
    selected_ids = set(core_ids)
    for edge_id in ids:
        fact = by_id.get(edge_id)
        if fact is not None and edge_id not in selected_ids:
            selected.append(fact)
            selected_ids.add(edge_id)
    return selected[:limit], False


def recall_anchors(
    text: str,
    *,
    user_id: str = "",
    limit: int = 3,
    max_related: int = 3,
    max_chars: int = 2000,
    fuzzy: bool = True,
    fuzzy_floor: float = 0.55,
    touch: bool = True,
    query_text: str = "",
    db_path: str | None = None,
    meta: dict | None = None,
) -> tuple[list[dict], int]:
    resolved = resolve_anchors(
        text,
        user_id=user_id,
        limit=limit,
        fuzzy=fuzzy,
        fuzzy_floor=fuzzy_floor,
        recall=True,
        db_path=db_path,
    )
    max_facts = config.memory_anchors_recall_max_facts()
    profiles: list[dict] = []
    for item in resolved:
        profile = anchor_profile(
            item["entity_id"],
            user_id=user_id,
            max_related=max_related,
            touch=touch,
            db_path=db_path,
        )
        if profile is None:
            continue
        profile["facts"] = [
            fact
            for fact in profile.get("facts") or []
            if fact.get("personal")
            and fact.get("polarity") != "negative"
            and int(fact.get("evidence_count") or 0) > 0
        ]
        profile["facts"], degraded = select_relevant_facts(
            profile["facts"], query_text, limit=max_facts
        )
        if degraded:
            profile["relevance_degraded"] = True
        profile["matched_alias"] = item.get("matched_alias") or profile["name"]
        profile["match_kind"] = item.get("match_kind") or "alias"
        profile["score"] = item.get("score")
        profiles.append(profile)
    trimmed, used = _trim_profiles(profiles, max_chars)
    if meta is not None:
        meta["all_dropped"] = bool(profiles) and not trimmed
    return trimmed, used


def _json_len(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _trim_profiles(profiles: list[dict], max_chars: int) -> tuple[list[dict], int]:
    if not profiles:
        return [], 0
    if max_chars <= 0:
        return profiles, _json_len(profiles)
    result = []
    for item in profiles:
        copy = dict(item)
        copy["facts"] = []
        copy["memories"] = []
        copy["related"] = []
        copy["truncated"] = False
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


def _anchor_text(connection, entity_id: str) -> tuple[str, list[str]]:
    row = connection.execute(
        "SELECT e.name, e.aliases FROM entities e WHERE e.entity_id=?",
        (entity_id,),
    ).fetchone()
    if row is None:
        return "", []
    name = str(row[0] or "").strip()
    aliases = []
    if name:
        aliases.append(name)
    raw_aliases = []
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
    connection, entity_id: str, vector: np.ndarray, model: str, now: str
):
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
        from agent_gateway.services.mcp import server_embed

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
        from agent_gateway.services.mcp import server_embed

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
) -> dict:
    created = _now()
    size = int(batch_size) if int(batch_size) > 0 else EMBED_BATCH
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT a.entity_id, a.embedding, a.embedding_model, e.name, e.aliases "
            "FROM anchors a JOIN entities e ON e.entity_id=a.entity_id "
            "WHERE a.status='active' ORDER BY a.priority DESC, a.entity_id ASC"
        ).fetchall()
    try:
        from agent_gateway.services.mcp import server_embed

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
            from agent_gateway.services.mcp import server_embed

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
