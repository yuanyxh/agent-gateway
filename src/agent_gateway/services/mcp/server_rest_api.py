"""REST endpoint handlers and cold-layer Qdrant helpers for the MCP server."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from starlette.requests import Request
from starlette.responses import JSONResponse

from agent_gateway.core.conventions import (
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
    error_envelope,
    success_envelope,
)
from agent_gateway.core.observability import Event, event_fields
from agent_gateway.core.embedder import (
    EMBEDDER_DIMS,
    EMBEDDER_MODEL,
    FASTEMBED_CACHE_DIR,
    describe_dim_mismatch,
    embed_doc,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.runtime_state import (
    get_hot_memory,
    get_qdrant,
    set_hot_memory,
    set_qdrant,
)
from agent_gateway.core.settings import (
    COLD_COLLECTION,
    COLD_SOURCE_MEMORY_IDS_FIELD,
    DEFAULT_HEAT_SCORE,
    DEFAULT_USER_ID,
    EPISODE_FIELD,
    ERR_BIT_VALUE_NOT_INT,
    ERR_HOT_LAYER_NOT_READY,
    ERR_MEMORY_IDS_EMPTY,
    ERR_VALUE_INVALID,
    MEM0_QDRANT_PATH,
    PROCESSED_MAX_BIT,
    QDRANT_PATH,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_HIDDEN,
    STATUS_SUPERSEDED,
    err_bit_out_of_range,
)
from agent_gateway.services.mcp.server_memory import (
    _cold_episode_id,
    contradiction_check_cold,
    ensure_hot_memory,
    set_memory_status,
    set_processed_bit,
    spawn_contradiction_check,
)
from agent_gateway.services.mcp.server_utils import int_arg
from agent_gateway.services.memory import anchor_summary_refresh, anchor_summary_store
from agent_gateway.services.memory import archive as memory_archive
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.memory import snapshot as memory_snapshot
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.memory.consolidate import run_daily, run_weekly
from agent_gateway.services.memory.dimensions import language_of
from agent_gateway.services.retrieval import rebuild
from agent_gateway.services.retrieval import trace as retrieval_trace

logger = setup_logging("server")

_RECENT_CORE_KEYS = {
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
_RECENT_PROMOTED_KEYS = (
    "user_id",
    "agent_id",
    "run_id",
    "actor_id",
    "role",
    "attributed_to",
    "expiration_date",
)


def _cleanup_qdrant_locks(roots: list[str] | None = None) -> list[dict[str, Any]]:
    """Archive a lock file only after proving no live owner holds its flock."""
    import portalocker

    targets = (
        list(roots)
        if roots is not None
        else [
            QDRANT_PATH,
            MEM0_QDRANT_PATH,
            os.path.expanduser("~/.mem0/migrations_qdrant"),
        ]
    )
    cleaned: list[dict[str, Any]] = []
    busy: list[str] = []
    for root_dir in targets:
        if not root_dir:
            continue
        lock = os.path.join(root_dir, ".lock")
        if not os.path.isfile(lock):
            continue
        handle = None
        try:
            handle = open(lock, "r+", encoding="utf-8", errors="replace")
            try:
                portalocker.lock(
                    handle,
                    portalocker.LockFlags.EXCLUSIVE
                    | portalocker.LockFlags.NON_BLOCKING,
                )
            except portalocker.exceptions.LockException:
                busy.append(lock)
                logger.error(f"Qdrant lock is held by a live owner; keeping {lock}")
                continue
            handle.seek(0)
            previous = handle.read(4096)
            stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            backup = f"{lock}.stale-{stamp}"
            os.replace(lock, backup)
            cleaned.append({"lock": lock, "backup": backup, "previous": previous})
            logger.info(f"Archived stale Qdrant lock {lock} -> {backup}")
        except OSError as e:
            logger.warning(f"Failed to inspect lock {lock}: {e}")
        finally:
            if handle is not None:
                try:
                    portalocker.unlock(handle)
                except Exception:
                    pass
                try:
                    handle.close()
                except OSError:
                    pass
    if busy:
        raise RuntimeError(
            "Qdrant lock held by a live process: " + ", ".join(sorted(busy))
        )
    return cleaned


def _collection_vector_size(client: QdrantClient, collection_name: str) -> int | None:
    """Read a collection's vector dims; returns None if unreadable (the caller treats it
    as "cannot determine" and skips validation).

    This project uses a single-vector config; the named-vector (dict) form is also
    supported — crashing on the startup path just to read one dims value costs far more
    than the few lines it takes to support it.
    """
    try:
        vectors = client.get_collection(collection_name).config.params.vectors
    except Exception as e:
        logger.warning(f"failed to read dimension of collection {collection_name}: {e}")
        return None
    size = getattr(vectors, "size", None)
    if isinstance(size, int):
        return size
    if isinstance(vectors, dict):
        for config in vectors.values():
            value = getattr(config, "size", None)
            if isinstance(value, int):
                return value
    return None


def _collection_present(client: QdrantClient, name: str) -> bool:
    checker = getattr(client, "collection_exists", None)
    if callable(checker):
        try:
            if bool(checker(name)):
                return True
        except Exception:
            pass
    try:
        if name in {c.name for c in client.get_collections().collections}:
            return True
    except Exception:
        pass
    try:
        aliases = getattr(client, "get_aliases", None)
        if callable(aliases):
            return name in {item.alias_name for item in aliases().aliases}
    except Exception:
        pass
    return False


def _prepare_cold_layer(client: QdrantClient) -> bool:
    if not _collection_present(client, COLD_COLLECTION):
        client.create_collection(
            collection_name=COLD_COLLECTION,
            vectors_config=VectorParams(size=EMBEDDER_DIMS, distance=Distance.COSINE),
        )
        logger.info(f"Cold layer collection '{COLD_COLLECTION}' created")
        return True
    advice = describe_dim_mismatch(
        _collection_vector_size(client, COLD_COLLECTION), EMBEDDER_DIMS
    )
    if advice:
        logger.error(advice)
        return False
    return True


def _parse_created_ts(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _normalize_scroll_point(point: Any) -> dict[str, Any]:
    if (
        isinstance(point, dict)
        and "payload" not in point
        and ("memory" in point or "created_at" in point)
    ):
        return dict(point)
    payload = getattr(point, "payload", None)
    if payload is None and isinstance(point, dict):
        payload = point.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    point_id = getattr(point, "id", None)
    if point_id is None and isinstance(point, dict):
        point_id = point.get("id")
    row = {
        "id": str(point_id or ""),
        "memory": payload.get("data", ""),
        "created_at": payload.get("created_at", ""),
    }
    for key in _RECENT_PROMOTED_KEYS:
        if key in payload:
            row[key] = payload[key]
    metadata = {k: v for k, v in payload.items() if k not in _RECENT_CORE_KEYS}
    if metadata:
        row["metadata"] = metadata
    return row


def _scroll_hot_rows(hot: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    store = getattr(hot, "vector_store", None)
    client = getattr(store, "client", None)
    collection = getattr(store, "collection_name", None)
    if (
        client is None
        or not collection
        or not callable(getattr(client, "scroll", None))
    ):
        data = hot.get_all(filters={"user_id": DEFAULT_USER_ID}, top_k=5000)
        if isinstance(data, dict):
            data = data.get("results", [])
        fallback_rows = list(data or [])
        return fallback_rows, {
            "mode": "get_all_fallback",
            "truncated": len(fallback_rows) >= 5000,
            "pages": 1,
        }
    scroll_filter = None
    create_filter = getattr(store, "_create_filter", None)
    if callable(create_filter):
        try:
            scroll_filter = create_filter({"user_id": DEFAULT_USER_ID})
        except Exception:
            scroll_filter = None
    rows: list[dict[str, Any]] = []
    offset = None
    seen_offsets: set[str] = set()
    pages = 0
    truncated = False
    while True:
        result = client.scroll(
            collection_name=collection,
            scroll_filter=scroll_filter,
            limit=1000,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        if isinstance(result, tuple) and len(result) == 2:
            points, next_offset = result
        else:
            points, next_offset = result, None
        pages += 1
        for point in points or []:
            rows.append(_normalize_scroll_point(point))
        if next_offset is None:
            break
        marker = str(next_offset)
        if marker in seen_offsets:
            truncated = True
            break
        seen_offsets.add(marker)
        offset = next_offset
    return rows, {"mode": "scroll", "truncated": truncated, "pages": pages}


def _recent_memories_payload(
    hot: Any, since_str: str = "", limit: int = 200, offset: int = 0
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    try:
        data, paging = _scroll_hot_rows(hot)
    except Exception as e:
        logger.warning(f"Recent memory scroll failed: {e}")
        data, paging = [], {"mode": "error", "truncated": False, "pages": 0}
    if since_str:
        try:
            since_dt = datetime.fromisoformat(since_str.replace("Z", "+00:00"))
            since_ts = since_dt.timestamp()
        except ValueError:
            since_ts = (datetime.now() - timedelta(days=3)).timestamp()
    else:
        since_ts = (datetime.now() - timedelta(days=3)).timestamp()
    invalid_created_at = 0
    stamped: list[tuple[float, dict[str, Any]]] = []
    for item in data:
        if not isinstance(item, dict):
            invalid_created_at += 1
            continue
        created_ts = _parse_created_ts(item.get("created_at"))
        if created_ts is None:
            invalid_created_at += 1
            logger.warning(
                "Recent memory %s has invalid created_at: %r",
                item.get("id"),
                item.get("created_at"),
            )
            continue
        if created_ts < since_ts:
            continue
        meta = item.get("metadata")
        meta = meta if isinstance(meta, dict) else {}
        status = meta.get("status") or item.get("status")
        if status in STATUS_HIDDEN:
            continue
        stamped.append((created_ts, item))
    stamped.sort(key=lambda pair: pair[0], reverse=True)
    total = len(stamped)
    window = [item for _, item in stamped[offset : offset + limit]]
    next_offset = offset + len(window)
    has_more = next_offset < total
    scan_truncated = bool(paging.get("truncated"))
    truncated = has_more or scan_truncated
    payload: dict[str, Any] = {
        "results": window,
        "count": len(window),
        "total": total,
        "offset": offset,
        "limit": limit,
        "truncated": truncated,
        "has_more": has_more,
        "truncated_by": (
            "scan"
            if scan_truncated and not has_more
            else ("has_more" if has_more else None)
        ),
        "invalid_created_at": invalid_created_at,
        "paging": paging,
    }
    if has_more:
        payload["next_offset"] = next_offset
        payload["next_cursor"] = str(next_offset)
        payload["remaining"] = total - next_offset
    return payload


async def api_memory_add_knowledge(request: Request) -> JSONResponse:
    body = await request.json()
    if not get_qdrant():
        return JSONResponse({"error": "Cold layer not initialized"}, status_code=500)
    content = body["content"]
    vec_array = embed_doc(str(content))
    if vec_array is None:
        return JSONResponse({"error": "Cold layer not initialized"}, status_code=500)
    vec = vec_array.tolist()
    source_file = str(body.get("source_file", ""))
    importance = max(1, min(10, int_arg(body, "importance", 5)))
    now_iso = datetime.now().isoformat()
    # Deterministic id: the same source and body overwrite the same point instead
    # of appending a new uuid4 copy on every sync.
    point_id = memory_store.cold_point_id(source_file, content)
    source_ids = body.get(COLD_SOURCE_MEMORY_IDS_FIELD, [])
    # A summary inherits whatever its sources agree on, so a recall filter
    # keeps working on the cold layer instead of only on freshly written rows.
    dimensions = memory_link.inherit_source_dimensions(source_ids)
    if not dimensions.get("project"):
        from agent_gateway.services.memory.project_infer import infer_project

        inferred = infer_project([source_file])
        if inferred:
            dimensions["project"] = inferred
    language = language_of(None, content)
    if language and not dimensions.get("language"):
        dimensions["language"] = language
    episode_id = _cold_episode_id(source_ids, body.get(EPISODE_FIELD, ""), vec)
    get_qdrant().upsert(
        collection_name=COLD_COLLECTION,
        points=[
            PointStruct(
                id=point_id,
                vector=vec,
                payload={
                    "content": content,
                    "source_file": source_file,
                    "created_at": body.get("created_at", ""),
                    "category": body.get("category", ""),
                    "type": "knowledge",
                    "heat_score": DEFAULT_HEAT_SCORE,
                    "last_accessed_at": now_iso,
                    "access_count": 0,
                    "archived": False,
                    "tags": body.get("tags", []),
                    "user_id": DEFAULT_USER_ID,
                    "confidence": body.get("confidence", 1.0),
                    COLD_SOURCE_MEMORY_IDS_FIELD: source_ids,
                    EPISODE_FIELD: episode_id,
                    **dimensions,
                },
            )
        ],
    )
    memory_link.record_cold_memory(
        point_id,
        content,
        source_file=source_file,
        source_memory_ids=source_ids,
        episode_id=episode_id,
        dimensions=dimensions,
        created_at=str(body.get("created_at") or "") or now_iso,
        importance=importance,
        importance_source=(
            "scored" if body.get("importance_source") == "scored" else "default"
        ),
    )
    spawn_contradiction_check(contradiction_check_cold(content, point_id))
    return JSONResponse({"success": True, "layer": "cold"})


async def api_memories_recent(request: Request) -> JSONResponse:
    if not await ensure_hot_memory():
        return JSONResponse({"error": ERR_HOT_LAYER_NOT_READY}, status_code=503)
    since_str = request.query_params.get("since", "")
    try:
        limit = int(request.query_params.get("limit", 200))
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, 1000))
    try:
        offset = max(0, int(request.query_params.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        payload = await asyncio.to_thread(
            _recent_memories_payload,
            get_hot_memory(),
            since_str,
            limit,
            offset,
        )
        return JSONResponse(payload)
    except Exception as e:
        logger.warning(f"Recent memories endpoint failed: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


async def api_memories_processed(request: Request) -> JSONResponse:
    """Batch set/reset memory processed bits (bit0=summarized), idempotent; used by summarize write-back and test restoration."""
    if not await ensure_hot_memory():
        return JSONResponse({"error": ERR_HOT_LAYER_NOT_READY}, status_code=503)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    memory_ids = body.get("memory_ids", [])
    try:
        bit = int(body.get("bit", 0))
        value = int(body.get("value", 1))
    except (TypeError, ValueError):
        return JSONResponse({"error": ERR_BIT_VALUE_NOT_INT}, status_code=400)
    if not memory_ids:
        return JSONResponse({"error": ERR_MEMORY_IDS_EMPTY}, status_code=400)
    if not (0 <= bit <= PROCESSED_MAX_BIT):
        return JSONResponse({"error": err_bit_out_of_range()}, status_code=400)
    if value not in (0, 1):
        return JSONResponse({"error": ERR_VALUE_INVALID}, status_code=400)
    updated = 0
    failed_ids = []
    for mid in memory_ids:
        try:
            if await asyncio.to_thread(set_processed_bit, mid, bit, value):
                updated += 1
            else:
                failed_ids.append(mid)
        except Exception:
            failed_ids.append(mid)
    return JSONResponse(
        {
            "success": not failed_ids,
            "bit": bit,
            "value": value,
            "updated": updated,
            "failed": len(failed_ids),
            "failed_ids": failed_ids,
        }
    )


async def api_memories_status(request: Request) -> JSONResponse:
    """Set memory lifecycle status (active/superseded/deleted); maintenance entry point."""
    if not await ensure_hot_memory():
        return JSONResponse({"error": ERR_HOT_LAYER_NOT_READY}, status_code=503)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    memory_ids = body.get("memory_ids", [])
    status = body.get("status", "")
    if not memory_ids:
        return JSONResponse({"error": ERR_MEMORY_IDS_EMPTY}, status_code=400)
    if status not in (
        STATUS_ACTIVE,
        STATUS_SUPERSEDED,
        STATUS_ARCHIVED,
        STATUS_DELETED,
    ):
        return JSONResponse(
            {"error": "status must be active, superseded, archived or deleted"},
            status_code=400,
        )
    try:
        result = await asyncio.to_thread(
            set_memory_status,
            memory_ids,
            status,
            body.get("superseded_by", ""),
        )
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


async def api_memories_archive(request: Request) -> JSONResponse:
    """Inspect or trigger physical relocation of archived hot points."""
    if request.method == "GET":
        if get_hot_memory() is None:
            await ensure_hot_memory()
        result = await asyncio.to_thread(
            memory_archive.archive_status, get_hot_memory()
        )
        return JSONResponse(result)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    action = str(body.get("action") or "").strip()
    if action not in ("run", "rollback"):
        return JSONResponse(
            {"error": "action must be run or rollback"},
            status_code=400,
        )
    if not await ensure_hot_memory():
        return JSONResponse({"error": ERR_HOT_LAYER_NOT_READY}, status_code=503)
    hot = get_hot_memory()
    if action == "rollback":
        result = await asyncio.to_thread(memory_archive.rollback_relocated, hot)
        status = await asyncio.to_thread(memory_archive.archive_status, hot)
        code = 200 if result.get("failed", 0) == 0 else 500
        return JSONResponse({"action": action, **result, **status}, status_code=code)
    archived_hot, cold_archived, cold_decayed = await asyncio.to_thread(
        memory_archive.run_archive_sync_impl, hot, get_qdrant()
    )
    status = await asyncio.to_thread(memory_archive.archive_status, hot)
    return JSONResponse(
        {
            "action": action,
            "archived_hot": archived_hot,
            "cold_archived": cold_archived,
            "cold_decayed": cold_decayed,
            **status,
        }
    )


async def api_consolidation_run(request: Request) -> JSONResponse:
    """Maintenance entry: run one consolidation job with an explicit clock."""
    body: Any = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - an empty body is the common case
        pass
    job = str(body.get("job") or "daily")
    now_text = str(body.get("now") or "").strip()
    now = datetime.fromisoformat(now_text) if now_text else datetime.now()
    dry_run = bool(body.get("dry_run", False))
    logger.info(
        f"[consolidate] manual run requested: job={job} "
        f"now={now.isoformat()} dry_run={dry_run}"
    )
    await ensure_hot_memory()
    result = await (
        run_weekly(now=now, dry_run=dry_run) if job == "weekly" else run_daily(now=now)
    )
    logger.info(f"[consolidate] manual run done: job={job} result={result}")
    return JSONResponse({**result, "job": job, "now": now.isoformat()})


async def api_retrieval_rebuild(request: Request) -> JSONResponse:
    body = await request.json()
    target = str(body.get("target") or "all")
    model_id = str(body.get("model") or EMBEDDER_MODEL)
    hot = get_hot_memory()
    started = rebuild.start(
        target,
        model_id,
        get_qdrant(),
        hot.vector_store if hot is not None else None,
        QDRANT_PATH,
        FASTEMBED_CACHE_DIR,
    )
    return JSONResponse({"started": started, "status": rebuild.status()})


async def api_retrieval_rebuild_status(request: Request) -> JSONResponse:
    return JSONResponse(rebuild.status())


async def api_retrieval_stats(request: Request) -> JSONResponse:
    limit = int(request.query_params.get("limit", "50"))
    return JSONResponse(
        {
            "stats": retrieval_trace.stats(),
            "recent": retrieval_trace.public_recent(limit),
        }
    )


async def api_retrieval_calibrate(request: Request) -> JSONResponse:
    """Measure this model's floors from the store; writes the override file."""
    from agent_gateway.core.embedder import EMBEDDER_SPEC
    from agent_gateway.services.retrieval import autocalibrate

    body: Any = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - an empty body is the common case
        pass
    tag = str(body.get("tag") or EMBEDDER_SPEC.tag)
    await ensure_hot_memory()
    if body.get("write", True):
        result = await asyncio.to_thread(autocalibrate.run, tag)
    else:
        measured = await asyncio.to_thread(autocalibrate.measure)
        result = {"tag": tag, "written": None, **measured}
    return JSONResponse(result)


async def api_retrieval_diagnose(request: Request) -> JSONResponse:
    """Probe each hot-layer search stage to locate an empty-result cause."""
    from agent_gateway.core import embedder as server_embed

    body = await request.json()
    query = str(body.get("query") or "")
    hot = get_hot_memory()
    out: dict[str, Any] = {"query": query, "hot_ready": hot is not None}
    if hot is None:
        return JSONResponse(out)
    store = hot.vector_store
    out["collection"] = getattr(store, "collection_name", "")
    try:
        info = store.client.get_collection(store.collection_name)
        out["points"] = int(info.points_count or 0)
    except Exception as e:
        out["collection_error"] = f"{type(e).__name__}: {e}"
    vec = server_embed.embed_query(query)
    out["embed_len"] = None if vec is None else len(vec)
    if vec is not None:
        try:
            raw = store.search(
                query,
                vec.tolist() if hasattr(vec, "tolist") else vec,
                top_k=10,
                filters={"user_id": DEFAULT_USER_ID},
            )
            out["store_search"] = {
                "hits": len(raw),
                "scores": [round(float(h.score), 4) for h in raw[:5]],
                "scores_truncated": len(raw) > 5,
            }
        except Exception as e:
            out["store_search"] = f"{type(e).__name__}: {e}"
        try:
            kw = store.keyword_search(
                query, top_k=10, filters={"user_id": DEFAULT_USER_ID}
            )
            out["keyword"] = {
                "enabled": kw is not None,
                "hits": 0 if kw is None else len(kw),
            }
        except Exception as e:
            out["keyword"] = f"{type(e).__name__}: {e}"
    try:
        res = hot.search(
            query,
            filters={"user_id": DEFAULT_USER_ID},
            top_k=10,
            threshold=0.0,
            explain=True,
        )
        rows = (res or {}).get("results") or []
        out["mem0_search"] = len(rows)
        # Hybrid score and semantic score diverge once BM25 is active; showing
        # both is what separates "no hit" from "hit filtered by the wrong one".
        out["rows"] = [
            {
                "score": round(float(r.get("score") or 0), 4),
                "semantic": round(
                    float((r.get("score_details") or {}).get("semantic_score") or 0),
                    4,
                ),
                "archived": (r.get("metadata") or {}).get("archived"),
                "status": (r.get("metadata") or {}).get("status"),
            }
            for r in rows[:5]
        ]
        out["rows_truncated"] = len(rows) > 5
    except Exception as e:
        out["mem0_search"] = f"{type(e).__name__}: {e}"
    try:
        from agent_gateway.services.retrieval.gate.thresholds import (
            floors_for,
            override_path,
        )

        out["floors_path"] = str(override_path())
        out["floors"] = floors_for(server_embed.EMBEDDER_SPEC.tag)
    except Exception as e:
        out["floors"] = f"{type(e).__name__}: {e}"
    return JSONResponse(out)


async def api_memory_schedules(request: Request) -> JSONResponse:
    """Read-only archive/consolidation/replay scheduler status."""
    return JSONResponse(
        success_envelope(
            schedules=schedule_status.snapshot(),
            conventions={
                "file": "conventions.json",
                "trace_header": TRACE_ID_HEADER,
                "trace_id_pattern": TRACE_ID_PATTERN,
                "time_format": "UTC RFC3339 milliseconds",
                "status_field": "status",
                "status_values": list(schedule_status.STATUS_VALUES),
                "log_event": Event.SCHEDULE_RUN.value,
                "log_fields": list(event_fields("schedule_run")),
            },
        )
    )


async def api_memory_anchor_summaries(request: Request) -> JSONResponse:
    """Read-only anchor summary refresh queue and cache status."""
    runtime = anchor_summary_refresh.current_refresh_runtime()
    if runtime is None:
        status = anchor_summary_refresh.AnchorSummaryRefreshRuntime().status()
    else:
        status = runtime.status()
    db_stats = await asyncio.to_thread(anchor_summary_store.db_summary_stats)
    return JSONResponse(
        success_envelope(
            queue=status["queue"],
            inflight=status["inflight"],
            db=db_stats,
        )
    )


async def api_memory_snapshot_export(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail="invalid JSON body"),
            status_code=400,
        )
    if not isinstance(body, dict):
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail="body must be object"),
            status_code=400,
        )
    target_dir = body.get("target_dir")
    if not isinstance(target_dir, str) or not target_dir.strip():
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail="target_dir is required"),
            status_code=400,
        )
    await ensure_hot_memory()
    hot = get_hot_memory()
    hot_client = getattr(getattr(hot, "vector_store", None), "client", None)
    try:
        manifest = await asyncio.to_thread(
            memory_snapshot.export_snapshot,
            target_dir.strip(),
            cold_path=QDRANT_PATH,
            hot_path=MEM0_QDRANT_PATH,
            cold_client=get_qdrant(),
            hot_client=hot_client,
            batch_size=body.get("batch_size", memory_snapshot.DEFAULT_BATCH_SIZE),
            max_points=body.get("max_points"),
            time_budget_seconds=body.get("time_budget_seconds"),
        )
    except memory_snapshot.SnapshotError as exc:
        return JSONResponse(
            error_envelope(exc.code, detail=exc.detail),
            status_code=exc.http_status,
        )
    except Exception as exc:
        logger.warning(f"snapshot export failed: {exc}")
        return JSONResponse(
            error_envelope(ERROR_INTERNAL, detail=str(exc)),
            status_code=500,
        )
    return JSONResponse({"ok": True, **manifest})


def _release_qdrant_clients() -> None:
    hot = get_hot_memory()
    if hot is not None:
        client = getattr(getattr(hot, "vector_store", None), "client", None)
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    set_hot_memory(None)
    cold = get_qdrant()
    close = getattr(cold, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
    set_qdrant(None)
    try:
        from agent_gateway.services.memory import hot as hot_module

        hot_module._hot_last_init_attempt = 0.0
        hot_module._hot_runtime_failures = 0
    except Exception:
        pass


def _reopen_cold_qdrant() -> None:
    try:
        _cleanup_qdrant_locks([QDRANT_PATH])
        client = QdrantClient(path=QDRANT_PATH, force_disable_check_same_thread=True)
        if not _prepare_cold_layer(client):
            client.close()
            set_qdrant(None)
            return
        set_qdrant(client)
    except Exception as exc:
        logger.error(f"Cold layer reopen failed after restore: {exc}")
        set_qdrant(None)


async def api_memory_snapshot_restore(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail="invalid JSON body"),
            status_code=400,
        )
    if not isinstance(body, dict):
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail="body must be object"),
            status_code=400,
        )
    source_dir = body.get("source_dir")
    if not isinstance(source_dir, str) or not source_dir.strip():
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail="source_dir is required"),
            status_code=400,
        )
    source_dir = source_dir.strip()
    try:
        await asyncio.to_thread(memory_snapshot.validate_snapshot, source_dir)
    except memory_snapshot.SnapshotError as exc:
        return JSONResponse(
            error_envelope(exc.code, detail=exc.detail),
            status_code=exc.http_status,
        )
    _release_qdrant_clients()
    try:
        result = await asyncio.to_thread(
            memory_snapshot.restore_snapshot,
            source_dir,
            cold_path=QDRANT_PATH,
            hot_path=MEM0_QDRANT_PATH,
        )
    except memory_snapshot.SnapshotError as exc:
        _reopen_cold_qdrant()
        return JSONResponse(
            error_envelope(exc.code, detail=exc.detail),
            status_code=exc.http_status,
        )
    except Exception as exc:
        _reopen_cold_qdrant()
        logger.warning(f"snapshot restore failed: {exc}")
        return JSONResponse(
            error_envelope(ERROR_INTERNAL, detail=str(exc)),
            status_code=500,
        )
    _reopen_cold_qdrant()
    return JSONResponse({"ok": True, **result})


def build_rest_endpoints() -> dict[str, Callable[..., Any]]:
    return {
        "/api/memory/add_knowledge": api_memory_add_knowledge,
        "/api/memories/recent": api_memories_recent,
        "/api/memories/processed": api_memories_processed,
        "/api/memories/status": api_memories_status,
        "/api/memories/archive": api_memories_archive,
        "/api/memory/schedules": api_memory_schedules,
        "/api/memory/anchor-summaries": api_memory_anchor_summaries,
        "/api/memory/snapshot/export": api_memory_snapshot_export,
        "/api/memory/snapshot/restore": api_memory_snapshot_restore,
        "/api/consolidation/run": api_consolidation_run,
        "/api/retrieval/stats": api_retrieval_stats,
        "/api/retrieval/rebuild": api_retrieval_rebuild,
        "/api/retrieval/rebuild/status": api_retrieval_rebuild_status,
        "/api/retrieval/diagnose": api_retrieval_diagnose,
        "/api/retrieval/calibrate": api_retrieval_calibrate,
    }
