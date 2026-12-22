"""Cold/hot layer archival: retire old hot memories, archive stale cold points, decay heat.

The entry module injects its current `hot_memory` / `qdrant` on every round via
`get_state`, because the hot layer is initialized lazily and may be missing when
the scheduler starts.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from qdrant_client.models import (
    FieldCondition,
    Filter,
    MatchAny,
    MatchValue,
    PointIdsList,
    PointStruct,
)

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
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.memory import store as memory_store

logger = setup_logging("server")

ARCHIVE_COLLECTION_SUFFIX = "_archive"
RELOCATE_BATCH_SIZE = 100
_MEM0_CORE_PAYLOAD_KEYS = {
    "data",
    "hash",
    "created_at",
    "updated_at",
    "id",
    "text_lemmatized",
    "attributed_to",
    "user_id",
    "agent_id",
    "run_id",
    "actor_id",
    "role",
}


def archive_collection_name(hot: Any) -> str:
    vector_store = getattr(hot, "vector_store", None)
    collection = str(getattr(vector_store, "collection_name", "") or "")
    return f"{collection}{ARCHIVE_COLLECTION_SUFFIX}" if collection else ""


def _is_archived_payload(payload: dict[str, Any]) -> bool:
    nested = payload.get("metadata")
    return bool(
        payload.get("archived")
        or payload.get(STATUS_FIELD) == STATUS_ARCHIVED
        or (
            isinstance(nested, dict)
            and (nested.get("archived") or nested.get(STATUS_FIELD) == STATUS_ARCHIVED)
        )
    )


def _archived_filter() -> Filter:
    return Filter(
        should=[
            FieldCondition(key="archived", match=MatchValue(value=True)),
            FieldCondition(key=STATUS_FIELD, match=MatchValue(value=STATUS_ARCHIVED)),
            FieldCondition(key="metadata.archived", match=MatchValue(value=True)),
            FieldCondition(
                key=f"metadata.{STATUS_FIELD}",
                match=MatchValue(value=STATUS_ARCHIVED),
            ),
        ]
    )


def _payload_signature(payload: dict[str, Any] | None) -> str:
    return json.dumps(payload or {}, sort_keys=True, ensure_ascii=False, default=str)


def _hot_store(hot: Any) -> tuple[Any, str, str]:
    vector_store = getattr(hot, "vector_store", None) if hot is not None else None
    if vector_store is None:
        return None, "", ""
    return (
        getattr(vector_store, "client", None),
        str(getattr(vector_store, "collection_name", "") or ""),
        archive_collection_name(hot),
    )


def _ensure_archive_collection(
    client: Any, hot_collection: str, archive_collection: str
) -> None:
    if client.collection_exists(archive_collection):
        return
    info = client.get_collection(hot_collection)
    params = info.config.params
    sparse = getattr(params, "sparse_vectors", None)
    client.create_collection(
        collection_name=archive_collection,
        vectors_config=getattr(params, "vectors", None),
        sparse_vectors_config=sparse or None,
    )


def get_archived_payload(hot: Any, memory_id: str) -> dict[str, Any] | None:
    client, _, archive_name = _hot_store(hot)
    if not client or not archive_name or not memory_id:
        return None
    try:
        if not client.collection_exists(archive_name):
            return None
        points = client.retrieve(
            collection_name=archive_name,
            ids=[memory_id],
            with_payload=True,
            with_vectors=False,
        )
    except Exception as e:
        logger.warning(f"Archive read failed for {memory_id}: {e}")
        return None
    if not points:
        return None
    return dict(points[0].payload or {})


def row_from_payload(memory_id: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    payload = payload or {}
    additional: dict[str, Any] = {
        key: value
        for key, value in payload.items()
        if key not in _MEM0_CORE_PAYLOAD_KEYS
    }
    return {
        "id": memory_id,
        "memory": payload.get("data", ""),
        "hash": payload.get("hash"),
        "created_at": payload.get("created_at"),
        "updated_at": payload.get("updated_at"),
        "metadata": additional,
    }


def _merged_payload(
    payload: dict[str, Any], meta: dict[str, Any] | None
) -> dict[str, Any]:
    updated: dict[str, Any] = dict(payload or {})
    for key, value in (meta or {}).items():
        if key != "metadata":
            updated[key] = value
    nested = updated.get("metadata")
    if isinstance(nested, dict):
        merged = dict(nested)
        for key, value in (meta or {}).items():
            if key != "metadata":
                merged[key] = value
        updated["metadata"] = merged
    return updated


def _retrieve_archive_record(client: Any, archive_name: str, memory_id: str) -> Any:
    points = client.retrieve(
        collection_name=archive_name,
        ids=[memory_id],
        with_payload=True,
        with_vectors=True,
    )
    return points[0] if points else None


def relocate_archived_points(hot: Any) -> dict[str, int]:
    """Copy archived hot points into the archive collection, verify, then delete."""
    stats = {"relocated": 0, "failed": 0}
    client, hot_name, archive_name = _hot_store(hot)
    if not client or not hot_name or not archive_name:
        return stats
    try:
        _ensure_archive_collection(client, hot_name, archive_name)
    except Exception as e:
        logger.warning(f"Archive collection setup failed: {e}")
        stats["failed"] += 1
        return stats
    offset = None
    while True:
        try:
            points, next_offset = client.scroll(
                collection_name=hot_name,
                scroll_filter=_archived_filter(),
                limit=RELOCATE_BATCH_SIZE,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
        except Exception as e:
            logger.warning(f"Archive hot scan failed: {e}")
            stats["failed"] += 1
            break
        if not points:
            break
        moved_ids = []
        for point in points:
            payload = dict(point.payload or {})
            if not _is_archived_payload(payload):
                continue
            try:
                client.upsert(
                    collection_name=archive_name,
                    points=[
                        PointStruct(id=point.id, vector=point.vector, payload=payload)
                    ],
                )
                archived = client.retrieve(
                    collection_name=archive_name,
                    ids=[point.id],
                    with_payload=True,
                    with_vectors=False,
                )
                if not archived or _payload_signature(
                    archived[0].payload
                ) != _payload_signature(payload):
                    raise RuntimeError("archive copy verification failed")
                moved_ids.append(point.id)
            except Exception as e:
                stats["failed"] += 1
                logger.warning(f"Archive relocate failed for {point.id}: {e}")
        if moved_ids:
            try:
                client.delete(
                    collection_name=hot_name,
                    points_selector=PointIdsList(points=moved_ids),
                )
                stats["relocated"] += len(moved_ids)
            except Exception as e:
                stats["failed"] += len(moved_ids)
                logger.warning(f"Archive hot delete failed: {e}")
        if next_offset is None:
            break
        offset = next_offset
    if stats["relocated"] or stats["failed"]:
        logger.info(
            f"Archive relocation: relocated={stats['relocated']} "
            f"failed={stats['failed']}"
        )
    return stats


def restore_archived_point(
    hot: Any, memory_id: str, meta: dict[str, Any] | None
) -> bool:
    """Move one archived point back into the hot collection with updated metadata."""
    client, hot_name, archive_name = _hot_store(hot)
    if not client or not hot_name or not archive_name:
        return False
    try:
        record = _retrieve_archive_record(client, archive_name, memory_id)
        if record is None:
            return False
        payload = _merged_payload(dict(record.payload or {}), meta)
        client.upsert(
            collection_name=hot_name,
            points=[PointStruct(id=record.id, vector=record.vector, payload=payload)],
        )
        restored = client.retrieve(
            collection_name=hot_name,
            ids=[memory_id],
            with_payload=True,
            with_vectors=False,
        )
        if not restored or _payload_signature(
            restored[0].payload
        ) != _payload_signature(payload):
            raise RuntimeError("restore verification failed")
        try:
            client.delete(
                collection_name=archive_name,
                points_selector=PointIdsList(points=[memory_id]),
            )
        except Exception as e:
            logger.warning(f"Archive cleanup after restore failed for {memory_id}: {e}")
        return True
    except Exception as e:
        logger.warning(f"Restore archived point failed for {memory_id}: {e}")
        return False


def update_archived_payload(
    hot: Any, memory_id: str, meta: dict[str, Any] | None
) -> bool:
    client, _, archive_name = _hot_store(hot)
    if not client or not archive_name:
        return False
    try:
        record = _retrieve_archive_record(client, archive_name, memory_id)
        if record is None:
            return False
        payload = _merged_payload(dict(record.payload or {}), meta)
        client.upsert(
            collection_name=archive_name,
            points=[PointStruct(id=record.id, vector=record.vector, payload=payload)],
        )
        return True
    except Exception as e:
        logger.warning(f"Archive payload update failed for {memory_id}: {e}")
        return False


def delete_archived_point(hot: Any, memory_id: str) -> bool:
    client, _, archive_name = _hot_store(hot)
    if not client or not archive_name or not memory_id:
        return False
    try:
        if not client.collection_exists(archive_name):
            return False
        points = client.retrieve(
            collection_name=archive_name,
            ids=[memory_id],
            with_payload=False,
            with_vectors=False,
        )
        if not points:
            return False
        client.delete(
            collection_name=archive_name,
            points_selector=PointIdsList(points=[memory_id]),
        )
        return True
    except Exception as e:
        logger.warning(f"Archive delete failed for {memory_id}: {e}")
        return False


def drop_archived_points(hot: Any, memory_ids: list[str]) -> int:
    """Remove stale archive copies when hot is authoritative for these ids."""
    ids = [str(memory_id) for memory_id in memory_ids if memory_id]
    if not ids:
        return 0
    client, _, archive_name = _hot_store(hot)
    if not client or not archive_name:
        return 0
    try:
        if not client.collection_exists(archive_name):
            return 0
        points = client.retrieve(
            collection_name=archive_name,
            ids=ids,
            with_payload=False,
            with_vectors=False,
        )
        found = [point.id for point in points or []]
        if not found:
            return 0
        client.delete(
            collection_name=archive_name,
            points_selector=PointIdsList(points=found),
        )
        return len(found)
    except Exception as e:
        logger.warning(f"Archive duplicate cleanup failed: {e}")
        return 0


def rollback_relocated(hot: Any) -> dict[str, int]:
    """Move every archived point back to hot unchanged."""
    stats = {"restored": 0, "failed": 0}
    client, hot_name, archive_name = _hot_store(hot)
    if not client or not hot_name or not archive_name:
        stats["failed"] += 1
        return stats
    try:
        exists = client.collection_exists(archive_name)
    except Exception as e:
        logger.warning(f"Archive rollback collection check failed: {e}")
        stats["failed"] += 1
        exists = False
    if exists:
        offset = None
        while True:
            try:
                points, next_offset = client.scroll(
                    collection_name=archive_name,
                    limit=RELOCATE_BATCH_SIZE,
                    offset=offset,
                    with_payload=True,
                    with_vectors=True,
                )
            except Exception as e:
                logger.warning(f"Archive rollback scan failed: {e}")
                stats["failed"] += 1
                break
            if not points:
                break
            restored_ids = []
            for point in points:
                payload = dict(point.payload or {})
                try:
                    existing = client.retrieve(
                        collection_name=hot_name,
                        ids=[point.id],
                        with_payload=False,
                        with_vectors=False,
                    )
                    if not existing:
                        client.upsert(
                            collection_name=hot_name,
                            points=[
                                PointStruct(
                                    id=point.id,
                                    vector=point.vector,
                                    payload=payload,
                                )
                            ],
                        )
                        restored = client.retrieve(
                            collection_name=hot_name,
                            ids=[point.id],
                            with_payload=True,
                            with_vectors=False,
                        )
                        if not restored or _payload_signature(
                            restored[0].payload
                        ) != _payload_signature(payload):
                            raise RuntimeError("rollback verification failed")
                    restored_ids.append(point.id)
                except Exception as e:
                    stats["failed"] += 1
                    logger.warning(f"Archive rollback failed for {point.id}: {e}")
            if restored_ids:
                try:
                    client.delete(
                        collection_name=archive_name,
                        points_selector=PointIdsList(points=restored_ids),
                    )
                    stats["restored"] += len(restored_ids)
                except Exception as e:
                    stats["failed"] += len(restored_ids)
                    logger.warning(f"Archive rollback delete failed: {e}")
            if next_offset is None:
                break
            offset = next_offset
    return stats


def archive_status(hot: Any) -> dict[str, int]:
    hot_archived = 0
    archived_points = 0
    client, hot_name, archive_name = _hot_store(hot)
    if client and hot_name:
        try:
            result = client.count(
                collection_name=hot_name,
                count_filter=_archived_filter(),
                exact=True,
            )
            hot_archived = int(result.count)
        except Exception as e:
            logger.warning(f"Archive status hot count failed: {e}")
        if archive_name:
            try:
                if client.collection_exists(archive_name):
                    archived_points = int(
                        client.count(collection_name=archive_name, exact=True).count
                    )
            except Exception as e:
                logger.warning(f"Archive status archive count failed: {e}")
    return {
        "hot_archived": hot_archived,
        "archive_points": archived_points,
    }


def _mark_cold_stale_for(
    memory_ids: list[str],
    qdrant: Any,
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
        points: list[Any] = []
        offset: Any = None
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


def _archive_payload(
    payload: dict[str, Any], flags_retired: int, now_iso: str
) -> dict[str, Any]:
    nested = payload.get("metadata")
    nested_meta = dict(nested) if isinstance(nested, dict) else None
    if nested_meta is not None:
        nested_meta[STATUS_FIELD] = STATUS_ARCHIVED
        nested_meta["archived"] = True
        nested_meta[ARCHIVED_AT_FIELD] = now_iso
        nested_meta[PROCESSED_FIELD] = flags_retired
    patch: dict[str, Any] = {
        "status": STATUS_ARCHIVED,
        "archived": True,
        "archived_at": now_iso,
        PROCESSED_FIELD: flags_retired,
    }
    if nested_meta is not None:
        patch["metadata"] = nested_meta
    return patch


def run_archive_sync_impl(
    hot_memory: Any,
    qdrant: Any,
    now: datetime | None = None,
    *,
    db_path: str | None = None,
    meta: dict[str, Any] | None = None,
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
        relocated = relocate_archived_points(hot_memory)
        if meta is not None:
            meta["relocated"] = relocated["relocated"]
            meta["relocate_failed"] = relocated["failed"]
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
    hot_memory: Any,
    qdrant: Any,
    ensure_hot_memory: Callable[[], Awaitable[object]],
    now: datetime | None = None,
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


async def archive_scheduler(
    get_state: Callable[[], tuple[Any, Any]],
    ensure_hot_memory: Callable[[], Awaitable[object]],
) -> None:
    interval = ARCHIVE_INTERVAL_HOURS * 3600
    if ARCHIVE_INTERVAL_HOURS <= 0:
        schedule_status.configure("archive", enabled=False, interval_seconds=0)
        schedule_status.finish(
            "archive", "disabled", result={"reason": "interval_disabled"}
        )
        return
    schedule_status.configure(
        "archive",
        enabled=True,
        interval_seconds=interval,
        next_run_in_seconds=300,
    )
    await asyncio.sleep(300)
    while True:
        hot_memory, qdrant = get_state()
        trace_id = schedule_status.start("archive")
        logger.info("=== Archive check started ===")
        try:
            archived_hot, archived_count, decayed_count = await asyncio.wait_for(
                run_archive_sync(hot_memory, qdrant, ensure_hot_memory), timeout=300
            )
            result = {
                "hot_archived": archived_hot,
                "cold_archived": archived_count,
                "cold_decayed": decayed_count,
            }
            schedule_status.finish("archive", "ok", result=result, trace_id=trace_id)
            logger.info(
                f"=== Archive check finished: hot_archived={archived_hot}, "
                f"cold_archived={archived_count}, cold_decayed={decayed_count} ==="
            )
        except asyncio.TimeoutError:
            schedule_status.finish(
                "archive", "timeout", error="archive check timed out", trace_id=trace_id
            )
            logger.warning("Archive check timed out")
        except Exception as e:
            schedule_status.finish("archive", "error", error=str(e), trace_id=trace_id)
            logger.warning(f"Archive check failed: {e}")
        schedule_status.configure("archive", next_run_in_seconds=interval)
        await asyncio.sleep(interval)
