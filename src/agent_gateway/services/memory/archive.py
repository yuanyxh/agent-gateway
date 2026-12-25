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
    COLD_SOURCE_MEMORY_IDS_FIELD,
    COLD_STALE_FIELD,
    PROCESSED_FIELD,
    PROCESSED_RETIRED_MASK,
    STATUS_ARCHIVED,
    STATUS_FIELD,
    MemoryTuning,
    StorageLayout,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import projection as memory_projection
from agent_gateway.services.memory import write_sync
from agent_gateway.services.memory import retention
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.memory import store as memory_store

logger = setup_logging("server")


def _resolve_context(context: TenantContext | None = None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _layout(context: TenantContext | None = None) -> StorageLayout:
    return StorageLayout.from_config(_resolve_context(context))


def _tuning(context: TenantContext | None = None) -> MemoryTuning:
    return MemoryTuning.from_config(_resolve_context(context))


def _user_id(context: TenantContext | None = None) -> str:
    return _resolve_context(context).user_id


def _scope_visible(payload: dict[str, Any] | None, scope_filter: Any = None) -> bool:
    from agent_gateway.core.scope import current_scope_filter, metadata_visible

    filt = scope_filter if scope_filter is not None else current_scope_filter()
    if filt is None:
        return True
    data = dict(payload or {})
    nested = data.get("metadata")
    if isinstance(nested, dict):
        merged = dict(nested)
        for key, value in data.items():
            merged.setdefault(key, value)
        data = merged
    return metadata_visible(data, filt)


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


def _retrieve_points(
    client: Any,
    collection_name: str,
    ids: list[str],
    *,
    with_payload: bool,
    with_vectors: bool,
    check_exists: bool = False,
) -> list[Any]:
    if check_exists and not client.collection_exists(collection_name):
        return []
    return list(
        client.retrieve(
            collection_name=collection_name,
            ids=ids,
            with_payload=with_payload,
            with_vectors=with_vectors,
        )
        or []
    )


def get_archived_payload(
    hot: Any, memory_id: str, *, raise_on_error: bool = False
) -> dict[str, Any] | None:
    client, _, archive_name = _hot_store(hot)
    if not client or not archive_name or not memory_id:
        return None
    try:
        points = _retrieve_points(
            client,
            archive_name,
            [memory_id],
            with_payload=True,
            with_vectors=False,
            check_exists=True,
        )
    except Exception as e:
        logger.warning(f"Archive read failed for {memory_id}: {e}")
        if raise_on_error:
            raise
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
    points = _retrieve_points(
        client,
        archive_name,
        [memory_id],
        with_payload=True,
        with_vectors=True,
    )
    return points[0] if points else None


def _transfer_points(
    client: Any,
    source: str,
    destination: str,
    *,
    scroll_filter: Filter | None = None,
    skip_existing_destination: bool = False,
    require_archived: bool = False,
    scan_error: str,
    item_error: str,
    delete_error: str,
    verify_error: str,
    scope_filter: Any = None,
) -> tuple[int, int]:
    moved = 0
    failed = 0
    offset = None
    while True:
        try:
            scroll_kwargs: dict[str, Any] = {}
            if scroll_filter is not None:
                scroll_kwargs["scroll_filter"] = scroll_filter
            points, next_offset = client.scroll(
                collection_name=source,
                limit=RELOCATE_BATCH_SIZE,
                offset=offset,
                with_payload=True,
                with_vectors=True,
                **scroll_kwargs,
            )
        except Exception as e:
            logger.warning(f"{scan_error}: {e}")
            return moved, failed + 1
        if not points:
            break
        moved_ids = []
        for point in points:
            payload = dict(point.payload or {})
            if require_archived and not _is_archived_payload(payload):
                continue
            if not _scope_visible(payload, scope_filter):
                continue
            try:
                existing = (
                    _retrieve_points(
                        client,
                        destination,
                        [point.id],
                        with_payload=False,
                        with_vectors=False,
                    )
                    if skip_existing_destination
                    else []
                )
                if not existing:
                    client.upsert(
                        collection_name=destination,
                        points=[
                            PointStruct(
                                id=point.id, vector=point.vector, payload=payload
                            )
                        ],
                    )
                    transferred = _retrieve_points(
                        client,
                        destination,
                        [point.id],
                        with_payload=True,
                        with_vectors=False,
                    )
                    if not transferred or _payload_signature(
                        transferred[0].payload
                    ) != _payload_signature(payload):
                        raise RuntimeError(verify_error)
                moved_ids.append(point.id)
            except Exception as e:
                failed += 1
                logger.warning(f"{item_error} {point.id}: {e}")
        if moved_ids:
            try:
                client.delete(
                    collection_name=source,
                    points_selector=PointIdsList(points=moved_ids),
                )
                moved += len(moved_ids)
            except Exception as e:
                failed += len(moved_ids)
                logger.warning(f"{delete_error}: {e}")
        if next_offset is None:
            break
        offset = next_offset
    return moved, failed


def relocate_archived_points(hot: Any, scope_filter: Any = None) -> dict[str, int]:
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
    relocated, failed = _transfer_points(
        client,
        hot_name,
        archive_name,
        scroll_filter=_archived_filter(),
        require_archived=True,
        scan_error="Archive hot scan failed",
        item_error="Archive relocate failed for",
        delete_error="Archive hot delete failed",
        verify_error="archive copy verification failed",
        scope_filter=scope_filter,
    )
    stats["relocated"] += relocated
    stats["failed"] += failed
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
        points = _retrieve_points(
            client,
            archive_name,
            [memory_id],
            with_payload=False,
            with_vectors=False,
            check_exists=True,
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
        points = _retrieve_points(
            client,
            archive_name,
            ids,
            with_payload=False,
            with_vectors=False,
            check_exists=True,
        )
        found = [point.id for point in points]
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
        restored, failed = _transfer_points(
            client,
            archive_name,
            hot_name,
            skip_existing_destination=True,
            scan_error="Archive rollback scan failed",
            item_error="Archive rollback failed for",
            delete_error="Archive rollback delete failed",
            verify_error="rollback verification failed",
        )
        stats["restored"] += restored
        stats["failed"] += failed
    return stats


def archive_status(hot: Any, scope_filter: Any = None) -> dict[str, int]:
    hot_archived = 0
    archived_points = 0
    client, hot_name, archive_name = _hot_store(hot)
    from agent_gateway.core.scope import (
        current_scope_filter,
        legacy_unscoped_visible,
    )

    effective = scope_filter or current_scope_filter()
    scope_condition = None
    if effective is not None and not legacy_unscoped_visible():
        match = MatchAny(any=list(effective.readable_scope_ids))
        scope_condition = Filter(
            should=[
                FieldCondition(key="owner_scope_id", match=match),
                FieldCondition(key="visibility_scope_id", match=match),
                FieldCondition(key="scope_id", match=match),
            ]
        )
    if client and hot_name:
        hot_filter = _archived_filter()
        if scope_condition is not None:
            hot_filter = Filter(must=[_archived_filter(), scope_condition])
        try:
            result = client.count(
                collection_name=hot_name,
                count_filter=hot_filter,
                exact=True,
            )
            hot_archived = int(result.count)
        except Exception as e:
            logger.warning(f"Archive status hot count failed: {e}")
        if archive_name:
            try:
                if client.collection_exists(archive_name):
                    archived_points = int(
                        client.count(
                            collection_name=archive_name,
                            count_filter=scope_condition,
                            exact=True,
                        ).count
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
    context: TenantContext | None = None,
    scope_filter: Any = None,
) -> int:
    if not memory_ids or qdrant is None:
        return 0
    cold_collection = _layout(context).cold_collection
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
                collection_name=cold_collection,
                scroll_filter=selector,
                limit=1000,
                offset=offset,
                with_payload=require_all_sources,
                with_vectors=False,
            )
            points.extend(batch or [])
            if offset is None:
                break
        points = [
            point
            for point in points
            if _scope_visible(getattr(point, "payload", None) or {}, scope_filter)
        ]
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
                collection_name=cold_collection,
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


def _hot_scope_filter(scope_filter: Any, context: TenantContext | None, vs: Any) -> Any:
    if scope_filter is None:
        return vs._create_filter({"user_id": _user_id(context)})
    from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

    from agent_gateway.core.scope import legacy_unscoped_visible

    scopes = list(scope_filter.readable_scope_ids)
    should: list[Any] = [
        FieldCondition(key=key, match=MatchAny(any=scopes))
        for key in ("owner_scope_id", "visibility_scope_id", "scope_id")
    ]
    if legacy_unscoped_visible():
        should.append(
            FieldCondition(key="user_id", match=MatchValue(value=_user_id(context)))
        )
    return Filter(should=should)


def run_archive_sync_impl(
    hot_memory: Any,
    qdrant: Any,
    now: datetime | None = None,
    *,
    db_path: str | None = None,
    meta: dict[str, Any] | None = None,
    context: TenantContext | None = None,
    scope_filter: Any = None,
) -> tuple[int, int, int]:
    from agent_gateway.core.scope import current_scope_filter

    if scope_filter is None:
        scope_filter = current_scope_filter()
    now = now or datetime.now()
    now_iso = now.isoformat()
    tuning = _tuning(context)
    layout = _layout(context)
    cold_collection = layout.cold_collection
    cold_cutoff = (now - timedelta(days=tuning.archive_days)).isoformat()
    archived_hot, archived_count, decayed_count = 0, 0, 0
    archived_ids: list[str] = []
    hot_failed = 0
    hot_scanned = 0
    hot_pages = 0
    hot_truncated = False
    hot_remaining: int | None = None
    hot_offset = None
    hot_intents: dict[str, write_sync.WriteIntent] = {}
    sync: Any = None
    if hot_memory or qdrant:
        try:
            sync = write_sync.sync_store(context)
        except Exception as e:  # noqa: BLE001 - primary writes skip when outbox is down
            logger.warning(f"[projection] outbox unavailable for archive: {e}")
    if hot_memory:
        try:
            vs = hot_memory.vector_store
            qfilter = _hot_scope_filter(scope_filter, context, vs)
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
                    if not _scope_visible(payload, scope_filter):
                        continue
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
                    if sync is None:
                        hot_failed += 1
                        logger.warning(
                            f"Hot archive skipped, outbox unavailable: {point.id}"
                        )
                        continue
                    try:
                        intent = write_sync.begin(
                            context,
                            "hot",
                            str(point.id),
                            "archive",
                            payload={"node_id": str(point.id), **patch},
                            store=sync,
                        )
                    except Exception as e:  # noqa: BLE001 - intent failure rejects write
                        hot_failed += 1
                        logger.warning(f"Hot archive intent failed for {point.id}: {e}")
                        continue
                    try:
                        vs.client.set_payload(
                            collection_name=vs.collection_name,
                            payload=patch,
                            points=[point.id],
                        )
                        archived_hot += 1
                        archived_ids.append(str(point.id))
                        hot_intents[str(point.id)] = intent
                    except Exception as e:
                        write_sync.fail(intent, e)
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
            try:
                archive_kwargs: dict[str, Any] = {"db_path": db_path}
                if context is not None:
                    archive_kwargs["context"] = context
                memory_link.record_hot_status(
                    archived_ids, STATUS_ARCHIVED, **archive_kwargs
                )
            except Exception as e:  # noqa: BLE001 - keep outbox for retry
                logger.warning(f"[projection] archive projection deferred: {e}")
                for archived_id in archived_ids:
                    write_sync.fail(hot_intents[archived_id], e)
            else:
                for archived_id in archived_ids:
                    write_sync.ack(hot_intents[archived_id])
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
            stale_kwargs: dict[str, Any] = {
                "require_all_sources": True,
                "db_path": db_path,
                "context": context,
            }
            if scope_filter is not None:
                stale_kwargs["scope_filter"] = scope_filter
            _mark_cold_stale_for(archived_ids, qdrant, **stale_kwargs)
        if scope_filter is None:
            relocated = relocate_archived_points(hot_memory)
        else:
            relocated = relocate_archived_points(hot_memory, scope_filter=scope_filter)
        if meta is not None:
            meta["relocated"] = relocated["relocated"]
            meta["relocate_failed"] = relocated["failed"]
    archived_cold_points: list[str] = []
    cold_intents: dict[str, write_sync.WriteIntent] = {}
    if qdrant:
        try:
            scroll_limit, scroll_offset, cold_processed = 1000, None, 0
            while True:
                batch, scroll_offset = qdrant.scroll(
                    collection_name=cold_collection,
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
                    if not _scope_visible(payload, scope_filter):
                        continue
                    last_access = payload.get("last_accessed_at", "")
                    heat_score = payload.get("heat_score", tuning.default_heat_score)
                    stale_and_old = payload.get(COLD_STALE_FIELD) and (
                        not last_access or last_access < cold_cutoff
                    )
                    if not payload.get("archived") and (
                        (last_access and last_access < cold_cutoff) or stale_and_old
                    ):
                        if sync is None:
                            continue
                        try:
                            cold_intent = write_sync.begin(
                                context,
                                "cold",
                                str(point.id),
                                "archive",
                                payload={**payload, "archived": True},
                                store=sync,
                            )
                        except Exception as e:  # noqa: BLE001 - reject primary
                            logger.warning(
                                f"Cold archive intent failed for {point.id}: {e}"
                            )
                            cold_intent = None
                        if cold_intent is None:
                            continue
                        try:
                            qdrant.set_payload(
                                collection_name=cold_collection,
                                payload={"archived": True},
                                points=[point.id],
                            )
                            archived_count += 1
                            archived_cold_points.append(str(point.id))
                            cold_intents[str(point.id)] = cold_intent
                        except Exception as e:
                            write_sync.fail(cold_intent, e)
                    if last_access and not payload.get("archived"):
                        try:
                            last_dt = datetime.fromisoformat(last_access)
                            days_since = (now - last_dt).days
                            if days_since > 0:
                                new_heat = max(
                                    0.1,
                                    heat_score - tuning.heat_decay_per_day * days_since,
                                )
                                if abs(new_heat - heat_score) > 0.001:
                                    qdrant.set_payload(
                                        collection_name=cold_collection,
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
            cold_intent = cold_intents.get(point_id)
            try:
                node = memory_store.find_node_by_point_id(point_id, db_path=db_path)
                if node and node.get("node_id"):
                    node_id = str(node["node_id"])
                    memory_store.set_status(node_id, STATUS_ARCHIVED, db_path=db_path)
                    archived_nodes.append(node_id)
                    if cold_intent is not None:
                        record = memory_projection.project_status(
                            context,
                            "cold",
                            node_id,
                            STATUS_ARCHIVED,
                            generation=cold_intent.generation,
                        )
                        memory_projection.apply_record(context, record, db_path=db_path)
                        write_sync.ack(cold_intent)
            except Exception as e:
                logger.warning(f"Cold archive node status failed for {point_id}: {e}")
                if cold_intent is not None:
                    write_sync.fail(cold_intent, e)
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
    context: TenantContext | None = None,
) -> tuple[int, int, int]:
    await ensure_hot_memory()
    return await asyncio.to_thread(
        run_archive_sync_impl, hot_memory, qdrant, now, context=context
    )


async def archive_scheduler(
    get_state: Callable[[], tuple[Any, Any]],
    ensure_hot_memory: Callable[[], Awaitable[object]],
    context: TenantContext | None = None,
) -> None:
    interval = _tuning(context).archive_interval_hours * 3600
    if interval <= 0:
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
                run_archive_sync(
                    hot_memory, qdrant, ensure_hot_memory, context=context
                ),
                timeout=300,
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
