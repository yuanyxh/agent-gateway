"""Memory tool handlers; operational memory logic lives in services.memory.hot.

Contains the mem0 hot-layer lifecycle, the cold-layer search, heat/contradiction
bookkeeping, and the memory tool handlers. server.py keeps the entry point,
project/websearch tools, and the HTTP endpoints; the few functions it still
calls are exported without the leading underscore.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

from mcp.types import TextContent

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.scope import (
    SCOPE_FIELD,
    metadata_visible,
    scope_filter_for_context,
)
from agent_gateway.core.settings import (
    COLD_STALE_FIELD,
    ERR_HOT_LAYER_NOT_READY,
    ERR_MEMORY_IDS_EMPTY,
    ERR_VALUE_INVALID,
    PROCESSED_MAX_BIT,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    MemoryTuning,
    StorageLayout,
    err_bit_out_of_range,
)
from agent_gateway.core.tenant import require_tenant_context
from agent_gateway.core.runtime_state import (
    get_qdrant,
)
from agent_gateway.services.mcp.server_utils import dumps
from agent_gateway.services.mcp.server_utils import register as _register
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import projection as memory_projection
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.memory import write_sync
from agent_gateway.services.retrieval.arms.recall import (  # noqa: F401
    dense_vector as _dense_vector,
    dot as _dot,
    project_hot_result as _project_hot_result,
)

from agent_gateway.services.memory.hot import (  # noqa: F401
    _patch_mem0_fastembed,
    _MERGE_TASKS as _hot_MERGE_TASKS,
    _hot_runtime_failures,
    _hot_last_init_attempts as _hot_last_init_attempt,
    _hot_retry_delay,
    _init_hot_memory,
    _hot_ensure_locks as _ensure_hot_lock,
    ensure_hot_memory as ensure_hot_memory,
    _note_needles,
    _new_episode_id,
    _episode_size,
    _inherit_episode_id,
    _cold_episode_id as _cold_episode_id,
    _importance,
    _level,
    _dimensions_of,
    _build_metadata,
    _memory_status,
    _active_similar,
    _update_metadata,
    _touch_hot_access,
    _mark_superseded,
    _mark_cold_stale,
    _embed_text,
    _content_warning,
    _write_memory,
    _entity_resolution_maps,
    _persist_semantics,
    _extract_semantics,
    _cold_node_id,
    _check_contradiction,
    _mark_hot_disputed,
    set_processed_bit as set_processed_bit,
    set_memory_status as set_memory_status,
    _memory_created_at,
    _supersede_older,
    _MAX_CONTRADICTION_TASKS,
    _contradiction_band,
    _contradiction_check_hot,
    _contradiction_queue,
    _contradiction_workers,
    _contradiction_worker,
    spawn_contradiction_check as spawn_contradiction_check,
    contradiction_check_cold as contradiction_check_cold,
)

logger = setup_logging("server")
_MERGE_TASKS = _hot_MERGE_TASKS


def _hot_not_ready_response() -> list[TextContent]:
    cooldown = MemoryTuning.from_config(
        require_tenant_context()
    ).hot_init_runtime_cooldown
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "error": ERR_HOT_LAYER_NOT_READY,
                    "retry_after_seconds": cooldown,
                }
            ),
        )
    ]


@_register("remember")
async def _handle_remember(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    now_iso = datetime.now().isoformat()
    result = _write_memory(arguments, now_iso)
    if result.get("memory_id") and not result.get("deduped"):
        spawn_contradiction_check(
            _contradiction_check_hot(
                _embed_text(arguments),
                result["memory_id"],
                str(arguments.get("content") or ""),
            )
        )
    return [TextContent(type="text", text=dumps(result))]


@_register("remember_batch")
async def _handle_remember_batch(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    memories = arguments.get("memories", [])
    if not memories:
        return [
            TextContent(type="text", text=dumps({"error": "memories array is empty"}))
        ]
    results = []
    now_iso = datetime.now().isoformat()
    batch_defaults = {
        key: str(arguments.get(key) or "").strip()
        for key in (
            "episode_id",
            "project",
            "subsystem",
            "task",
            "task_type",
            "ticket",
            "language",
            "interaction",
            "session_id",
            "role",
        )
    }
    batch_defaults = {key: value for key, value in batch_defaults.items() if value}
    for mem in memories:
        item = mem
        for key, value in batch_defaults.items():
            if not str(mem.get(key) or "").strip():
                item = {**item, key: value}
        try:
            item_result = _write_memory(item, now_iso)
        except Exception as e:
            item_result = {"success": False, "error": str(e)}
        results.append(item_result)
        if item_result.get("memory_id") and not item_result.get("deduped"):
            spawn_contradiction_check(
                _contradiction_check_hot(
                    _embed_text(item),
                    item_result["memory_id"],
                    str(item.get("content") or ""),
                )
            )
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "results": results,
                    "total": len(results),
                    "succeeded": sum(1 for r in results if r.get("success")),
                    "failed": sum(1 for r in results if not r.get("success")),
                }
            ),
        )
    ]


@_register("forget")
async def _handle_forget(arguments: dict[str, Any]) -> list[TextContent]:
    memory_id = str(arguments.get("memory_id") or "")
    point_id = str(arguments.get("point_id") or "")
    layer = str(arguments.get("layer") or "hot")
    result: dict[str, Any] = {"success": True, "layer": layer, "errors": []}
    if layer not in ("hot", "cold", "all"):
        result["success"] = False
        result["errors"].append("layer must be hot, cold or all")
        return [TextContent(type="text", text=dumps(result))]
    if layer in ("hot", "all"):
        if not memory_id:
            result["errors"].append("memory_id is required for hot forget")
            result["hot"] = {"success": False, "error": "memory_id is required"}
            result["success"] = False
        elif not await ensure_hot_memory():
            result["errors"].append(ERR_HOT_LAYER_NOT_READY)
            result["hot"] = {"success": False, "error": ERR_HOT_LAYER_NOT_READY}
            result["success"] = False
        else:
            try:
                status_result = await asyncio.to_thread(
                    set_memory_status, [memory_id], STATUS_DELETED
                )
                hot_ok = int(status_result.get("updated") or 0) > 0
                result["hot"] = {"success": hot_ok, **status_result}
                if not hot_ok:
                    result["errors"].append(f"hot forget failed: {memory_id}")
                    result["success"] = False
            except Exception as e:  # noqa: BLE001 - report the real failure
                logger.warning(f"Hot forget failed for {memory_id}: {e}")
                result["hot"] = {"success": False, "error": str(e)}
                result["errors"].append(f"hot forget failed: {e}")
                result["success"] = False
    if layer in ("cold", "all"):
        if not point_id:
            result["errors"].append("point_id is required for cold forget")
            result["cold"] = {"success": False, "error": "point_id is required"}
            result["success"] = False
        elif get_qdrant() is None:
            result["errors"].append("cold layer not initialized")
            result["cold"] = {"success": False, "error": "cold layer not initialized"}
            result["success"] = False
        else:
            try:
                ctx = require_tenant_context()
                layout = StorageLayout.from_config(ctx)
                from agent_gateway.core.scope import current_scope_filter

                filt = current_scope_filter() or scope_filter_for_context(ctx)
                points = await asyncio.to_thread(
                    get_qdrant().retrieve,
                    collection_name=layout.cold_collection,
                    ids=[point_id],
                    with_payload=True,
                )
                if isinstance(points, (list, tuple)) and points:
                    payload = dict(points[0].payload or {})
                    scope_id = str(
                        payload.get(SCOPE_FIELD) or payload.get("scope_id") or ""
                    )
                    nested = payload.get("metadata")
                    visible = (
                        metadata_visible(
                            {**nested, **payload}
                            if isinstance(nested, dict)
                            else payload,
                            filt,
                        )
                        if scope_id
                        else str(payload.get("user_id") or "") == ctx.user_id
                    )
                    if not visible:
                        from agent_gateway.core.conventions import (
                            format_utc_timestamp,
                        )

                        logger.warning(
                            json.dumps(
                                {
                                    "ts": format_utc_timestamp(),
                                    "msg": str(Event.CROSS_SCOPE_DENIED),
                                    "event": str(Event.CROSS_SCOPE_DENIED),
                                    "reason": "forget_cold",
                                    "tenant_id": ctx.tenant_id,
                                    "scope_id": filt.active_scope_id,
                                },
                                ensure_ascii=False,
                            )
                        )
                        result["cold"] = {
                            "success": False,
                            "point_id": point_id,
                            "error": "not_found",
                        }
                        result["success"] = False
                        return [TextContent(type="text", text=dumps(result))]
                intent = await asyncio.to_thread(
                    write_sync.begin,
                    ctx,
                    "cold",
                    point_id,
                    "forget",
                    payload={"point_id": point_id, "archived": True},
                )
                try:
                    get_qdrant().set_payload(
                        collection_name=layout.cold_collection,
                        payload={"archived": True, COLD_STALE_FIELD: True},
                        points=[point_id],
                    )
                except Exception as e:
                    write_sync.fail(intent, e)
                    raise
                node = await asyncio.to_thread(
                    memory_store.find_node_by_point_id,
                    point_id,
                    scope_filter=filt,
                )
                node_updated = False
                if node is not None:
                    node_updated = await asyncio.to_thread(
                        memory_store.set_status, node["node_id"], STATUS_ARCHIVED
                    )
                    try:
                        record = memory_projection.project_status(
                            ctx,
                            "cold",
                            str(node["node_id"]),
                            STATUS_ARCHIVED,
                            generation=intent.generation,
                        )
                        applied = await asyncio.to_thread(
                            memory_projection.apply_record, ctx, record
                        )
                        if applied:
                            write_sync.ack(intent)
                    except Exception as e:  # noqa: BLE001 - outbox retries projection
                        write_sync.fail(intent, e)
                    try:
                        await asyncio.to_thread(
                            memory_entities.reconcile_superseded_memories,
                            [node["node_id"]],
                            reason=STATUS_ARCHIVED,
                        )
                    except Exception as e:  # noqa: BLE001 - side index is best effort
                        logger.warning(f"Cold forget reconcile failed: {e}")
                        await asyncio.to_thread(
                            memory_entities.record_pending_reconcile,
                            [node["node_id"]],
                            reason=STATUS_ARCHIVED,
                        )
                result["cold"] = {
                    "success": True,
                    "point_id": point_id,
                    "node_id": node["node_id"] if node else "",
                    "node_updated": node_updated,
                }
            except Exception as e:  # noqa: BLE001 - report the real failure
                logger.warning(f"Cold forget failed for {point_id}: {e}")
                result["cold"] = {"success": False, "error": str(e)}
                result["errors"].append(f"cold forget failed: {e}")
                result["success"] = False
    return [TextContent(type="text", text=dumps(result))]


@_register("set_memory_processed")
async def _handle_set_memory_processed(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    memory_ids = arguments.get("memory_ids", [])
    bit = int(arguments.get("bit", 0))
    value = int(arguments.get("value", 1))
    if not memory_ids:
        return [TextContent(type="text", text=dumps({"error": ERR_MEMORY_IDS_EMPTY}))]
    if not (0 <= bit <= PROCESSED_MAX_BIT):
        return [
            TextContent(
                type="text",
                text=dumps({"error": err_bit_out_of_range()}),
            )
        ]
    if value not in (0, 1):
        return [
            TextContent(
                type="text",
                text=dumps({"error": ERR_VALUE_INVALID}),
            )
        ]
    results: list[dict[str, Any]] = []
    for mid in memory_ids:
        try:
            ok = await asyncio.to_thread(set_processed_bit, mid, bit, value)
            results.append({"memory_id": mid, "success": ok})
        except Exception as e:
            results.append({"memory_id": mid, "success": False, "error": str(e)})
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "results": results,
                    "updated": sum(1 for r in results if r.get("success")),
                    "failed": sum(1 for r in results if not r.get("success")),
                }
            ),
        )
    ]
