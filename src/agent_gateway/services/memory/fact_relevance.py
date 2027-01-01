"""Local hybrid relevance selection for anchor facts.

Signals: persisted fact embeddings for coarse recall, lexical overlap and the
profile order as a local prior, then a local cross-encoder reranker over the
top coarse candidates. No LLM is invoked; every stage degrades locally.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime
from typing import Any

import numpy as np

from agent_gateway.core import config
from agent_gateway.core import embedder as server_embed
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event, get_event
from agent_gateway.core.principal import personal_scope_id
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.memory import store
from agent_gateway.services.retrieval import rerank as rerank
from agent_gateway.services.retrieval.text.analyzer import split_terms

logger = setup_logging("server")


def fact_text(fact: dict[str, Any]) -> str:
    return " ".join(
        part
        for part in (
            str(fact.get("predicate") or "").strip(),
            str(fact.get("object") or "").strip(),
        )
        if part
    )


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _encode_vector(vector: Any, dims: int) -> bytes | None:
    arr = np.asarray(vector, dtype=np.float32).reshape(-1)
    if arr.shape[0] != dims or not np.all(np.isfinite(arr)):
        return None
    return bytes(arr.astype("<f4", copy=False).tobytes())


def _decode_vector(blob: Any, dims: int) -> np.ndarray | None:
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    if len(blob) != dims * 4:
        return None
    arr = np.frombuffer(bytes(blob), dtype="<f4").astype(np.float32, copy=True)
    if not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 0.0:
        return None
    return arr / norm


def _unit_vector(vector: Any, dims: int) -> np.ndarray | None:
    arr = np.asarray(vector, dtype=np.float32).reshape(-1)
    if arr.shape[0] != dims or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 0.0:
        return None
    return arr / norm


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 3)


def load_vectors(
    db_path: str,
    edge_ids: list[int],
    identity: str,
    dims: int,
    *,
    context: TenantContext | None = None,
) -> dict[int, tuple[str, np.ndarray]]:
    if not edge_ids:
        return {}
    chunk_size = config.memory_anchors_relevance(context).sqlite_chunk
    result: dict[int, tuple[str, np.ndarray]] = {}
    try:
        with store.readonly_connect(db_path) as connection:
            tables = store.table_names(connection)
            if "fact_embeddings" not in tables:
                return {}
            for start in range(0, len(edge_ids), chunk_size):
                chunk = edge_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = connection.execute(
                    "SELECT edge_id, model, dims, text_hash, vector "
                    f"FROM fact_embeddings WHERE edge_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for edge_id, model, row_dims, text_hash, blob in rows:
                    if str(model or "") != identity or int(row_dims or 0) != dims:
                        continue
                    vector = _decode_vector(blob, dims)
                    if vector is None:
                        continue
                    result[int(edge_id)] = (str(text_hash or ""), vector)
    except (sqlite3.Error, FileNotFoundError, OSError) as e:
        logger.warning(f"[anchors] fact vector load failed: {e}")
    return result


def _store_vectors(
    db_path: str,
    rows: list[tuple[int, str, int, str, bytes, str]],
) -> int:
    if not rows:
        return 0
    with store.connect(db_path) as connection:
        edge_ids = [row[0] for row in rows]
        scopes: dict[int, str] = {}
        for start in range(0, len(edge_ids), 500):
            chunk = edge_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for edge_id, scope_id in connection.execute(
                f"SELECT edge_id, scope_id FROM memory_edges "
                f"WHERE edge_id IN ({placeholders})",
                chunk,
            ).fetchall():
                scopes[int(edge_id)] = str(scope_id or "")
        ctx = current_tenant_context() or TenantContext.default_local()
        fallback = personal_scope_id(ctx.tenant_id, ctx.user_id)
        payload = [
            (
                edge_id,
                model,
                dims,
                text_hash,
                sqlite3.Binary(blob),
                updated_at,
                scopes.get(int(edge_id)) or fallback,
            )
            for edge_id, model, dims, text_hash, blob, updated_at in rows
        ]
        connection.executemany(
            "INSERT INTO fact_embeddings "
            "(edge_id, model, dims, text_hash, vector, updated_at, scope_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(edge_id) DO UPDATE SET "
            "model=excluded.model, dims=excluded.dims, text_hash=excluded.text_hash, "
            "vector=excluded.vector, updated_at=excluded.updated_at, "
            "scope_id=CASE WHEN excluded.scope_id != '' "
            "THEN excluded.scope_id ELSE fact_embeddings.scope_id END",
            payload,
        )
    return len(rows)


def _layout(context: TenantContext | None = None) -> StorageLayout:
    ctx = context if context is not None else TenantContext.default_local()
    return StorageLayout.from_config(ctx)


def _embed_texts(
    texts: list[str], context: TenantContext | None = None
) -> list[np.ndarray]:
    if not texts:
        return []
    try:
        return list(server_embed.embed_texts(texts, _layout(context)))
    except Exception as e:  # noqa: BLE001 - embedding is a best-effort signal
        logger.warning(f"[anchors] fact embedding failed: {e}")
        return []


def ensure_vectors(
    db_path: str,
    entries: list[tuple[int, str]],
    *,
    identity: str,
    dims: int,
    persist: bool = True,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    edge_ids = [edge_id for edge_id, _text in entries]
    stored = load_vectors(db_path, edge_ids, identity, dims, context=context)
    vectors: dict[int, np.ndarray] = {}
    missing: list[tuple[int, str, str]] = []
    for edge_id, text in entries:
        digest = _text_hash(text)
        cached = stored.get(edge_id)
        if cached is not None and cached[0] == digest:
            vectors[edge_id] = cached[1]
        else:
            missing.append((edge_id, text, digest))
    stats: dict[str, Any] = {
        "ready": len(vectors),
        "missing": len(missing),
        "embedded": 0,
        "unavailable": False,
    }
    if not missing:
        return {"vectors": vectors, "stats": stats}
    if not persist:
        stats["missing"] = len(missing)
        return {"vectors": vectors, "stats": stats}
    now = datetime.now().isoformat()
    rows: list[tuple[int, str, int, str, bytes, str]] = []
    batch_size = config.memory_anchors_relevance(context).embed_batch
    for start in range(0, len(missing), batch_size):
        batch = missing[start : start + batch_size]
        embedded = _embed_texts([text for _edge_id, text, _digest in batch], context)
        if len(embedded) != len(batch):
            stats["unavailable"] = True
            break
        for (edge_id, _text, digest), vector in zip(batch, embedded):
            blob = _encode_vector(vector, dims)
            if blob is None:
                continue
            normalized = _decode_vector(blob, dims)
            if normalized is None:
                continue
            vectors[edge_id] = normalized
            rows.append((edge_id, identity, dims, digest, blob, now))
    stored_rows = 0
    try:
        stored_rows = _store_vectors(db_path, rows)
    except sqlite3.Error as e:
        logger.warning(f"[anchors] fact vector store failed: {e}")
    stats["embedded"] = stored_rows
    stats["ready"] = len(vectors)
    stats["missing"] = len(entries) - len(vectors)
    return {"vectors": vectors, "stats": stats}


def _query_vector(
    query: str, dims: int, context: TenantContext | None = None
) -> np.ndarray | None:
    try:
        vector = server_embed.embed_query(query, _layout(context))
    except Exception as e:  # noqa: BLE001 - vector signal is optional
        logger.warning(f"[anchors] query embedding failed: {e}")
        return None
    if vector is None:
        return None
    return _unit_vector(vector, dims)


def _log_selection(detail: dict[str, Any]) -> None:
    summary = {
        "engine": detail.get("engine"),
        "degraded": detail.get("degraded"),
        "facts_total": detail.get("facts_total"),
        "pool_size": detail.get("pool_size"),
        "kept": detail.get("kept"),
        "filtered": detail.get("filtered"),
        "vector_ready": detail.get("vector_ready"),
        "vector_missing": detail.get("vector_missing"),
        "vector_embedded": detail.get("vector_embedded"),
        "rerank_scored": detail.get("rerank_scored"),
        "latency_ms": detail.get("latency_ms"),
    }
    spec = get_event("server", Event.ANCHORS_RELEVANCE)
    marker = spec.marker if spec is not None else Event.ANCHORS_RELEVANCE.value
    logger.info(
        "%s %s",
        marker,
        json.dumps(summary, ensure_ascii=False, sort_keys=True),
    )


def select_relevant(
    facts: list[dict[str, Any]],
    query_text: str,
    *,
    limit: int,
    db_path: str | None = None,
    meta: dict[str, Any] | None = None,
    persist_vectors: bool = True,
    context: TenantContext | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    started = time.perf_counter()
    if meta is not None:
        meta["relevance_filtered"] = 0
        meta["limit_remaining"] = 0
    total = len(facts)
    relevance = config.memory_anchors_relevance(context)
    rerank_threshold = rerank.min_score(context)
    max_candidates = relevance.max_candidates
    core_slots = frozenset(relevance.core_slots)
    core_direct_limit = relevance.core_direct_limit
    layout = _layout(context)
    identity = str(layout.embedder_spec.identity)
    dims = int(layout.embedder_dims)
    detail: dict[str, Any] = {
        "engine": "profile",
        "reranker_model": None,
        "reranker_available": False,
        "degraded": False,
        "degraded_reason": None,
        "embedder_identity": identity,
        "vector_ready": False,
        "vector_ready_count": 0,
        "vector_missing": 0,
        "vector_embedded": 0,
        "vector_unavailable": False,
        "facts_total": total,
        "pool_size": 0,
        "pool_dropped_edge_ids": [],
        "lexical_hits": 0,
        "rerank_scored": 0,
        "rerank_positive": 0,
        "core_direct": 0,
        "kept": 0,
        "filtered": 0,
        "items": [],
        "latency_ms": {},
    }
    if not facts or int(limit) <= 0:
        if meta is not None:
            meta["facts_remaining"] = total
            meta["limit_remaining"] = total
            meta["candidates_truncated"] = False
            meta["candidates_remaining"] = 0
            meta["relevance"] = detail
        detail["latency_ms"] = {"total": _ms(started)}
        return [], False
    limit = int(limit)
    query = str(query_text or "").strip()
    if not query:
        pool_size = min(total, max_candidates)
        selected = facts[: min(limit, pool_size)]
        candidates_truncated = total > pool_size
        candidates_remaining = total - pool_size
        limit_remaining = max(0, pool_size - len(selected))
        if meta is not None:
            meta["candidates_truncated"] = candidates_truncated
            meta["candidates_remaining"] = candidates_remaining
            meta["limit_remaining"] = limit_remaining
            meta["facts_remaining"] = candidates_remaining + limit_remaining
            meta["relevance"] = detail
        detail["pool_size"] = pool_size
        detail["kept"] = len(selected)
        detail["latency_ms"] = {"total": _ms(started)}
        return selected, False

    lexical_started = time.perf_counter()
    query_terms = set(split_terms(query))
    texts: list[str] = []
    edge_ids: list[int] = []
    lexical_scores: list[float] = []
    lexical_hits = 0
    for fact in facts:
        text = fact_text(fact)
        texts.append(text)
        edge_ids.append(int(fact.get("edge_id") or 0))
        matched = len(query_terms & set(split_terms(text))) if query_terms else 0
        if matched:
            lexical_hits += 1
        lexical_scores.append(matched / len(query_terms) if query_terms else 0.0)
    edge_counts: dict[int, int] = {}
    for edge_id in edge_ids:
        edge_counts[edge_id] = edge_counts.get(edge_id, 0) + 1
    valid_ids = {
        edge_id for edge_id, count in edge_counts.items() if edge_id > 0 and count == 1
    }
    entries = [
        (edge_ids[index], texts[index])
        for index in range(total)
        if edge_ids[index] in valid_ids
    ]
    lexical_ms = _ms(lexical_started)

    vector_started = time.perf_counter()
    vectors: dict[int, np.ndarray] = {}
    vector_stats: dict[str, Any] = {
        "ready": 0,
        "missing": len(entries),
        "embedded": 0,
        "unavailable": False,
    }
    if db_path and entries:
        ensured = ensure_vectors(
            db_path,
            entries,
            identity=identity,
            dims=dims,
            persist=persist_vectors,
            context=context,
        )
        vectors = ensured["vectors"]
        vector_stats = ensured["stats"]
    query_vector = _query_vector(query, dims, context) if vectors else None
    vector_scores: list[float | None] = []
    for index in range(total):
        edge_id = edge_ids[index]
        vector = vectors.get(edge_id) if edge_id in valid_ids else None
        if query_vector is None or vector is None:
            vector_scores.append(None)
            continue
        cosine = float(np.dot(query_vector, vector))
        vector_scores.append(max(-1.0, min(1.0, cosine)))
    vector_ms = _ms(vector_started)

    rows: list[dict[str, Any]] = []
    for index, fact in enumerate(facts):
        profile_score = 1.0 / (1.0 + index)
        core = str(fact.get("slot") or "").strip().lower() in core_slots
        vector_score = vector_scores[index]
        pre = (
            relevance.lexical_weight * lexical_scores[index]
            + relevance.vector_weight * max(0.0, vector_score or 0.0)
            + relevance.profile_weight * profile_score
            + (relevance.core_boost if core else 0.0)
        )
        rows.append(
            {
                "index": index,
                "edge_id": edge_ids[index],
                "lexical": lexical_scores[index],
                "vector": vector_score,
                "profile": profile_score,
                "core": core,
                "pre": pre,
                "rerank": None,
                "stage": "pool",
            }
        )
    ranked_pre = sorted(rows, key=lambda row: (-float(row["pre"]), row["index"]))
    core_rows = [row for row in ranked_pre if row["core"]][:core_direct_limit]
    core_row_ids = {int(row["index"]) for row in core_rows}
    rest_rows = [row for row in ranked_pre if int(row["index"]) not in core_row_ids]
    pool_rows = core_rows + rest_rows[: max(0, max_candidates - len(core_rows))]
    pool_indices = {int(row["index"]) for row in pool_rows}
    pool_dropped_ids = [
        int(row["edge_id"])
        for row in ranked_pre
        if int(row["index"]) not in pool_indices
    ]
    pool_size = len(pool_rows)
    candidates_truncated = total > pool_size
    candidates_remaining = total - pool_size

    rerank_started = time.perf_counter()
    reranker = rerank.get_reranker()
    degraded = False
    degraded_reason: str | None = None
    rerank_failed = False
    engine = "lexical_vector" if query_vector is not None else "lexical_profile"
    rerank_scored = 0
    rerank_positive = 0
    scored_scores: dict[int, float] = {}
    if reranker is not None:
        try:
            scores = reranker.score_pairs(
                query, [texts[int(row["index"])] for row in pool_rows]
            )
            if len(scores) != len(pool_rows):
                raise ValueError(
                    f"reranker returned {len(scores)} scores for {len(pool_rows)} facts"
                )
            for row, score in zip(pool_rows, scores):
                scored_scores[int(row["index"])] = float(score)
        except Exception as e:  # noqa: BLE001 - reranker failure degrades locally
            logger.warning(f"[anchors] reranker scoring failed: {e}")
            reranker = None
            rerank_failed = True
            scored_scores = {}
    core_selected: list[dict[str, Any]] = []
    if reranker is not None:
        engine = "reranker"
        rerank_scored = len(scored_scores)
        for row in pool_rows:
            score = scored_scores[int(row["index"])]
            row["rerank"] = score
            row["stage"] = "filtered" if score <= rerank_threshold else "candidate"
        core_pool = [row for row in pool_rows if row["core"]][:core_direct_limit]
        core_pool_ids = {int(row["index"]) for row in core_pool}
        non_core = [row for row in pool_rows if int(row["index"]) not in core_pool_ids]
        rerank_positive = sum(
            1 for row in pool_rows if float(row["rerank"]) > rerank_threshold
        )
        positive = sorted(
            (row for row in non_core if float(row["rerank"]) > rerank_threshold),
            key=lambda row: (-float(row["rerank"]), row["index"]),
        )
        core_selected = core_pool[:limit]
        remaining_slots = max(0, limit - len(core_selected))
        selected_positive = positive[:remaining_slots]
        selected_rows = core_selected + selected_positive
        selected_ids = {int(row["index"]) for row in selected_rows}
        filtered_ids = {
            int(row["index"])
            for row in non_core
            if float(row["rerank"]) <= rerank_threshold
        }
        relevance_filtered = len(filtered_ids)
        limit_remaining = max(0, len(core_pool) + len(positive) - len(selected_rows))
        for row in pool_rows:
            idx = int(row["index"])
            if idx in selected_ids:
                row["stage"] = "kept"
            elif idx in filtered_ids:
                row["stage"] = "filtered"
            else:
                row["stage"] = "limit"
    else:
        degraded = True
        degraded_reason = "reranker_error" if rerank_failed else "reranker_unavailable"
        core_pool = [row for row in pool_rows if row["core"]][:core_direct_limit]
        core_pool_ids = {int(row["index"]) for row in core_pool}
        ordered_rest = sorted(
            (row for row in pool_rows if int(row["index"]) not in core_pool_ids),
            key=lambda row: (-float(row["pre"]), row["index"]),
        )
        ordered = core_pool + ordered_rest
        selected_rows = ordered[:limit]
        core_selected = [
            row for row in selected_rows if int(row["index"]) in core_pool_ids
        ]
        for row in selected_rows:
            row["stage"] = "kept"
        for row in ordered[len(selected_rows) :]:
            row["stage"] = "limit"
        relevance_filtered = 0
        limit_remaining = max(0, pool_size - len(selected_rows))
    rerank_ms = _ms(rerank_started)

    facts_remaining = candidates_remaining + limit_remaining
    if meta is not None:
        meta["candidates_truncated"] = candidates_truncated
        meta["candidates_remaining"] = candidates_remaining
        meta["relevance_filtered"] = relevance_filtered
        meta["limit_remaining"] = limit_remaining
        meta["facts_remaining"] = facts_remaining
    detail.update(
        {
            "engine": engine,
            "reranker_model": rerank.MODEL_NAME if engine == "reranker" else None,
            "reranker_available": engine == "reranker",
            "degraded": degraded,
            "degraded_reason": degraded_reason,
            "vector_ready": bool(query_vector is not None and vectors),
            "vector_ready_count": int(vector_stats.get("ready") or 0),
            "vector_missing": total - int(vector_stats.get("ready") or 0),
            "vector_embedded": int(vector_stats.get("embedded") or 0),
            "vector_unavailable": bool(vector_stats.get("unavailable")),
            "pool_size": pool_size,
            "pool_dropped_edge_ids": pool_dropped_ids,
            "lexical_hits": lexical_hits,
            "rerank_scored": rerank_scored,
            "rerank_positive": rerank_positive,
            "core_direct": len(core_selected),
            "kept": len(selected_rows),
            "filtered": relevance_filtered,
            "items": [
                {
                    "edge_id": row["edge_id"],
                    "rank": row["index"],
                    "lexical": round(float(row["lexical"]), 4),
                    "vector": (
                        None
                        if row["vector"] is None
                        else round(float(row["vector"]), 4)
                    ),
                    "profile": round(float(row["profile"]), 4),
                    "core": bool(row["core"]),
                    "pre": round(float(row["pre"]), 4),
                    "rerank": (
                        None
                        if row["rerank"] is None
                        else round(float(row["rerank"]), 4)
                    ),
                    "stage": row["stage"],
                }
                for row in sorted(pool_rows, key=lambda row: row["index"])
            ],
            "latency_ms": {
                "lexical": lexical_ms,
                "vector": vector_ms,
                "rerank": rerank_ms,
                "total": _ms(started),
            },
        }
    )
    if meta is not None:
        meta["relevance"] = detail
    _log_selection(detail)
    return [facts[int(row["index"])] for row in selected_rows], degraded


def _db_fact_rows(
    connection: sqlite3.Connection, edge_ids: list[int] | None = None
) -> list[tuple[int, str]]:
    query = (
        "SELECT me.edge_id, me.predicate, COALESCE(te.name, me.to_id) "
        "FROM memory_edges me "
        "LEFT JOIN entities te ON te.entity_id=me.to_id "
        "WHERE me.type='fact' AND me.valid_to IS NULL AND me.anchor_worthy=1"
    )
    params: list[object] = []
    if edge_ids:
        placeholders = ",".join("?" for _ in edge_ids)
        query += f" AND me.edge_id IN ({placeholders})"
        params.extend(edge_ids)
    query += " ORDER BY me.edge_id"
    entries: list[tuple[int, str]] = []
    for edge_id, predicate, obj in connection.execute(query, params).fetchall():
        entries.append(
            (
                int(edge_id),
                fact_text({"predicate": predicate, "object": obj}),
            )
        )
    return entries


def backfill_fact_embeddings(
    *,
    db_path: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    limit: int = 0,
    batch_size: int = 0,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    path = str(db_path or store.graph_db_path())
    layout = _layout(context)
    identity = str(layout.embedder_spec.identity)
    dims = int(layout.embedder_dims)
    if dry_run:
        with store.readonly_connect(path) as connection:
            entries = _db_fact_rows(connection)
    else:
        with store.connect(path) as connection:
            entries = _db_fact_rows(connection)
    all_ids = [edge_id for edge_id, _text in entries]
    stored = load_vectors(path, all_ids, identity, dims, context=context)
    pending: list[tuple[int, str, str]] = []
    skipped = 0
    for edge_id, text in entries:
        digest = _text_hash(text)
        cached = stored.get(edge_id)
        if not force and cached is not None and cached[0] == digest:
            skipped += 1
            continue
        pending.append((edge_id, text, digest))
    if limit and limit > 0:
        pending = pending[:limit]
    result: dict[str, Any] = {
        "total": len(entries),
        "existing": len(stored),
        "skipped": skipped,
        "pending": len(pending),
        "embedded": 0,
        "failed": 0,
        "dry_run": dry_run,
        "identity": identity,
    }
    if dry_run or not pending:
        _log_backfill_result(result)
        return result
    default_batch = config.memory_anchors_relevance(context).embed_batch
    size = int(batch_size) if int(batch_size) > 0 else default_batch
    for start in range(0, len(pending), size):
        batch = pending[start : start + size]
        vectors = _embed_texts([text for _edge_id, text, _digest in batch], context)
        if len(vectors) != len(batch):
            result["failed"] += len(batch)
            continue
        now = datetime.now().isoformat()
        rows: list[tuple[int, str, int, str, bytes, str]] = []
        for (edge_id, _text, digest), vector in zip(batch, vectors):
            blob = _encode_vector(vector, dims)
            if blob is None:
                result["failed"] += 1
                continue
            rows.append((edge_id, identity, dims, digest, blob, now))
        try:
            result["embedded"] += _store_vectors(path, rows)
        except sqlite3.Error as e:
            logger.warning(f"[anchors] fact vector backfill batch failed: {e}")
            result["failed"] += len(rows)
    _log_backfill_result(result)
    return result


def _log_backfill_result(result: dict[str, Any]) -> None:
    backfill_spec = get_event("server", Event.FACT_EMBEDDING_BACKFILL)
    assert backfill_spec is not None
    logger.info(
        "%s %s",
        backfill_spec.marker,
        json.dumps(result, ensure_ascii=False, sort_keys=True),
    )


__all__ = [
    "backfill_fact_embeddings",
    "ensure_vectors",
    "fact_text",
    "load_vectors",
    "rerank",
    "select_relevant",
]
