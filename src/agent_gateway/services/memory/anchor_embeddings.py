"""Anchor embedding refresh and backfill helpers."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import numpy as np

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import anchor_facts, store

logger = setup_logging("server")
EMBED_BATCH = 100


def _layout(context: TenantContext | None = None) -> StorageLayout:
    ctx = context if context is not None else TenantContext.default_local()
    return StorageLayout.from_config(ctx)


def _now() -> str:
    return datetime.now().isoformat()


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
        anchor_facts.SELF_ENTITY_NAME
        if str(entity_id) == anchor_facts.SELF_ENTITY_ID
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
    entity_id: str,
    *,
    db_path: str | None = None,
    now: str | None = None,
    context: TenantContext | None = None,
) -> bool:
    try:
        return _refresh_anchor_embedding(
            entity_id, db_path=db_path, now=now, context=context
        )
    except Exception as e:  # noqa: BLE001 - embedding refresh is best-effort
        logger.warning(f"[anchors] embedding refresh failed for {entity_id}: {e}")
        return False


def _refresh_anchor_embedding(
    entity_id: str,
    *,
    db_path: str | None = None,
    now: str | None = None,
    context: TenantContext | None = None,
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
    layout = _layout(context)
    try:
        from agent_gateway.core import embedder as server_embed

        vectors = server_embed.embed_texts([text], layout)
        if not vectors:
            return False
        vector = np.asarray(vectors[0], dtype=np.float32)
        model = layout.embedder_model
    except Exception as e:  # noqa: BLE001 - vector backfill must degrade
        logger.warning(f"[anchors] embedding failed for {entity_id}: {e}")
        return False
    with store.connect(db_path) as connection:
        _store_embedding(connection, entity_id, vector, model, now)
    return True


def _maybe_refresh_embedding(
    entity_id: str,
    *,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> None:
    try:
        from agent_gateway.core import embedder as server_embed

        if server_embed.embedder_loaded(_layout(context)):
            refresh_anchor_embedding(entity_id, db_path=db_path, context=context)
    except Exception as e:  # noqa: BLE001 - embedding is best-effort
        logger.warning(f"[anchors] embedding refresh skipped for {entity_id}: {e}")


def backfill_anchor_embeddings(
    *,
    force: bool = False,
    limit: int = 0,
    db_path: str | None = None,
    batch_size: int = 0,
    context: TenantContext | None = None,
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
        layout = _layout(context)
        model = layout.embedder_model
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

            vectors = server_embed.embed_texts(texts, layout)
        except Exception as e:  # noqa: BLE001 - batch failure must not stop next batch
            logger.warning(f"[anchors] embedding batch failed: {e}")
            vectors = []
        if not vectors:
            failed += len(batch)
            continue
        with store.connect(db_path) as connection:
            for (entity_id, _name), vector in zip(batch, vectors):
                vec = np.asarray(vector, dtype=np.float32)
                if vec.shape[0] != layout.embedder_dims:
                    failed += 1
                    continue
                _store_embedding(connection, entity_id, vec, model, created)
                updated += 1
    return {"updated": updated, "skipped": skipped, "failed": failed}
