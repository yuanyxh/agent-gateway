"""Cold/hot layer archival: retire old hot memories, archive stale cold points, decay heat.

The entry module injects its current `hot_memory` / `qdrant` on every round via
`get_state`, because the hot layer is initialized lazily and may be missing when
the scheduler starts.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from qdrant_client.models import FieldCondition, Filter, MatchAny

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.settings import (
    ARCHIVED_AT_FIELD,
    ARCHIVE_DAYS,
    ARCHIVE_INTERVAL_HOURS,
    COLD_COLLECTION,
    COLD_SOURCE_MEMORY_IDS_FIELD,
    COLD_STALE_FIELD,
    DEFAULT_HEAT_SCORE,
    DEFAULT_USER_ID,
    HEAT_DECAY_PER_DAY,
    PROCESSED_FIELD,
    PROCESSED_RETIRED_MASK,
    STATUS_ARCHIVED,
    STATUS_FIELD,
)
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import retention
from agent_gateway.services.memory import store as memory_store

logger = setup_logging("server")


def _mark_cold_stale_for(
    memory_ids: list[str],
    qdrant,
    *,
    require_all_sources: bool = False,
    db_path: str | None = None,
) -> int:
    if not memory_ids or qdrant is None:
        return 0
    try:
        selector = Filter(
            must=[
                FieldCondition(
                    key=COLD_SOURCE_MEMORY_IDS_FIELD,
                    match=MatchAny(any=sorted(set(memory_ids))),
                )
            ]
        )
        points = []
        offset = None
        while True:
            batch, offset = qdrant.scroll(
                collection_name=COLD_COLLECTION,
                scroll_filter=selector,
                limit=1000,
                offset=offset,
                with_payload=require_all_sources,
                with_vectors=False,
            )
            points.extend(batch or [])
            if offset is None:
                break
        if not points:
            return 0
        if not require_all_sources:
            marked = [point.id for point in points]
        else:
            candidates: list[tuple[object, list[str]]] = []
            all_source_ids: list[str] = []
            for point in points:
                payload = getattr(point, "payload", None) or {}
                raw = payload.get(COLD_SOURCE_MEMORY_IDS_FIELD)
                source_ids = (
                    [str(item) for item in raw if str(item)]
                    if isinstance(raw, list)
                    else []
                )
                if not source_ids:
                    continue
                candidates.append((point.id, source_ids))
                all_source_ids.extend(source_ids)
            if not candidates:
                return 0
            statuses = memory_entities.node_statuses(all_source_ids, db_path=db_path)
            marked = [
                point_id
                for point_id, source_ids in candidates
                if all(
                    not memory_entities._is_active_status(statuses.get(sid))
                    for sid in source_ids
                )
            ]
        if marked:
            qdrant.set_payload(
                collection_name=COLD_COLLECTION,
                payload={COLD_STALE_FIELD: True},
                points=marked,
            )
        return len(marked)
    except Exception as e:
        logger.warning(f"Cold stale marking failed: {e}")
        return 0


def _archive_payload(payload: dict, flags_retired: int, now_iso: str) -> dict:
    nested = payload.get("metadata")
    nested_meta = dict(nested) if isinstance(nested, dict) else None
    if nested_meta is not None:
        nested_meta[STATUS_FIELD] = STATUS_ARCHIVED
        nested_meta["archived"] = True
        nested_meta[ARCHIVED_AT_FIELD] = now_iso
        nested_meta[PROCESSED_FIELD] = flags_retired
    patch = {
        "status": STATUS_ARCHIVED,
        "archived": True,
        "archived_at": now_iso,
        PROCESSED_FIELD: flags_retired,
    }
    if nested_meta is not None:
        patch["metadata"] = nested_meta
    return patch


def run_archive_sync_impl(
    hot_memory,
    qdrant,
    now=None,
    *,
    db_path: str | None = None,
    meta: dict | None = None,
) -> tuple[int, int, int]:
    now = now or datetime.now()
    now_iso = now.isoformat()
    cold_cutoff = (now - timedelta(days=ARCHIVE_DAYS)).isoformat()
    archived_hot, archived_count, decayed_count = 0, 0, 0
    archived_ids: list[str] = []
    hot_failed = 0
    hot_scanned = 0
    hot_pages = 0
    hot_truncated = False
    hot_remaining: int | None = None
    hot_offset = None
    if hot_memory:
        try:
            vs = hot_memory.vector_store
            qfilter = vs._create_filter({"user_id": DEFAULT_USER_ID})
            while True:
                scroll_result = vs.client.scroll(
                    collection_name=vs.collection_name,
                    scroll_filter=qfilter,
                    limit=1000,
                    offset=hot_offset,
                    with_payload=True,
                    with_vectors=False,
                )
                points, next_offset = (
                    scroll_result
                    if isinstance(scroll_result, tuple)
                    else (scroll_result, None)
                )
                hot_pages += 1
                hot_scanned += len(points or [])
                for point in points or []:
                    payload = point.payload or {}
                    nested = payload.get("metadata")
                    nested_protected = isinstance(nested, dict) and nested.get(
                        "protected"
                    )
                    if (
                        payload.get("archived")
                        or payload.get("status") == STATUS_ARCHIVED
                    ):
                        continue
                    if payload.get("protected") or nested_protected:
                        continue
                    if not retention.is_expired(payload, now):
                        continue
                    nested_meta = nested if isinstance(nested, dict) else {}
                    flags = int(
                        payload.get(PROCESSED_FIELD)
                        or nested_meta.get(PROCESSED_FIELD)
                        or 0
                    )
                    patch = _archive_payload(
                        payload, flags | PROCESSED_RETIRED_MASK, now_iso
                    )
                    try:
                        vs.client.set_payload(
                            collection_name=vs.collection_name,
                            payload=patch,
                            points=[point.id],
                        )
                        archived_hot += 1
                        archived_ids.append(str(point.id))
                    except Exception as e:
                        hot_failed += 1
                        logger.warning(
                            f"Hot archive set_payload failed for {point.id}: {e}"
                        )
                hot_offset = next_offset
                if hot_offset is None:
                    break
        except Exception as e:
            hot_truncated = True
            hot_remaining = None
            logger.warning(f"Hot cleanup failed: {e}")
        if archived_ids:
            memory_link.record_hot_status(
                archived_ids, STATUS_ARCHIVED, db_path=db_path
            )
            try:
                memory_entities.reconcile_superseded_memories(
                    archived_ids,
                    db_path=db_path,
                    now=now_iso,
                    reason=STATUS_ARCHIVED,
                )
            except Exception as e:
                logger.warning(f"Archived fact reconcile failed: {e}")
                memory_entities.record_pending_reconcile(
                    archived_ids, reason=STATUS_ARCHIVED, db_path=db_path
                )
            _mark_cold_stale_for(
                archived_ids,
                qdrant,
                require_all_sources=True,
                db_path=db_path,
            )
    archived_cold_points: list[str] = []
    if qdrant:
        try:
            scroll_limit, scroll_offset, cold_processed = 1000, None, 0
            while True:
                batch, scroll_offset = qdrant.scroll(
                    collection_name=COLD_COLLECTION,
                    with_payload=True,
                    with_vectors=False,
                    limit=scroll_limit,
                    offset=scroll_offset,
                )
                if not batch:
                    break
                for point in batch:
                    cold_processed += 1
                    payload = point.payload or {}
                    last_access = payload.get("last_accessed_at", "")
                    heat_score = payload.get("heat_score", DEFAULT_HEAT_SCORE)
                    stale_and_old = payload.get(COLD_STALE_FIELD) and (
                        not last_access or last_access < cold_cutoff
                    )
                    if not payload.get("archived") and (
                        (last_access and last_access < cold_cutoff) or stale_and_old
                    ):
                        try:
                            qdrant.set_payload(
                                collection_name=COLD_COLLECTION,
                                payload={"archived": True},
                                points=[point.id],
                            )
                            archived_count += 1
                            archived_cold_points.append(str(point.id))
                        except Exception:
                            pass
                    if last_access and not payload.get("archived"):
                        try:
                            last_dt = datetime.fromisoformat(last_access)
                            days_since = (now - last_dt).days
                            if days_since > 0:
                                new_heat = max(
                                    0.1, heat_score - HEAT_DECAY_PER_DAY * days_since
                                )
                                if abs(new_heat - heat_score) > 0.001:
                                    qdrant.set_payload(
                                        collection_name=COLD_COLLECTION,
                                        payload={"heat_score": new_heat},
                                        points=[point.id],
                                    )
                                    decayed_count += 1
                        except Exception:
                            pass
                if scroll_offset is None:
                    break
        except Exception as e:
            logger.warning(f"Cold archive check failed: {e}")
    if archived_cold_points:
        archived_nodes: list[str] = []
        for point_id in archived_cold_points:
            try:
                node = memory_store.find_node_by_point_id(point_id, db_path=db_path)
                if node and node.get("node_id"):
                    memory_store.set_status(
                        node["node_id"], STATUS_ARCHIVED, db_path=db_path
                    )
                    archived_nodes.append(str(node["node_id"]))
            except Exception as e:
                logger.warning(f"Cold archive node status failed for {point_id}: {e}")
        if archived_nodes:
            try:
                memory_entities.reconcile_superseded_memories(
                    archived_nodes,
                    db_path=db_path,
                    now=now_iso,
                    reason=STATUS_ARCHIVED,
                )
            except Exception as e:
                logger.warning(f"Cold archived fact reconcile failed: {e}")
                memory_entities.record_pending_reconcile(
                    archived_nodes, reason=STATUS_ARCHIVED, db_path=db_path
                )
    if meta is not None:
        meta.update(
            {
                "pages": hot_pages,
                "scanned": hot_scanned,
                "archived": archived_hot,
                "failed": hot_failed,
                "truncated": hot_truncated,
                "remaining": hot_remaining if hot_truncated else 0,
                "next_offset": hot_offset if hot_truncated else None,
                "cold_archived": archived_count,
                "cold_decayed": decayed_count,
            }
        )
    return archived_hot, archived_count, decayed_count


async def run_archive_sync(
    hot_memory, qdrant, ensure_hot_memory, now=None
) -> tuple[int, int, int]:
    # Same reason as recall: `run_archive_sync_impl` only checks `if hot_memory` and does
    # not initialize it. If there is no hot-layer call for more than one archive period
    # (24h), archiving spins idly and only reports hot_archived=0. It must be invoked on the
    # event loop (impl runs in the executor), hence it is placed here.
    await ensure_hot_memory()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, run_archive_sync_impl, hot_memory, qdrant, now
    )


async def archive_scheduler(get_state, ensure_hot_memory):
    await asyncio.sleep(300)
    while True:
        hot_memory, qdrant = get_state()
        logger.info("=== Archive check started ===")
        try:
            archived_hot, archived_count, decayed_count = await asyncio.wait_for(
                run_archive_sync(hot_memory, qdrant, ensure_hot_memory), timeout=300
            )
            logger.info(
                f"=== Archive check finished: hot_archived={archived_hot}, "
                f"cold_archived={archived_count}, cold_decayed={decayed_count} ==="
            )
        except asyncio.TimeoutError:
            logger.warning("Archive check timed out")
        except Exception as e:
            logger.warning(f"Archive check failed: {e}")
        await asyncio.sleep(ARCHIVE_INTERVAL_HOURS * 3600)
