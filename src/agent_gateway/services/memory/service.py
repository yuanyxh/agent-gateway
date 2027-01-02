"""Tenant memory domain API served by the memory worker and tests."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from agent_gateway.core import config
from agent_gateway.services.memory.backup import cleanup_retention_days
from agent_gateway.core.conventions import (
    ERROR_ANCHOR_NOT_FOUND,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    HEALTH_STATUS_OK,
    MCP_SERVICE_NAME,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
    error_envelope,
    success_envelope,
)
from agent_gateway.core.embedder import embed_doc, embed_query
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.platform import path_within
from agent_gateway.core.memory_lifecycle import visible_to
from agent_gateway.core.observability import Event, event_fields
from agent_gateway.core.scope import (
    SCOPE_FIELD,
    bind_scope_filter,
    metadata_visible,
    scope_filter_for_context,
)
from agent_gateway.core.settings import (
    COLD_SOURCE_MEMORY_IDS_FIELD,
    COLD_STALE_FIELD,
    EPISODE_FIELD,
    ERR_BIT_VALUE_NOT_INT,
    ERR_HOT_LAYER_NOT_READY,
    ERR_MEMORY_IDS_EMPTY,
    ERR_VALUE_INVALID,
    PROCESSED_MAX_BIT,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_HIDDEN,
    STATUS_SUPERSEDED,
    MemoryTuning,
    StorageLayout,
    err_bit_out_of_range,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import (
    anchor_recall as memory_anchor_recall,
    anchor_rejudge,
    anchor_summary_refresh,
    anchor_summary_store,
    anchors as memory_anchors,
    archive as memory_archive,
    consolidate,
    entities as memory_entities,
    graph,
    graph_index,
    link as memory_link,
    network,
    projection as memory_projection,
    schedule_status,
    snapshot as memory_snapshot,
    strength as memory_strength,
    write_sync,
)
from agent_gateway.services.storage.backend_ports import (
    memory_store_port as memory_store,
)
from agent_gateway.services.memory.dimensions import (
    GROUPING_DIMENSIONS,
    LANGUAGE_TYPES,
    MEMORY_ROLES,
    MEMORY_TASK_TYPES,
    dimension_text,
    enum_value,
    language_of,
)
from agent_gateway.services.memory.hot import (
    _cold_episode_id,
    _contradiction_check_hot,
    _embed_text,
    _memory_status,
    _touch_hot_access,
    _write_memory,
    ensure_hot_memory,
    set_memory_status,
    set_processed_bit,
    spawn_contradiction_check,
)
from agent_gateway.services.memory.runtime import MemoryRuntime
from agent_gateway.services.quality import service as quality_service
from agent_gateway.services.retrieval import autocalibrate, rebuild
from agent_gateway.services.retrieval import trace as retrieval_trace
from agent_gateway.services.retrieval.arms.lexical import LexicalMemoryArm
from agent_gateway.services.retrieval.arms.recall import (
    ColdMemoryArm,
    HotMemoryArm,
    expand_episodes,
    project_hot_result,
)
from agent_gateway.services.retrieval.arms.wiki import WikiArm
from agent_gateway.services.retrieval.arms.semantic import SemanticArm
from agent_gateway.services.retrieval.fusion.score import SignalWeightedFusion
from agent_gateway.services.retrieval.gate.relevance import LayerPresenceGate
from agent_gateway.services.retrieval.gate.thresholds import floors_for
from agent_gateway.services.retrieval.pipeline import Pipeline, Stage
from agent_gateway.services.retrieval.rerank import get_reranker
from agent_gateway.services.retrieval.text.analyzer import detect_language
from agent_gateway.services.retrieval.types import Query
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.backend_ports import (
    BackendMemoryStore,
    BackendSchedulerLease,
    BackendVectorIndex,
)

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


@dataclass
class ServiceResponse:
    status_code: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


def _int_arg(arguments: dict[str, Any], key: str, default: int) -> int:
    try:
        return int(arguments.get(key, default))
    except (TypeError, ValueError):
        return default


def _dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False)


def _parse_created_ts(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class MemoryService:
    """Domain operations bound to one tenant runtime; no protocol dependencies."""

    def __init__(
        self,
        context: TenantContext,
        runtime: MemoryRuntime,
        refresh_runtime: anchor_summary_refresh.AnchorSummaryRefreshRuntime
        | None = None,
    ) -> None:
        self._base_context = context
        self.runtime = runtime
        self.refresh_runtime = refresh_runtime
        self._client_lock = asyncio.Lock()

    @property
    def context(self) -> TenantContext:
        from agent_gateway.core.tenant import current_tenant_context

        bound = current_tenant_context()
        if bound is not None and bound.root == self._base_context.root:
            return bound
        return self._base_context

    @context.setter
    def context(self, value: TenantContext) -> None:
        self._base_context = value

    def _scope_filter(self) -> Any:
        from agent_gateway.core.scope import (
            current_scope_filter,
        )

        bound = current_scope_filter()
        if bound is not None:
            return bound
        return scope_filter_for_context(self.context)

    def _scoped_node(self, node_id: str) -> dict[str, Any] | None:
        filt = self._scope_filter()
        node: dict[str, Any] | None = memory_store.get_node(node_id, scope_filter=filt)
        if node is None:
            node = memory_store.find_node_by_point_id(node_id, scope_filter=filt)
        return node

    def _scope_denied(self, node_id: str, action: str) -> None:
        from agent_gateway.core.conventions import format_utc_timestamp

        logger.warning(
            json.dumps(
                {
                    "ts": format_utc_timestamp(),
                    "msg": str(Event.CROSS_SCOPE_DENIED),
                    "event": str(Event.CROSS_SCOPE_DENIED),
                    "reason": action,
                    "tenant_id": self.context.tenant_id,
                    "scope_id": self._scope_filter().active_scope_id,
                },
                ensure_ascii=False,
            )
        )

    @property
    def layout(self) -> StorageLayout:
        return self.runtime.layout

    def _cold_client(self) -> Any:
        port = cast(
            BackendVectorIndex,
            create_local_storage(self.context).get("VectorIndex"),
        )
        return port.backend_client(self.runtime)

    @asynccontextmanager
    async def active(self) -> AsyncIterator[MemoryService]:
        with self.runtime.activate():
            if self.refresh_runtime is not None:
                with anchor_summary_refresh.bind_refresh_runtime(self.refresh_runtime):
                    yield self
            else:
                yield self

    def _hot_not_ready(self) -> dict[str, Any]:
        cooldown = MemoryTuning.from_config(self.context).hot_init_runtime_cooldown
        return {
            "error": ERR_HOT_LAYER_NOT_READY,
            "retry_after_seconds": cooldown,
        }

    async def health(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": HEALTH_STATUS_OK,
            "service": MCP_SERVICE_NAME,
            "runtime": self.runtime.status(),
        }
        try:
            payload["memory_network"] = await asyncio.to_thread(network.stats)
        except Exception as exc:  # noqa: BLE001
            payload["memory_network"] = {"error": str(exc)}
        try:
            payload["quality"] = await asyncio.to_thread(
                quality_service.health_snapshot, self.context
            )
        except Exception as exc:  # noqa: BLE001
            payload["quality"] = {"error": str(exc)}
        payload["schedules"] = schedule_status.snapshot(self.context)
        return payload

    async def status(self) -> dict[str, Any]:
        return {
            "tenant_id": self.context.tenant_id,
            "runtime": self.runtime.status(),
            "schedules": schedule_status.snapshot(self.context),
            "queue": self._queue_stats(),
        }

    def _admin_denied(self) -> ServiceResponse | None:
        from agent_gateway.core.access import is_admin
        from agent_gateway.core.scope import current_principal

        if is_admin(current_principal()):
            return None
        return ServiceResponse(403, error_envelope("unauthorized"))

    def _write_denied(self) -> dict[str, Any] | None:
        filt = self._scope_filter()
        if filt.can_write(filt.active_scope_id):
            return None
        return {
            "success": False,
            "error": "scope_forbidden",
            "error_code": "scope_forbidden",
        }

    def _queue_stats(self) -> dict[str, Any]:
        try:
            port = cast(
                BackendMemoryStore,
                create_local_storage(self.context).get("MemoryStore"),
            )
            path = str(self.context.path("data/memory_sync.sqlite"))
            return port.readonly_queue_stats(path, scope_filter=self._scope_filter())
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            "remember": self.tool_remember,
            "remember_batch": self.tool_remember_batch,
            "forget": self.tool_forget,
            "set_memory_processed": self.tool_set_memory_processed,
            "recall": self.tool_recall,
            "catch_up": self.tool_catch_up,
            "memory_get": self.tool_memory_get,
            "memory_graph": self.tool_memory_graph,
            "memory_expand": self.tool_memory_expand,
            "anchor_get": self.tool_anchor_get,
            "anchor_list": self.tool_anchor_list,
            "project_lookup": self.tool_project_lookup,
            "project_impact": self.tool_project_impact,
        }
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(name)
        async with self.active():
            return await handler(arguments)

    async def _resolve_project_scope(
        self, arguments: dict[str, Any], *, require_write: bool
    ) -> tuple[str, Any, dict[str, Any] | None]:
        selector = str(
            arguments.get("project_id") or arguments.get("project_path") or ""
        ).strip()
        if not selector:
            return "", None, None
        from agent_gateway.core import project_config as project_config_module
        from agent_gateway.core.principal import Principal, ScopeError
        from agent_gateway.core.project_registry import (
            ProjectPathDenied,
            resolve_project_path,
        )
        from agent_gateway.core.scope import current_principal

        try:
            entry = await asyncio.to_thread(
                resolve_project_path, self.context, selector
            )
        except ProjectPathDenied as exc:
            return (
                "",
                None,
                {
                    "error": "project_path_denied",
                    "error_code": "project_path_denied",
                    "detail": str(exc),
                },
            )
        try:
            project_cfg = await asyncio.to_thread(
                project_config_module.load_project_config, entry.root, self.context
            )
        except ScopeError as exc:
            return (
                "",
                None,
                {
                    "error": exc.code,
                    "error_code": exc.code,
                    "detail": str(exc),
                },
            )
        principal = current_principal() or Principal.local(
            self.context.tenant_id, self.context.user_id
        )
        try:
            scope_id = project_config_module.resolve_project_memory_scope(
                self.context,
                principal,
                project_cfg,
                entry,
                require_write=require_write,
            )
        except ScopeError as exc:
            return (
                "",
                project_cfg,
                {
                    "error": exc.code,
                    "error_code": exc.code,
                    "detail": str(exc),
                },
            )
        return scope_id, project_cfg, None

    def _project_write_identity(
        self, arguments: dict[str, Any], scope_id: str, project_cfg: Any
    ) -> Any:
        from agent_gateway.core.principal import Principal, ScopeRef
        from agent_gateway.core.scope import (
            bind_identity,
            current_principal,
            resolve_retrieval_mode,
        )

        ctx = self.context
        principal = current_principal() or Principal.local(ctx.tenant_id, ctx.user_id)
        filt = resolve_retrieval_mode(
            "authorized", principal, project_cfg, project_scope_id=scope_id
        )
        ref = ScopeRef(ctx.tenant_id, scope_id, principal.user_id)
        return bind_identity(principal, ref, filt)

    async def tool_remember(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from agent_gateway.core.principal import ScopeError

        scope_id, project_cfg, error = await self._resolve_project_scope(
            arguments, require_write=True
        )
        if error is not None:
            return {"success": False, **error}
        if not scope_id:
            denied = self._write_denied()
            if denied is not None:
                return denied
            if not await ensure_hot_memory(self.context):
                return self._hot_not_ready()
            now_iso = datetime.now().isoformat()
            result = _write_memory(arguments, now_iso, context=self.context)
            if result.get("memory_id") and not result.get("deduped"):
                spawn_contradiction_check(
                    _contradiction_check_hot(
                        _embed_text(arguments),
                        str(result["memory_id"]),
                        str(arguments.get("content") or ""),
                        self.context,
                    )
                )
            return result
        try:
            identity = self._project_write_identity(arguments, scope_id, project_cfg)
        except ScopeError as exc:
            return {
                "success": False,
                "error": exc.code,
                "error_code": exc.code,
                "detail": str(exc),
            }
        with identity:
            denied = self._write_denied()
            if denied is not None:
                return denied
            if not await ensure_hot_memory(self.context):
                return self._hot_not_ready()
            now_iso = datetime.now().isoformat()
            result = _write_memory(arguments, now_iso, context=self.context)
            if result.get("memory_id") and not result.get("deduped"):
                spawn_contradiction_check(
                    _contradiction_check_hot(
                        _embed_text(arguments),
                        str(result["memory_id"]),
                        str(arguments.get("content") or ""),
                        self.context,
                    )
                )
        return result

    async def tool_remember_batch(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from agent_gateway.core.principal import ScopeError

        scope_id, project_cfg, error = await self._resolve_project_scope(
            arguments, require_write=True
        )
        if error is not None:
            memories = arguments.get("memories", [])
            total = len(memories) if isinstance(memories, list) else 0
            return {
                "results": [
                    {"success": False, "error": error["error"]} for _ in range(total)
                ],
                "total": total,
                "succeeded": 0,
                "failed": total,
                "error": error["error"],
                "error_code": error["error_code"],
            }
        identity = None
        if scope_id:
            try:
                identity = self._project_write_identity(
                    arguments, scope_id, project_cfg
                )
            except ScopeError as exc:
                return {
                    "results": [],
                    "total": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "error": exc.code,
                    "error_code": exc.code,
                }
            identity.__enter__()
        try:
            denied = self._write_denied()
            if denied is not None:
                memories = arguments.get("memories", [])
                total = len(memories) if isinstance(memories, list) else 0
                return {
                    "results": [
                        {"success": False, "error": "scope_forbidden"}
                        for _ in range(total)
                    ],
                    "total": total,
                    "succeeded": 0,
                    "failed": total,
                    "error": "scope_forbidden",
                    "error_code": "scope_forbidden",
                }
            if not await ensure_hot_memory(self.context):
                return self._hot_not_ready()
            memories = arguments.get("memories", [])
            if not memories:
                return {"error": "memories array is empty"}
            results: list[dict[str, Any]] = []
            now_iso = datetime.now().isoformat()
            keys = (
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
            defaults = {key: str(arguments.get(key) or "").strip() for key in keys}
            defaults = {key: value for key, value in defaults.items() if value}
            for raw in memories:
                item = raw
                for key, value in defaults.items():
                    if not str(raw.get(key) or "").strip():
                        item = {**item, key: value}
                try:
                    item_result = _write_memory(item, now_iso, context=self.context)
                except Exception as exc:  # noqa: BLE001
                    item_result = {"success": False, "error": str(exc)}
                results.append(item_result)
                if item_result.get("memory_id") and not item_result.get("deduped"):
                    spawn_contradiction_check(
                        _contradiction_check_hot(
                            _embed_text(item),
                            str(item_result["memory_id"]),
                            str(item.get("content") or ""),
                            self.context,
                        )
                    )
            return {
                "results": results,
                "total": len(results),
                "succeeded": sum(1 for r in results if r.get("success")),
                "failed": sum(1 for r in results if not r.get("success")),
            }
        finally:
            if identity is not None:
                identity.__exit__(None, None, None)

    async def tool_forget(self, arguments: dict[str, Any]) -> dict[str, Any]:
        memory_id = str(arguments.get("memory_id") or "")
        point_id = str(arguments.get("point_id") or "")
        layer = str(arguments.get("layer") or "hot")
        result: dict[str, Any] = {"success": True, "layer": layer, "errors": []}
        if layer not in ("hot", "cold", "all"):
            result["success"] = False
            result["errors"].append("layer must be hot, cold or all")
            return result
        if layer in ("hot", "all"):
            if not memory_id:
                result["errors"].append("memory_id is required for hot forget")
                result["hot"] = {"success": False, "error": "memory_id is required"}
                result["success"] = False
            elif not await ensure_hot_memory(self.context):
                result["errors"].append(ERR_HOT_LAYER_NOT_READY)
                result["hot"] = {"success": False, "error": ERR_HOT_LAYER_NOT_READY}
                result["success"] = False
            else:
                try:
                    status_result = await asyncio.to_thread(
                        set_memory_status,
                        [memory_id],
                        STATUS_DELETED,
                        context=self.context,
                        scope_filter=self._scope_filter(),
                    )
                    hot_ok = int(status_result.get("updated") or 0) > 0
                    result["hot"] = {"success": hot_ok, **status_result}
                    if not hot_ok:
                        self._scope_denied(memory_id, "forget")
                        result["errors"].append(f"hot forget failed: {memory_id}")
                        result["success"] = False
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Hot forget failed for %s: %s", memory_id, exc)
                    result["hot"] = {"success": False, "error": str(exc)}
                    result["errors"].append(f"hot forget failed: {exc}")
                    result["success"] = False
        if layer in ("cold", "all"):
            if not point_id:
                result["errors"].append("point_id is required for cold forget")
                result["cold"] = {"success": False, "error": "point_id is required"}
                result["success"] = False
            elif self._cold_client() is None:
                result["errors"].append("cold layer not initialized")
                result["cold"] = {
                    "success": False,
                    "error": "cold layer not initialized",
                }
                result["success"] = False
            else:
                try:
                    result["cold"] = await self._forget_cold(point_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Cold forget failed for %s: %s", point_id, exc)
                    result["cold"] = {"success": False, "error": str(exc)}
                    result["errors"].append(f"cold forget failed: {exc}")
                    result["success"] = False
        return result

    async def _forget_cold(self, point_id: str) -> dict[str, Any]:
        ctx = self.context
        qdrant = self._cold_client()
        points = await asyncio.to_thread(
            qdrant.retrieve,
            collection_name=self.layout.cold_collection,
            ids=[point_id],
            with_payload=True,
        )
        filt = self._scope_filter()
        owner = ""
        visibility = ""
        legacy_user = ""
        if isinstance(points, (list, tuple)) and points:
            payload = dict(points[0].payload or {})
            owner = str(
                payload.get("owner_scope_id")
                or payload.get(SCOPE_FIELD)
                or payload.get("scope_id")
                or ""
            )
            visibility = str(payload.get("visibility_scope_id") or owner or "")
            legacy_user = str(payload.get("user_id") or "")
        else:
            node = await asyncio.to_thread(memory_store.find_node_by_point_id, point_id)
            if node is None:
                self._scope_denied(point_id, "forget_cold")
                return {
                    "success": False,
                    "point_id": point_id,
                    "error": "not_found",
                    "error_code": "not_found",
                }
            meta = node.get("metadata")
            if isinstance(meta, str) and meta.strip().startswith("{"):
                try:
                    meta = json.loads(meta)
                except ValueError:
                    meta = {}
            meta = meta if isinstance(meta, dict) else {}
            owner = str(
                node.get("owner_scope_id")
                or meta.get("owner_scope_id")
                or meta.get(SCOPE_FIELD)
                or meta.get("scope_id")
                or ""
            )
            visibility = str(
                node.get("visibility_scope_id")
                or meta.get("visibility_scope_id")
                or owner
                or ""
            )
            legacy_user = str(
                node.get("user_id")
                or meta.get("user_id")
                or meta.get("owner_user_id")
                or ""
            )
        if owner or visibility:
            readable = bool(
                (owner and filt.contains(owner))
                or (visibility and filt.contains(visibility))
            )
            target = owner or visibility
            writable = readable and filt.can_write(target)
        else:
            readable = bool(legacy_user and legacy_user == ctx.user_id)
            writable = readable and filt.can_write(filt.active_scope_id)
        if not readable or not writable:
            self._scope_denied(point_id, "forget_cold")
            return {
                "success": False,
                "point_id": point_id,
                "error": "scope_forbidden" if readable else "not_found",
                "error_code": "scope_forbidden" if readable else "not_found",
            }
        intent = await asyncio.to_thread(
            write_sync.begin,
            ctx,
            "cold",
            point_id,
            "forget",
            payload={"point_id": point_id, "archived": True},
        )
        try:
            self._cold_client().set_payload(
                collection_name=self.layout.cold_collection,
                payload={"archived": True, COLD_STALE_FIELD: True},
                points=[point_id],
            )
        except Exception as exc:
            write_sync.fail(intent, exc)
            raise
        node = await asyncio.to_thread(
            memory_store.find_node_by_point_id,
            point_id,
            scope_filter=self._scope_filter(),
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
            except Exception as exc:  # noqa: BLE001
                write_sync.fail(intent, exc)
            try:
                await asyncio.to_thread(
                    memory_entities.reconcile_superseded_memories,
                    [node["node_id"]],
                    reason=STATUS_ARCHIVED,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Cold forget reconcile failed: %s", exc)
                await asyncio.to_thread(
                    memory_entities.record_pending_reconcile,
                    [node["node_id"]],
                    reason=STATUS_ARCHIVED,
                )
        return {
            "success": True,
            "point_id": point_id,
            "node_id": node["node_id"] if node else "",
            "node_updated": node_updated,
        }

    async def tool_set_memory_processed(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if not await ensure_hot_memory(self.context):
            return self._hot_not_ready()
        memory_ids = arguments.get("memory_ids", [])
        bit = _int_arg(arguments, "bit", 0)
        value = _int_arg(arguments, "value", 1)
        if not memory_ids:
            return {"error": ERR_MEMORY_IDS_EMPTY}
        if not (0 <= bit <= PROCESSED_MAX_BIT):
            return {"error": err_bit_out_of_range()}
        if value not in (0, 1):
            return {"error": ERR_VALUE_INVALID}
        results: list[dict[str, Any]] = []
        for mid in memory_ids:
            try:
                ok = await asyncio.to_thread(
                    set_processed_bit,
                    mid,
                    bit,
                    value,
                    context=self.context,
                    scope_filter=self._scope_filter(),
                )
                if not ok:
                    self._scope_denied(str(mid), "set_memory_processed")
                results.append({"memory_id": mid, "success": ok})
            except Exception as exc:  # noqa: BLE001
                results.append({"memory_id": mid, "success": False, "error": str(exc)})
        return {
            "results": results,
            "updated": sum(1 for r in results if r.get("success")),
            "failed": sum(1 for r in results if not r.get("success")),
        }

    async def tool_recall(self, arguments: dict[str, Any]) -> dict[str, Any]:
        keywords = _recall_keywords(arguments)
        semantic = str(arguments.get("query") or "").strip()
        text = " ".join(keywords) or semantic
        if not text:
            return {"error": "keywords must contain at least one term"}
        limit = _int_arg(arguments, "limit", 10)
        max_chars = _int_arg(arguments, "max_chars", 4000)
        if max_chars < 0:
            max_chars = 4000
        include_archived = bool(arguments.get("include_archived", False))
        include_superseded = bool(arguments.get("include_superseded", False))
        layers = arguments.get("layers")
        if isinstance(layers, str):
            layers = [layers]
        layer_set = set(layers) if layers else {"hot", "cold"}
        hot_enabled = "hot" in layer_set
        cold_enabled = "cold" in layer_set
        await ensure_hot_memory(self.context)
        from agent_gateway.core.principal import Principal
        from agent_gateway.core.scope import (
            current_principal,
            resolve_retrieval_mode,
        )

        ctx = self.context
        principal = current_principal() or Principal.local(ctx.tenant_id, ctx.user_id)
        project_cfg = None
        project_mode = ""
        project_scope = ""
        selector = str(
            arguments.get("project_id") or arguments.get("project_path") or ""
        ).strip()
        if selector:
            from agent_gateway.core import project_config as project_config_module
            from agent_gateway.core.principal import ScopeError
            from agent_gateway.core.project_registry import (
                ProjectPathDenied,
                resolve_project_path,
            )

            try:
                entry = await asyncio.to_thread(resolve_project_path, ctx, selector)
            except ProjectPathDenied as exc:
                return {
                    "error": "project_path_denied",
                    "error_code": "project_path_denied",
                    "detail": str(exc),
                }
            try:
                project_cfg = await asyncio.to_thread(
                    project_config_module.load_project_config, entry.root, ctx
                )
            except ScopeError as exc:
                return {
                    "error": exc.code,
                    "error_code": exc.code,
                    "detail": str(exc),
                }
            project_mode = project_cfg.retrieval_mode
            try:
                project_scope = project_config_module.resolve_project_memory_scope(
                    ctx, principal, project_cfg, entry
                )
            except ScopeError as exc:
                return {
                    "error": exc.code,
                    "error_code": exc.code,
                    "detail": str(exc),
                }
        explicit_mode = str(
            arguments.get("scope_mode") or arguments.get("retrieval_mode") or ""
        ).strip()
        requested_mode = explicit_mode or project_mode or config.retrieval_mode(ctx)
        try:
            resolved_scope_filter = resolve_retrieval_mode(
                requested_mode,
                principal,
                project_cfg,
                project_scope_id=project_scope,
            )
        except Exception as exc:  # noqa: BLE001 - unauthorized mode fails closed
            from agent_gateway.core.principal import ScopeError

            if isinstance(exc, ScopeError):
                return {
                    "error": exc.code,
                    "error_code": exc.code,
                    "detail": str(exc),
                }
            raise
        dimension_filters, dimension_boost = _recall_dimensions(arguments)
        request = Query(
            text=text,
            language=detect_language(text),
            root_text=text,
            semantic_text=semantic,
            terms=tuple(keywords),
            filters=dimension_filters,
            boost=dimension_boost,
            expose=GROUPING_DIMENSIONS,
        )

        def _run() -> dict[str, Any]:
            with bind_scope_filter(resolved_scope_filter):
                pipeline = self._build_recall_pipeline(
                    hot_enabled=hot_enabled,
                    cold_enabled=cold_enabled,
                    include_archived=include_archived,
                    include_superseded=include_superseded,
                    scope_filter=resolved_scope_filter,
                )
                return pipeline.run_query(
                    request,
                    limit,
                    {
                        "reader_agent_id": str(arguments.get("agent_id") or "unknown"),
                        "include_archived": include_archived,
                    },
                    "recall",
                )

        anchors_payload: list[dict[str, Any]] = []
        anchors_truncated = False
        anchor_meta: dict[str, Any] = {}
        anchors_budget_skipped = False

        def _run_anchors() -> tuple[list[dict[str, Any]], bool, dict[str, Any], bool]:
            payload: list[dict[str, Any]] = []
            truncated = False
            meta: dict[str, Any] = {}
            skipped = False
            try:
                with bind_scope_filter(resolved_scope_filter):
                    return _run_anchors_inner(payload, truncated, meta, skipped)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[anchors] recall anchors failed: %s", exc)
                return [], False, {}, skipped

        def _run_anchors_inner(
            payload: list[dict[str, Any]],
            truncated: bool,
            meta: dict[str, Any],
            skipped: bool,
        ) -> tuple[list[dict[str, Any]], bool, dict[str, Any], bool]:
            try:
                ctx = self.context
                user_id = ctx.user_id
                memory_anchors.ensure_default_anchors(user_id, context=ctx)
                anchor_limit = config.memory_anchors_recall_max_chars(ctx)
                anchor_budget = (
                    min(anchor_limit, max_chars // 4) if max_chars > 0 else anchor_limit
                )
                if anchor_budget >= 64:
                    anchor_text = " ".join(part for part in (text, semantic) if part)
                    payload, _ = memory_anchor_recall.recall_anchors(
                        anchor_text,
                        user_id=user_id,
                        limit=config.memory_anchors_recall_max_anchors(ctx),
                        max_related=config.memory_anchors_recall_max_related(ctx),
                        max_chars=anchor_budget,
                        fuzzy=config.memory_anchors_fuzzy_match(ctx),
                        fuzzy_floor=config.memory_anchors_fuzzy_floor(ctx),
                        touch=not config.memory_neuron_eval_freeze(ctx),
                        query_text=anchor_text,
                        meta=meta,
                    )
                    truncated = (
                        bool(meta.get("all_dropped"))
                        or bool(meta.get("truncated"))
                        or any(bool(item.get("truncated")) for item in payload)
                    )
                else:
                    skipped = True
                    truncated = True
                    meta = {
                        "budget_skipped": True,
                        "remaining": None,
                        "reason": "budget_below_minimum",
                    }
            except Exception as exc:  # noqa: BLE001
                logger.warning("[anchors] recall anchors failed: %s", exc)
                return [], False, {}, skipped
            return payload, truncated, meta, skipped

        if config.memory_anchors_enabled(self.context):
            pipeline_future = asyncio.to_thread(_run)
            anchors_future = asyncio.to_thread(_run_anchors)
            out, anchor_state = await asyncio.gather(pipeline_future, anchors_future)
            (
                anchors_payload,
                anchors_truncated,
                anchor_meta,
                anchors_budget_skipped,
            ) = anchor_state
        else:
            out = await asyncio.to_thread(_run)
        anchor_chars = len(_dumps(anchors_payload)) if anchors_payload else 0
        result_budget = max(1, max_chars - anchor_chars) if max_chars > 0 else max_chars
        top = out["results"]
        related = out["related"]
        candidates = out.get("candidates") or []
        top_before = len(top)
        related_before = len(related)
        candidates_before = len(candidates)
        top, top_truncated, used = _bound_catch_up_results(top, result_budget)
        results_content_truncated = any(
            bool(item.get("content_truncated")) for item in top
        )
        if top_truncated:
            related = []
            candidates = []
        elif result_budget > 0:
            remaining = result_budget - used
            candidates, _, candidate_used = (
                _bound_catch_up_results(candidates, remaining)
                if remaining > 0
                else ([], False, 0)
            )
            remaining -= candidate_used
            related, _, _ = (
                _bound_catch_up_results(related, remaining)
                if remaining > 0
                else ([], False, 0)
            )
        confirmed = [row for row in top if not row.get("promoted_candidate")]
        if not config.memory_neuron_eval_freeze(self.context):
            await asyncio.to_thread(_touch_hot_access, confirmed)
            try:
                await asyncio.to_thread(
                    memory_strength.reinforce_after_recall,
                    confirmed,
                    context=self.context,
                )
                await asyncio.to_thread(
                    memory_strength.coactivate_recalled,
                    confirmed,
                    context=self.context,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[memory] reinforce after recall failed: %s", exc)
        status = out["status"]
        filtered = int(out.get("filtered") or 0)
        fallback_count = int(out.get("fallback_count") or 0)
        floor_fallback_count = int(out.get("floor_fallback_count") or 0)
        rerank_fallback_count = int(out.get("rerank_fallback_count") or 0)
        anchor_dropped = anchor_meta.get("dropped") or {}
        drop_counts = {
            "results": max(0, top_before - len(top)),
            "candidates": max(0, candidates_before - len(candidates)),
            "related": max(0, related_before - len(related)),
            "anchors": int(
                sum(int(value or 0) for value in anchor_dropped.values())
                if isinstance(anchor_dropped, dict)
                else anchor_dropped or 0
            ),
        }
        remaining_count = sum(drop_counts.values()) + int(
            anchor_meta.get("remaining") or 0
        )
        truncation_reasons: list[str] = []
        anchors_dropped = anchor_meta.get("dropped")
        anchor_drop_any = bool(anchor_meta.get("all_dropped")) or (
            isinstance(anchors_dropped, dict)
            and any(int(value or 0) > 0 for value in anchors_dropped.values())
        )
        if max_chars > 0 and (
            top_truncated
            or results_content_truncated
            or any(drop_counts.values())
            or anchor_drop_any
        ):
            truncation_reasons.append("chars")
        if (
            int(anchor_meta.get("facts_remaining") or 0) > 0
            or int(anchor_meta.get("related_remaining") or 0) > 0
            or bool(anchor_meta.get("candidates_truncated"))
            or bool(anchor_meta.get("related_truncated"))
        ):
            truncation_reasons.append("limit")
        relevance_filtered = int(anchor_meta.get("relevance_filtered") or 0)
        if relevance_filtered > 0:
            truncation_reasons.append("relevance")
        if anchors_budget_skipped:
            truncation_reasons.append("budget")
        truncated = bool(
            top_truncated
            or results_content_truncated
            or anchors_truncated
            or relevance_filtered > 0
            or any(drop_counts.values())
        )
        if truncated and not truncation_reasons:
            truncation_reasons.append("anchors")
        payload = {
            "status": status,
            "results": top,
            "candidates": candidates,
            "related": related,
            "anchors": anchors_payload,
            "anchors_truncated": anchors_truncated,
            "truncated": truncated,
            "truncated_by": (
                ",".join(truncation_reasons) if truncation_reasons else None
            ),
            "dropped": drop_counts,
            "remaining": remaining_count,
            "count": len(top),
            "filtered": filtered,
            "fallback_count": fallback_count,
            "floor_fallback_count": floor_fallback_count,
            "rerank_fallback_count": rerank_fallback_count,
            "promoted_count": int(out.get("promoted_count") or 0),
            "promoted_lead": bool(out.get("promoted_lead")),
            "rerank_rescued_count": int(out.get("rerank_rescued_count") or 0),
            "rerank_rejected_count": int(out.get("rerank_rejected_count") or 0),
            "errors": out.get("errors") or [],
            "trace_id": out.get("trace_id") or "",
            "scope_id": resolved_scope_filter.active_scope_id,
            "scope_mode": resolved_scope_filter.mode,
        }
        if anchors_budget_skipped:
            payload["anchors_budget_skipped"] = True
        if payload["truncated"]:
            hints: list[str] = []
            if "chars" in truncation_reasons:
                hints.append("Increase max_chars or narrow the query")
            if "limit" in truncation_reasons:
                hints.append("Increase anchor fact/related limits or narrow the query")
            if "relevance" in truncation_reasons:
                hints.append(
                    "Local relevance selection filtered anchor facts; rephrase the query"
                )
            if "budget" in truncation_reasons:
                hints.append("Increase max_chars so anchors receive a budget")
            if "anchors" in truncation_reasons:
                hints.append("Inspect anchors_truncated and narrow the query")
            if not hints:
                hints.append("Inspect dropped counts and narrow the query")
            payload["truncation_hint"] = "; ".join(hints) + "."
        if status == "candidates_only":
            reasons = {str(row.get("reason") or "") for row in candidates}
            if reasons == {"filter_miss"}:
                payload["hint"] = (
                    "Every match failed the dimension filter; candidates are excluded "
                    "rows, not answers."
                )
            else:
                payload["hint"] = (
                    "No result cleared both the floor and the reranker; candidates are "
                    "unconfirmed entry points, not answers."
                )
        elif status == "weak_match":
            payload["hint"] = (
                "Results are lexical or related context, not semantic hits."
            )
        elif status == "empty":
            payload["hint"] = (
                "No memory cleared the relevance floor; try a more specific topic."
            )
        return payload

    def _build_recall_pipeline(
        self,
        *,
        hot_enabled: bool = True,
        cold_enabled: bool = True,
        include_archived: bool = False,
        include_superseded: bool = False,
        scope_filter: Any = None,
    ) -> Pipeline:
        ctx = self.context
        layout = self.layout
        floors = floors_for(layout.embedder_spec.tag, ctx)
        scope_filter = scope_filter or self._scope_filter()
        arms: list[Any] = []
        memory_arms: list[Any] = []
        if hot_enabled:
            memory_arms.append(
                HotMemoryArm(
                    min_score=floors["hot"],
                    include_archived=include_archived,
                    include_superseded=include_superseded,
                    context=ctx,
                    scope_filter=scope_filter,
                )
            )
        if cold_enabled:
            memory_arms.append(
                ColdMemoryArm(
                    min_score=floors["cold"],
                    include_archived=include_archived,
                    include_superseded=include_superseded,
                    context=ctx,
                    scope_filter=scope_filter,
                )
            )
        layers = tuple(
            name
            for name, enabled in (("hot", hot_enabled), ("cold", cold_enabled))
            if enabled
        )
        if layers:
            memory_arms.append(
                LexicalMemoryArm(
                    include_archived=include_archived,
                    include_superseded=include_superseded,
                    layers=layers,
                    context=ctx,
                    scope_filter=scope_filter,
                )
            )
        arms.extend(memory_arms)
        stages: list[Stage] = []
        if memory_arms:
            stages.append(Stage(name="memory", arms=memory_arms))
        if config.memory_brain_semantic(ctx):
            semantic_arm = SemanticArm(context=ctx, scope_filter=scope_filter)
            arms.append(semantic_arm)
            stages.append(Stage(name="semantic", arms=[semantic_arm]))
        wiki_arm = WikiArm(context=ctx)
        arms.append(wiki_arm)
        stages.append(Stage(name="wiki", arms=[wiki_arm], only_if_empty=True))
        weights = config.rank_signal_weights(ctx)
        return Pipeline(
            name="recall",
            arms=arms,
            fusion=SignalWeightedFusion(
                recency=weights["recency"],
                access=weights["access"],
                quality=weights["quality"],
                context=ctx,
            ),
            gate=LayerPresenceGate(),
            reranker=get_reranker() if _recall_rerank_enabled() else None,
            expander=lambda query, items, filters: expand_episodes(
                query,
                items,
                filters,
                context=ctx,
                scope_filter=scope_filter,
                include_superseded=include_superseded,
            ),
            stages=stages,
            layered=True,
            context=ctx,
            scope_filter=scope_filter,
        )

    async def tool_catch_up(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not await ensure_hot_memory(self.context):
            return self._hot_not_ready()
        since_days = arguments.get("since_days", 3)
        include_superseded = bool(arguments.get("include_superseded", False))
        agent_id = str(arguments.get("agent_id") or "unknown")
        limit = max(1, min(_int_arg(arguments, "limit", 20), 500))
        offset = max(0, _int_arg(arguments, "offset", 0))
        max_chars = _int_arg(arguments, "max_chars", 4000)
        if max_chars < 0:
            max_chars = 4000
        hot = self.runtime.get_hot_memory()
        try:
            data = (
                hot.get_all(filters={"user_id": self.context.user_id}, top_k=5000)
                if hot is not None
                else []
            )
            if isinstance(data, dict):
                data = data.get("results", [])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Hot layer catch_up failed: %s", exc)
            data = []
        since_ts = (datetime.now() - timedelta(days=since_days)).timestamp()
        scope_filter = self._scope_filter()
        data = [
            m
            for m in data
            if datetime.fromisoformat(m.get("created_at", "")).timestamp() >= since_ts
            and visible_to(m.get("metadata"), agent_id)
            and metadata_visible(m.get("metadata"), scope_filter)
            and _memory_status(m.get("metadata")) != STATUS_DELETED
            and (
                include_superseded
                or _memory_status(m.get("metadata")) != STATUS_SUPERSEDED
            )
        ]
        data = sorted(
            data,
            key=lambda x: datetime.fromisoformat(x.get("created_at", "")).timestamp(),
            reverse=True,
        )
        total = len(data)
        window = data[offset : offset + limit]
        results, char_truncated, _ = _bound_catch_up_results(
            [project_hot_result(m) for m in window], max_chars
        )
        payload: dict[str, Any] = {
            "results": results,
            "count": total,
            "returned": len(results),
            "offset": offset,
            "limit": limit,
            "truncated": char_truncated or offset + len(results) < total,
        }
        if char_truncated:
            payload["truncated_by"] = "chars"
        elif offset + len(results) < total:
            payload["truncated_by"] = "limit"
        if offset + len(results) < total:
            payload["has_more"] = True
            payload["next_offset"] = offset + len(results)
        return payload

    async def tool_memory_get(self, arguments: dict[str, Any]) -> dict[str, Any]:
        node_id = str(arguments.get("node_id") or "").strip()
        if not node_id:
            return {"error": "node_id is required"}
        node = await asyncio.to_thread(self._scoped_node, node_id)
        if node is None:
            logger.info("[memory-tool] memory_get miss: %s", node_id)
            return {"node_id": node_id, "found": False, "error": "not_found"}
        try:
            content = await asyncio.to_thread(self._read_node_content, node)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[memory-tool] memory_get read failed for %s: %s", node_id, exc
            )
            return {"error": str(exc)}
        if not content:
            logger.warning(
                "[memory-tool] memory_get empty body: %s layer=%s",
                node_id,
                node.get("layer"),
            )
        return {"found": True, "node": node, "content": content}

    def _read_node_content(self, node: dict[str, Any]) -> str:
        layer = str(node.get("layer") or "")
        if layer == "hot":
            return self._hot_content(str(node.get("node_id") or ""))
        if layer == "cold":
            return self._cold_content(node)
        if layer == "note":
            return self._note_content(node)
        return ""

    def _hot_content(self, node_id: str) -> str:
        hot = self.runtime.get_hot_memory()
        if hot is None:
            return ""
        row = hot.get(node_id) or {}
        content = str(row.get("memory") or row.get("content") or "")
        if content:
            return content
        payload = memory_archive.get_archived_payload(hot, node_id)
        if payload is None:
            return ""
        return str(
            payload.get("data") or payload.get("content") or payload.get("memory") or ""
        )

    def _cold_content(self, node: dict[str, Any]) -> str:
        point_id = str((node.get("metadata") or {}).get("point_id") or "")
        qdrant = self._cold_client()
        if not qdrant or not point_id:
            return ""
        points = qdrant.retrieve(
            collection_name=self.layout.cold_collection,
            ids=[point_id],
            with_payload=True,
        )
        if not points:
            return ""
        payload = dict(points[0].payload or {})
        scope_id = str(payload.get(SCOPE_FIELD) or "")
        filt = self._scope_filter()
        if scope_id and not filt.contains(scope_id):
            return ""
        if not scope_id:
            legacy_user = str(payload.get("user_id") or "")
            if not legacy_user or legacy_user != self.context.user_id:
                return ""
        return str(payload.get("content") or "")

    def _note_content(self, node: dict[str, Any]) -> str:
        rel = str(node.get("source_file") or "")
        notes_dir = config.notes_dir(self.context)
        if not rel or not notes_dir:
            return ""
        root = os.path.realpath(notes_dir)
        path = os.path.realpath(os.path.join(root, rel))
        if not path_within(root, path):
            return ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def _neuron_visible(self, neuron_id: str, scope_filter: Any) -> bool:
        from agent_gateway.services.storage.backend_ports import (
            memory_store_port as store,
        )

        if not neuron_id:
            return False
        if store.get_node(neuron_id, scope_filter=scope_filter) is not None:
            return True
        try:
            members = network.members_of(neuron_id, limit=50)
        except Exception:
            return False
        for member in members:
            node_id = str(member.get("node_id") or "")
            if node_id and store.get_node(node_id, scope_filter=scope_filter):
                return True
        return False

    async def tool_memory_expand(self, arguments: dict[str, Any]) -> dict[str, Any]:
        node_id = str(arguments.get("node_id") or "").strip()
        if not node_id:
            return {"error": "node_id is required"}
        hops = max(1, min(10, _int_arg(arguments, "hops", 2)))
        limit = max(1, min(50, _int_arg(arguments, "limit", 20)))
        budget = max(1, min(5000, _int_arg(arguments, "budget", 500)))
        node = await asyncio.to_thread(self._scoped_node, node_id)
        if node is None:
            return {"node_id": node_id, "found": False, "error": "not_found"}
        canonical = str(node.get("node_id") or node_id)
        neuron_id = await asyncio.to_thread(network.neuron_of, canonical)
        if not neuron_id:
            return {"node_id": canonical, "found": False}
        index = await asyncio.to_thread(graph_index.current)
        result = await asyncio.to_thread(
            index.expand, neuron_id, hops=hops, limit=limit, budget=budget
        )
        filt = self._scope_filter()
        if isinstance(result, dict) and isinstance(result.get("neurons"), list):
            visible: list[dict[str, Any]] = []
            for item in result["neurons"]:
                if not isinstance(item, dict):
                    continue
                item_neuron = str(item.get("neuron_id") or "")
                path = [str(part) for part in item.get("path") or []]
                if not self._neuron_visible(item_neuron, filt):
                    continue
                if any(not self._neuron_visible(part, filt) for part in path):
                    continue
                visible.append(item)
            result["neurons"] = visible
        return {
            "node_id": canonical,
            "neuron_id": neuron_id,
            "found": True,
            **result,
        }

    async def tool_memory_graph(self, arguments: dict[str, Any]) -> dict[str, Any]:
        node_id = str(arguments.get("node_id") or "").strip()
        if not node_id:
            return {"error": "node_id is required"}
        edge = str(arguments.get("edge") or "supersedes").strip()
        direction = str(arguments.get("direction") or "both").strip()
        limit = max(1, min(_int_arg(arguments, "limit", 50), 500))
        if edge not in (*graph.EDGE_TYPES, "synapse", "associative"):
            return {
                "error": "edge must be one of: "
                + ", ".join((*graph.EDGE_TYPES, "synapse", "associative"))
            }
        if direction not in ("up", "down", "both"):
            return {"error": "direction must be up, down or both"}
        node = await asyncio.to_thread(self._scoped_node, node_id)
        if node is None:
            logger.info("[memory-tool] memory_graph miss: %s", node_id)
            return {"node_id": node_id, "found": False, "error": "not_found"}
        canonical = str(node.get("node_id") or node_id)
        if edge in ("synapse", "associative"):
            group = network.neuron_of(canonical) or str(
                (node.get("metadata") or {}).get("episode_id") or ""
            )
            if not group:
                return {"found": True, "node_id": canonical, "group": "", "links": []}
            if edge == "synapse":
                links = []
                filt = self._scope_filter()
                for link in await asyncio.to_thread(
                    network.synapses_of, group, limit=limit
                ):
                    if not self._neuron_visible(str(link["other"]), filt):
                        continue
                    other = await asyncio.to_thread(network.get_neuron, link["other"])
                    links.append(
                        {
                            "group": link["other"],
                            "weight": link["weight"],
                            "relation": link.get("relation") or "",
                            "status": link.get("status") or "",
                            "member_count": (other or {}).get("member_count", 0),
                        }
                    )
                return {
                    "found": True,
                    "node_id": canonical,
                    "group": group,
                    "links": links,
                }
            from agent_gateway.services.retrieval.arms.associative import spread

            result = await asyncio.to_thread(
                spread,
                [{"memory_id": canonical, "neuron_id": group, "activation": 1.0}],
                visited_cap=limit,
            )
            filt = self._scope_filter()
            result["activated"] = [
                item
                for item in result.get("activated", [])
                if self._neuron_visible(str(item.get("neuron_id") or ""), filt)
            ]
            no_neighbor = all(
                item.get("neuron_id") == group for item in result["activated"]
            )
            return {
                "found": True,
                "node_id": canonical,
                "group": group,
                "activated": result["activated"],
                "visited": result["visited"],
                "truncated": result["truncated"],
                "no_neighbor": no_neighbor,
            }
        try:
            filt = self._scope_filter()
            if edge == "derived_from":
                result = await asyncio.to_thread(
                    graph.walk_sources,
                    canonical,
                    max_nodes=limit,
                    scope_filter=filt,
                )
            else:
                result = await asyncio.to_thread(
                    graph.walk,
                    canonical,
                    edge,
                    direction=direction,
                    max_nodes=limit,
                    scope_filter=filt,
                )
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[memory-tool] memory_graph walk failed for %s: %s", canonical, exc
            )
            return {"error": str(exc)}
        return {"found": True, **result}

    async def tool_anchor_get(self, arguments: dict[str, Any]) -> dict[str, Any]:
        anchor = str(arguments.get("anchor") or "").strip()
        if not anchor:
            return {"ok": False, "error_code": ERROR_ANCHOR_NOT_FOUND}
        user_id = self.context.user_id
        await asyncio.to_thread(
            memory_anchors.ensure_default_anchors, user_id, context=self.context
        )
        profile = await asyncio.to_thread(
            memory_anchors.anchor_profile,
            anchor,
            user_id=user_id,
            max_related=config.memory_anchors_recall_max_related(self.context),
            include_related_profiles=True,
        )
        if profile is None:
            return {"ok": False, "error_code": ERROR_ANCHOR_NOT_FOUND}
        entity_id = str(profile["entity_id"])
        runtime = self.refresh_runtime
        refresh_requested = False
        if bool(arguments.get("refresh", False)) and runtime is not None:
            try:
                refresh_requested = (
                    await asyncio.to_thread(
                        runtime.schedule,
                        [entity_id],
                        trigger="refresh_param",
                        force=True,
                    )
                    > 0
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[anchor_summary] refresh request failed: %s", exc)
        try:
            view = await asyncio.to_thread(
                anchor_summary_store.summary_view,
                entity_id,
                facts=profile.get("facts") or [],
                scope_id=self._scope_filter().active_scope_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[anchor_summary] summary read failed: %s", exc)
            view = None
        profile["summary"] = view
        if (
            not refresh_requested
            and runtime is not None
            and not (view and view.get("generating"))
            and (view is None or view.get("stale"))
        ):
            try:
                await asyncio.to_thread(
                    runtime.schedule_access, [entity_id], trigger="access"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[anchor_summary] access trigger failed: %s", exc)
        return {
            "ok": True,
            "anchor": profile,
            "summary_refresh_requested": refresh_requested,
        }

    async def tool_anchor_list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query") or "")
        limit = max(1, min(_int_arg(arguments, "limit", 20), 100))
        include_implicit = bool(arguments.get("include_implicit", False))
        await asyncio.to_thread(
            memory_anchors.ensure_default_anchors,
            self.context.user_id,
            context=self.context,
        )
        rows = await asyncio.to_thread(
            memory_anchors.list_anchors,
            query,
            limit=limit,
            include_implicit=include_implicit,
        )
        return {"anchors": rows, "count": len(rows)}

    async def tool_project_lookup(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from agent_gateway.core.graph_defaults import LOOKUP_DEFAULT_LIMIT
        from agent_gateway.core.project_registry import (
            ProjectPathDenied,
            resolve_project_path,
        )
        from agent_gateway.services.graph.refresh import schedule_project_graph_refresh
        from agent_gateway.services.graph.tools import (
            _graph_db_path,
            tool_project_lookup,
        )
        from agent_gateway.services.retrieval.arms.project_lookup import (
            ProjectLookupArm,
        )
        from agent_gateway.services.retrieval.fusion.score import MaxScoreFusion
        from agent_gateway.services.retrieval.gate.relevance import PassThroughGate

        selector = str(
            arguments.get("project_id") or arguments.get("path") or ""
        ).strip()
        try:
            entry = await asyncio.to_thread(
                resolve_project_path, self.context, selector
            )
        except ProjectPathDenied as exc:
            return {
                "status": "error",
                "error": "project_path_denied",
                "error_code": "project_path_denied",
                "detail": str(exc),
                "query": str(arguments.get("query", "")).strip(),
            }
        path = entry.root
        query = str(arguments.get("query", "")).strip()
        kind = arguments.get("kind", "")
        file_path = arguments.get("file_path", "")
        limit = _int_arg(arguments, "limit", LOOKUP_DEFAULT_LIMIT)
        include_callers = bool(arguments.get("include_callers", False))
        try:
            await asyncio.to_thread(schedule_project_graph_refresh, path)
        except Exception as exc:
            logger.warning("failed to schedule graph refresh: %s", type(exc).__name__)
        if (
            not query
            or not os.path.isdir(path)
            or not os.path.isfile(_graph_db_path(path))
        ):
            return dict(
                await asyncio.to_thread(
                    tool_project_lookup,
                    path,
                    query,
                    kind,
                    file_path,
                    limit,
                    include_callers=include_callers,
                )
            )
        pipeline = Pipeline(
            name="project_lookup",
            arms=[ProjectLookupArm(path, kind, file_path, include_callers)],
            fusion=MaxScoreFusion(),
            gate=PassThroughGate(),
        )
        out = await asyncio.to_thread(
            pipeline.run, query, limit, None, "project_lookup"
        )
        results = []
        for row in out["results"]:
            item = {
                "name": row.get("name", ""),
                "kind": row.get("kind", ""),
                "file": (row.get("locator") or {}).get("file", ""),
                "startLine": (row.get("locator") or {}).get("line", 0),
                "endLine": (row.get("locator") or {}).get("end_line", 0),
                "callerCount": row.get("caller_count", 0),
                "resolver": row.get("resolver", ""),
            }
            if include_callers:
                item["topCallers"] = row.get("top_callers", [])
            results.append(item)
        payload: dict[str, Any] = {
            "status": out["status"],
            "query": query,
            "results": results,
            "errors": out["errors"],
            "trace_id": out["trace_id"],
        }
        if out["status"] == "no_match":
            diagnostic = await asyncio.to_thread(
                tool_project_lookup,
                path,
                query,
                kind,
                file_path,
                limit,
                include_callers=include_callers,
            )
            for key in ("searched", "coverage"):
                if key in diagnostic:
                    payload[key] = diagnostic[key]
        return payload

    async def tool_project_impact(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from agent_gateway.core.graph_defaults import (
            IMPACT_DEFAULT_DEPTH,
            IMPACT_DEFAULT_LIMIT,
        )
        from agent_gateway.core.project_registry import (
            ProjectPathDenied,
            resolve_project_path,
        )
        from agent_gateway.services.graph.refresh import schedule_project_graph_refresh
        from agent_gateway.services.graph.tools import tool_project_impact

        selector = str(
            arguments.get("project_id") or arguments.get("path") or ""
        ).strip()
        try:
            entry = await asyncio.to_thread(
                resolve_project_path, self.context, selector
            )
        except ProjectPathDenied as exc:
            return {
                "status": "error",
                "error": "project_path_denied",
                "error_code": "project_path_denied",
                "detail": str(exc),
                "target": str(arguments.get("target", "")).strip(),
            }
        path = entry.root
        try:
            await asyncio.to_thread(schedule_project_graph_refresh, path)
        except Exception as exc:
            logger.warning("failed to schedule graph refresh: %s", type(exc).__name__)
        return dict(
            await asyncio.to_thread(
                tool_project_impact,
                path,
                arguments["target"],
                arguments.get("direction", "callers"),
                _int_arg(arguments, "depth", IMPACT_DEFAULT_DEPTH),
                _int_arg(arguments, "limit", IMPACT_DEFAULT_LIMIT),
                arguments.get("includeStale", False) is True,
            )
        )

    # ------------------------------------------------------------------ REST

    async def memory_add_knowledge(self, body: dict[str, Any]) -> ServiceResponse:
        denied = self._write_denied()
        if denied is not None:
            return ServiceResponse(403, error_envelope("scope_forbidden"))
        if not self._cold_client():
            return ServiceResponse(500, {"error": "Cold layer not initialized"})
        content = body["content"]
        ctx = self.context
        layout = self.layout
        tuning = MemoryTuning.from_config(ctx)
        vec_array = await asyncio.to_thread(embed_doc, str(content), layout)
        if vec_array is None:
            return ServiceResponse(500, {"error": "Cold layer not initialized"})
        vec = vec_array.tolist()
        source_file = str(body.get("source_file", ""))
        importance = max(1, min(10, _int_arg(body, "importance", 5)))
        importance_source = memory_projection.importance_source(
            {
                "importance": importance,
                "importance_source": body.get("importance_source"),
            }
        )
        now_iso = datetime.now().isoformat()
        point_id = memory_store.cold_point_id(
            self._scope_filter().active_scope_id, source_file, content
        )
        scope_id = self._scope_filter().active_scope_id
        source_ids = body.get(COLD_SOURCE_MEMORY_IDS_FIELD, [])
        dimensions = await asyncio.to_thread(
            memory_link.inherit_source_dimensions, source_ids
        )
        from agent_gateway.services.memory import project_infer

        inferred = project_infer.infer_project([source_file])
        current = dimensions.get("project")
        if inferred and current and current != inferred:
            logger.warning(
                "cold project mismatch: explicit=%r inferred=%r",
                current,
                inferred,
            )
        elif inferred and not current:
            dimensions["project"] = inferred
        language = language_of(None, content)
        if language and not dimensions.get("language"):
            dimensions["language"] = language
        episode_id = await asyncio.to_thread(
            _cold_episode_id,
            source_ids,
            body.get(EPISODE_FIELD, ""),
            vec,
            ctx,
        )
        cold_payload: dict[str, Any] = {
            "content": content,
            "source_file": source_file,
            "created_at": body.get("created_at", ""),
            "category": body.get("category", ""),
            "type": "knowledge",
            "heat_score": tuning.default_heat_score,
            "last_accessed_at": now_iso,
            "access_count": 0,
            "archived": False,
            "tags": body.get("tags", []),
            "user_id": ctx.user_id,
            "owner_user_id": ctx.user_id,
            "tenant_id": ctx.tenant_id,
            "scope_id": scope_id,
            "owner_scope_id": scope_id,
            "visibility_scope_id": scope_id,
            "confidence": body.get("confidence", 1.0),
            "importance": importance,
            "importance_source": importance_source,
            "protected": bool(body.get("protected", False)),
            COLD_SOURCE_MEMORY_IDS_FIELD: source_ids,
            EPISODE_FIELD: episode_id,
            **dimensions,
        }
        try:
            intent = await asyncio.to_thread(
                write_sync.begin,
                ctx,
                "cold",
                point_id,
                "upsert",
                payload={**cold_payload, "id": point_id},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[projection] cold intent failed for %s: %s", point_id, exc)
            return ServiceResponse(503, {"error": f"outbox unavailable: {exc}"})
        try:
            await asyncio.to_thread(
                self._cold_client().upsert,
                collection_name=layout.cold_collection,
                points=[
                    _cold_point(point_id, vec, cold_payload),
                ],
            )
        except Exception as exc:
            write_sync.fail(intent, exc)
            raise
        projection_deferred = False
        try:
            await asyncio.to_thread(
                memory_link.record_cold_memory,
                point_id,
                content,
                source_file=source_file,
                source_memory_ids=source_ids,
                episode_id=episode_id,
                dimensions=dimensions,
                created_at=str(body.get("created_at") or "") or now_iso,
                importance=importance,
                importance_source=importance_source,
                protected=bool(body.get("protected", False)),
                context=ctx,
            )
        except Exception as exc:  # noqa: BLE001
            write_sync.fail(intent, exc)
            projection_deferred = True
        else:
            write_sync.ack(intent)
        spawn_contradiction_check(
            self._cold_contradiction(content, point_id), memory_id=str(point_id)
        )
        response: dict[str, Any] = {"success": True, "layer": "cold"}
        if projection_deferred:
            response["projection_deferred"] = True
        return ServiceResponse(200, response)

    async def _cold_contradiction(self, content: str, point_id: str) -> None:
        from agent_gateway.services.memory.hot import contradiction_check_cold

        await contradiction_check_cold(content, point_id, self.context)

    async def memories_recent(
        self, since_str: str = "", limit: int = 200, offset: int = 0
    ) -> ServiceResponse:
        if not await ensure_hot_memory(self.context):
            return ServiceResponse(503, {"error": ERR_HOT_LAYER_NOT_READY})
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        try:
            payload = await asyncio.to_thread(
                self._recent_memories_payload,
                since_str,
                limit,
                offset,
            )
            return ServiceResponse(200, payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Recent memories endpoint failed: %s", exc)
            return ServiceResponse(500, {"error": str(exc)})

    def _scroll_hot_rows(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        hot = self.runtime.get_hot_memory()
        store = getattr(hot, "vector_store", None)
        client = getattr(store, "client", None)
        collection = getattr(store, "collection_name", None)
        user_id = self.context.user_id
        if (
            client is None
            or not collection
            or not callable(getattr(client, "scroll", None))
        ):
            data = hot.get_all(filters={"user_id": user_id}, top_k=5000)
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
                scroll_filter = create_filter({"user_id": user_id})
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
        self, since_str: str = "", limit: int = 200, offset: int = 0
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        scope_filter = self._scope_filter()
        try:
            data, paging = self._scroll_hot_rows()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Recent memory scroll failed: %s", exc)
            data, paging = [], {"mode": "error", "truncated": False, "pages": 0}
        data = [
            item
            for item in data
            if not isinstance(item, dict)
            or metadata_visible(item.get("metadata"), scope_filter)
        ]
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
                logger.warning("invalid created_at in recent memory record; skipped")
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

    async def memories_processed(self, body: dict[str, Any]) -> ServiceResponse:
        if not await ensure_hot_memory(self.context):
            return ServiceResponse(503, {"error": ERR_HOT_LAYER_NOT_READY})
        memory_ids = body.get("memory_ids", [])
        try:
            bit = int(body.get("bit", 0))
            value = int(body.get("value", 1))
        except (TypeError, ValueError):
            return ServiceResponse(400, {"error": ERR_BIT_VALUE_NOT_INT})
        if not memory_ids:
            return ServiceResponse(400, {"error": ERR_MEMORY_IDS_EMPTY})
        if not (0 <= bit <= PROCESSED_MAX_BIT):
            return ServiceResponse(400, {"error": err_bit_out_of_range()})
        if value not in (0, 1):
            return ServiceResponse(400, {"error": ERR_VALUE_INVALID})
        updated = 0
        failed_ids: list[Any] = []
        for mid in memory_ids:
            try:
                if await asyncio.to_thread(
                    set_processed_bit,
                    mid,
                    bit,
                    value,
                    context=self.context,
                    scope_filter=self._scope_filter(),
                ):
                    updated += 1
                else:
                    self._scope_denied(str(mid), "memories_processed")
                    failed_ids.append(mid)
            except Exception:
                failed_ids.append(mid)
        return ServiceResponse(
            200,
            {
                "success": not failed_ids,
                "bit": bit,
                "value": value,
                "updated": updated,
                "failed": len(failed_ids),
                "failed_ids": failed_ids,
            },
        )

    async def memories_status(self, body: dict[str, Any]) -> ServiceResponse:
        if not await ensure_hot_memory(self.context):
            return ServiceResponse(503, {"error": ERR_HOT_LAYER_NOT_READY})
        memory_ids = body.get("memory_ids", [])
        status = body.get("status", "")
        if not memory_ids:
            return ServiceResponse(400, {"error": ERR_MEMORY_IDS_EMPTY})
        if status not in (
            STATUS_ACTIVE,
            STATUS_SUPERSEDED,
            STATUS_ARCHIVED,
            STATUS_DELETED,
        ):
            return ServiceResponse(
                400,
                {"error": "status must be active, superseded, archived or deleted"},
            )
        try:
            result = await asyncio.to_thread(
                set_memory_status,
                memory_ids,
                status,
                body.get("superseded_by", ""),
                context=self.context,
                scope_filter=self._scope_filter(),
            )
            return ServiceResponse(200, dict(result))
        except Exception as exc:  # noqa: BLE001
            return ServiceResponse(500, {"error": str(exc)})

    async def memories_archive(
        self, method: str, body: dict[str, Any]
    ) -> ServiceResponse:
        if method.upper() == "GET":
            if self.runtime.get_hot_memory() is None:
                await ensure_hot_memory(self.context)
            result = await asyncio.to_thread(
                memory_archive.archive_status,
                self.runtime.get_hot_memory(),
                self._scope_filter(),
            )
            return ServiceResponse(200, dict(result))
        action = str(body.get("action") or "").strip()
        denied = self._admin_denied()
        if denied is not None:
            return denied
        if action not in ("run", "rollback"):
            return ServiceResponse(400, {"error": "action must be run or rollback"})
        if not await ensure_hot_memory(self.context):
            return ServiceResponse(503, {"error": ERR_HOT_LAYER_NOT_READY})
        hot = self.runtime.get_hot_memory()
        if action == "rollback":
            result = await asyncio.to_thread(memory_archive.rollback_relocated, hot)
            status = await asyncio.to_thread(
                memory_archive.archive_status, hot, self._scope_filter()
            )
            code = 200 if result.get("failed", 0) == 0 else 500
            return ServiceResponse(code, {"action": action, **result, **status})
        archived_hot, cold_archived, cold_decayed = await asyncio.to_thread(
            memory_archive.run_archive_sync_impl,
            hot,
            self._cold_client(),
            context=self.context,
        )
        status = await asyncio.to_thread(
            memory_archive.archive_status, hot, self._scope_filter()
        )
        return ServiceResponse(
            200,
            {
                "action": action,
                "archived_hot": archived_hot,
                "cold_archived": cold_archived,
                "cold_decayed": cold_decayed,
                **status,
            },
        )

    def _promotion_principal(self) -> Any:
        from agent_gateway.core.principal import Principal
        from agent_gateway.core.scope import current_principal

        principal = current_principal()
        if principal is not None:
            return principal
        user = str(self.context.user_id or "local")
        return Principal.local(self.context.tenant_id, user)

    async def memories_promote(self, body: dict[str, Any]) -> ServiceResponse:
        from dataclasses import asdict

        from agent_gateway.core.principal import ScopeError
        from agent_gateway.services.memory import promotion

        denied = self._admin_denied()
        if denied is not None:
            return denied
        source = str(body.get("source_scope_id") or "").strip()
        target = str(body.get("target_scope_id") or "").strip()
        raw_ids = body.get("memory_ids")
        if isinstance(raw_ids, str):
            ids = [raw_ids]
        elif isinstance(raw_ids, list):
            ids = [str(item) for item in raw_ids if str(item).strip()]
        else:
            ids = []
        if not source or not target or not ids:
            return ServiceResponse(
                400,
                error_envelope("invalid_request", detail="missing promotion fields"),
            )
        reason = str(body.get("reason") or "")
        try:
            result = await asyncio.to_thread(
                promotion.promote_memories,
                source,
                target,
                ids,
                self._promotion_principal(),
                reason=reason,
                context=self.context,
            )
        except ScopeError as exc:
            status = 400 if exc.code == "scope_invalid" else 403
            return ServiceResponse(status, error_envelope(exc.code, detail=str(exc)))
        payload = asdict(result)
        payload["count"] = result.count
        return ServiceResponse(200, payload)

    async def memory_network_promote(self, body: dict[str, Any]) -> ServiceResponse:
        from agent_gateway.core.principal import ScopeError
        from agent_gateway.services.memory import promotion

        denied = self._admin_denied()
        if denied is not None:
            return denied
        source = str(body.get("source_scope_id") or "").strip()
        target = str(body.get("target_scope_id") or "").strip()
        left = str(body.get("from_neuron") or "").strip()
        right = str(body.get("to_neuron") or "").strip()
        if not source or not target or not left or not right:
            return ServiceResponse(
                400,
                error_envelope("invalid_request", detail="missing promotion fields"),
            )
        try:
            weight = float(body.get("weight", 0.5))
        except (TypeError, ValueError):
            return ServiceResponse(
                400, error_envelope("invalid_request", detail="invalid weight")
            )
        try:
            synapse_id = await asyncio.to_thread(
                promotion.promote_network_edge,
                source,
                target,
                left,
                right,
                self._promotion_principal(),
                network_id=str(body.get("network_id") or ""),
                target_network_id=str(body.get("target_network_id") or ""),
                weight=weight,
                reason=str(body.get("reason") or ""),
            )
        except ScopeError as exc:
            status = 400 if exc.code == "scope_invalid" else 403
            return ServiceResponse(status, error_envelope(exc.code, detail=str(exc)))
        return ServiceResponse(
            200, {"synapse_id": synapse_id, "promoted": bool(synapse_id)}
        )

    async def consolidation_run(self, body: dict[str, Any]) -> ServiceResponse:
        denied = self._admin_denied()
        if denied is not None:
            return denied
        job = str(body.get("job") or "daily")
        now_text = str(body.get("now") or "").strip()
        now = datetime.fromisoformat(now_text) if now_text else datetime.now()
        dry_run = bool(body.get("dry_run", False))
        logger.info(
            "[consolidate] manual run requested: job=%s now=%s dry_run=%s",
            job,
            now.isoformat(),
            dry_run,
        )
        await ensure_hot_memory(self.context)
        result = (
            await consolidate.run_weekly(now=now, dry_run=dry_run, context=self.context)
            if job == "weekly"
            else await consolidate.run_daily(now=now, context=self.context)
        )
        return ServiceResponse(200, {**result, "job": job, "now": now.isoformat()})

    async def retrieval_rebuild(self, body: dict[str, Any]) -> ServiceResponse:
        denied = self._admin_denied()
        if denied is not None:
            return denied
        target = str(body.get("target") or "all")
        layout = self.layout
        model_id = str(body.get("model") or layout.embedder_model)
        hot = self.runtime.get_hot_memory()
        started = rebuild.start(
            target,
            model_id,
            self._cold_client(),
            hot.vector_store if hot is not None else None,
            layout.qdrant_path,
            layout.fastembed_cache_dir,
            context=self.context,
        )
        return ServiceResponse(
            200, {"started": started, "status": rebuild.status(self.context)}
        )

    async def retrieval_rebuild_status(self) -> ServiceResponse:
        return ServiceResponse(200, dict(rebuild.status(self.context)))

    async def retrieval_stats(self, limit: int = 50) -> ServiceResponse:
        scope_filter = self._scope_filter()
        return ServiceResponse(
            200,
            {
                "stats": retrieval_trace.stats(scope_filter=scope_filter),
                "recent": retrieval_trace.public_recent(
                    limit, scope_filter=scope_filter
                ),
            },
        )

    async def retrieval_calibrate(self, body: dict[str, Any]) -> ServiceResponse:
        denied = self._admin_denied()
        if denied is not None:
            return denied
        layout = self.layout
        tag = str(body.get("tag") or layout.embedder_spec.tag)
        await ensure_hot_memory(self.context)
        if body.get("write", True):
            result = await asyncio.to_thread(autocalibrate.run, tag, self.context)
        else:
            measured = await asyncio.to_thread(autocalibrate.measure, self.context)
            result = {"tag": tag, "written": None, **measured}
        return ServiceResponse(200, result)

    async def retrieval_diagnose(self, body: dict[str, Any]) -> ServiceResponse:
        ctx = self.context
        layout = self.layout
        query = str(body.get("query") or "")
        hot = self.runtime.get_hot_memory()
        out: dict[str, Any] = {"query": query, "hot_ready": hot is not None}
        if hot is None:
            return ServiceResponse(200, out)
        store = hot.vector_store
        out["collection"] = getattr(store, "collection_name", "")
        try:
            info = store.client.get_collection(store.collection_name)
            out["points"] = int(info.points_count or 0)
        except Exception as exc:  # noqa: BLE001
            out["collection_error"] = f"{type(exc).__name__}: {exc}"
        vec = await asyncio.to_thread(embed_query, query, layout)
        out["embed_len"] = None if vec is None else len(vec)
        if vec is not None:
            try:
                raw = store.search(
                    query,
                    vec.tolist() if hasattr(vec, "tolist") else vec,
                    top_k=10,
                    filters={"user_id": ctx.user_id},
                )
                out["store_search"] = {
                    "hits": len(raw),
                    "scores": [round(float(h.score), 4) for h in raw[:5]],
                    "scores_truncated": len(raw) > 5,
                }
            except Exception as exc:  # noqa: BLE001
                out["store_search"] = f"{type(exc).__name__}: {exc}"
            try:
                kw = store.keyword_search(
                    query, top_k=10, filters={"user_id": ctx.user_id}
                )
                out["keyword"] = {
                    "enabled": kw is not None,
                    "hits": 0 if kw is None else len(kw),
                }
            except Exception as exc:  # noqa: BLE001
                out["keyword"] = f"{type(exc).__name__}: {exc}"
        try:
            res = hot.search(
                query,
                filters={"user_id": ctx.user_id},
                top_k=10,
                threshold=0.0,
                explain=True,
            )
            rows = (res or {}).get("results") or []
            out["mem0_search"] = len(rows)
            out["rows"] = [
                {
                    "score": round(float(r.get("score") or 0), 4),
                    "semantic": round(
                        float(
                            (r.get("score_details") or {}).get("semantic_score") or 0
                        ),
                        4,
                    ),
                    "archived": (r.get("metadata") or {}).get("archived"),
                    "status": (r.get("metadata") or {}).get("status"),
                }
                for r in rows[:5]
            ]
            out["rows_truncated"] = len(rows) > 5
        except Exception as exc:  # noqa: BLE001
            out["mem0_search"] = f"{type(exc).__name__}: {exc}"
        try:
            from agent_gateway.services.retrieval.gate.thresholds import (
                floors_for as _floors_for,
                override_path,
            )

            out["floors_path"] = str(override_path(ctx))
            out["floors"] = _floors_for(layout.embedder_spec.tag, ctx)
        except Exception as exc:  # noqa: BLE001
            out["floors"] = f"{type(exc).__name__}: {exc}"
        return ServiceResponse(200, out)

    async def memory_schedules(self) -> ServiceResponse:
        schedules = schedule_status.snapshot(self.context)
        try:
            port = cast(
                BackendSchedulerLease,
                create_local_storage(self.context).get("SchedulerLease"),
            )
            raw = port.schedule_status_state(self.context)
            persisted = json.loads(raw) if raw else None
            if isinstance(persisted, dict):
                for name, entry in persisted.items():
                    if isinstance(entry, dict):
                        schedules[str(name)] = entry
        except Exception as exc:  # noqa: BLE001 - status mirror must not break schedules
            logger.warning("schedule status mirror unavailable: %s", exc)
        body = success_envelope(
            schedules=schedules,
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
        return ServiceResponse(200, body)

    async def memory_anchor_summaries(self) -> ServiceResponse:
        runtime = self.refresh_runtime
        allowed_scopes = set(self._scope_filter().readable_scope_ids)
        from agent_gateway.core.scope import legacy_unscoped_visible

        if legacy_unscoped_visible():
            allowed_scopes.add("")
        status = (
            runtime.status(allowed_scopes)
            if runtime is not None
            else anchor_summary_refresh.AnchorSummaryRefreshRuntime().status(
                allowed_scopes
            )
        )
        with bind_scope_filter(self._scope_filter()):
            db_stats = await asyncio.to_thread(anchor_summary_store.db_summary_stats)
        return ServiceResponse(
            200,
            success_envelope(
                queue=status["queue"],
                inflight=status["inflight"],
                db=db_stats,
            ),
        )

    async def memory_snapshot_export(self, body: dict[str, Any]) -> ServiceResponse:
        full_tenant = body.get("scope_ids") == "all" or bool(
            body.get("full_tenant", False)
        )
        if full_tenant:
            denied = self._admin_denied()
            if denied is not None:
                return denied
        target_dir = body.get("target_dir")
        if not isinstance(target_dir, str) or not target_dir.strip():
            return ServiceResponse(
                400,
                error_envelope(ERROR_INVALID_REQUEST, detail="target_dir is required"),
            )
        layout = self.layout
        await ensure_hot_memory(self.context)
        hot = self.runtime.get_hot_memory()
        hot_client = getattr(getattr(hot, "vector_store", None), "client", None)
        scope_filter = None if full_tenant else self._scope_filter()
        try:
            manifest = await asyncio.to_thread(
                memory_snapshot.export_snapshot,
                target_dir.strip(),
                cold_path=layout.qdrant_path,
                hot_path=layout.mem0_qdrant_path,
                cold_client=self._cold_client(),
                hot_client=hot_client,
                batch_size=body.get("batch_size", memory_snapshot.DEFAULT_BATCH_SIZE),
                max_points=body.get("max_points"),
                time_budget_seconds=body.get("time_budget_seconds"),
                context=self.context,
                cold_collections=(layout.cold_collection,)
                if layout.qdrant_remote
                else None,
                hot_collections=(layout.hot_collection,)
                if layout.qdrant_remote
                else None,
                scope_filter=scope_filter,
                full_tenant=full_tenant,
            )
        except memory_snapshot.SnapshotError as exc:
            return ServiceResponse(
                exc.http_status, error_envelope(exc.code, detail=exc.detail)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("snapshot export failed: %s", type(exc).__name__)
            return ServiceResponse(500, error_envelope(ERROR_INTERNAL))
        return ServiceResponse(200, {"ok": True, **manifest})

    async def memory_snapshot_restore(self, body: dict[str, Any]) -> ServiceResponse:
        denied = self._admin_denied()
        if denied is not None:
            return denied
        source_dir = body.get("source_dir")
        if not isinstance(source_dir, str) or not source_dir.strip():
            return ServiceResponse(
                400,
                error_envelope(ERROR_INVALID_REQUEST, detail="source_dir is required"),
            )
        source_dir = source_dir.strip()
        layout = self.layout
        try:
            await asyncio.to_thread(
                memory_snapshot.validate_snapshot,
                source_dir,
                context=self.context,
            )
        except memory_snapshot.SnapshotError as exc:
            return ServiceResponse(
                exc.http_status, error_envelope(exc.code, detail=exc.detail)
            )
        async with self._client_lock:
            with self.runtime.activate():
                self.runtime.release_clients()
                try:
                    result = await asyncio.to_thread(
                        memory_snapshot.restore_snapshot,
                        source_dir,
                        cold_path=layout.qdrant_path,
                        hot_path=layout.mem0_qdrant_path,
                        context=self.context,
                    )
                except memory_snapshot.SnapshotError as exc:
                    self.runtime.reopen_cold(layout)
                    return ServiceResponse(
                        exc.http_status,
                        error_envelope(exc.code, detail=exc.detail),
                    )
                except Exception as exc:  # noqa: BLE001
                    self.runtime.reopen_cold(layout)
                    logger.warning("snapshot restore failed: %s", type(exc).__name__)
                    return ServiceResponse(500, error_envelope(ERROR_INTERNAL))
                self.runtime.reopen_cold(layout)
                reconcile: dict[str, Any] = {}
                try:
                    from agent_gateway.services.memory import projection

                    await ensure_hot_memory(self.context)
                    with self.runtime.activate():
                        reconcile = await asyncio.to_thread(
                            projection.reconcile_once,
                            self.context,
                            limit=1000,
                        )
                except Exception as exc:  # noqa: BLE001 - restore result must stay visible
                    logger.warning(
                        "snapshot restore reconcile failed: %s", type(exc).__name__
                    )
                    reconcile = {"status": "error", "error_code": type(exc).__name__}
                return ServiceResponse(
                    200, {"ok": True, **result, "reconcile": reconcile}
                )

    # ------------------------------------------------------------- maintenance

    async def maintenance_archive(self) -> dict[str, Any]:
        if not await ensure_hot_memory(self.context):
            return {"error": ERR_HOT_LAYER_NOT_READY}
        archived_hot, cold_archived, cold_decayed = await asyncio.to_thread(
            memory_archive.run_archive_sync_impl,
            self.runtime.get_hot_memory(),
            self._cold_client(),
            context=self.context,
        )
        return {
            "hot_archived": archived_hot,
            "cold_archived": cold_archived,
            "cold_decayed": cold_decayed,
        }

    async def maintenance_consolidation(
        self, job: str = "daily", dry_run: bool = False
    ) -> dict[str, Any]:
        await ensure_hot_memory(self.context)
        if job == "weekly":
            return await consolidate.run_weekly(dry_run=dry_run, context=self.context)
        return await consolidate.run_daily(context=self.context)

    async def maintenance_pending_reconcile(self) -> dict[str, Any]:
        try:
            result: dict[str, Any] = await asyncio.to_thread(
                memory_entities.replay_pending_reconciles
            )
        except Exception as exc:  # noqa: BLE001
            return {"pending": 0, "failed": 1, "remaining": -1, "error": str(exc)}
        return result

    async def maintenance_warm_hot(self) -> dict[str, Any]:
        ready = await ensure_hot_memory(self.context)
        return {"ready": bool(ready)}

    async def maintenance_auto_calibrate(self) -> dict[str, Any]:
        from agent_gateway.services.retrieval.gate import thresholds

        tag = self.layout.embedder_spec.tag
        if thresholds.is_calibrated(tag, self.context):
            return {"tag": tag, "skipped": True}
        await ensure_hot_memory(self.context)
        result = await asyncio.to_thread(autocalibrate.run, tag, self.context)
        return {"tag": tag, **dict(result)}

    async def maintenance_anchor_refresh(self) -> dict[str, Any]:
        runtime = self.refresh_runtime
        if runtime is None:
            return {"scheduled": 0, "reason": "refresh_runtime_unavailable"}
        with memory_store.connect() as connection:
            rows = connection.execute(
                "SELECT entity_id, scope_id FROM anchors WHERE status='active'"
            ).fetchall()
        due = await asyncio.to_thread(anchor_summary_store.due_for_schedule)
        grouped: dict[str, list[str]] = {}
        for anchor_id, scope_id in due:
            grouped.setdefault(str(scope_id or ""), []).append(str(anchor_id))
        scheduled = 0
        for scope_id, ids in grouped.items():
            scheduled += await asyncio.to_thread(
                runtime.schedule_access,
                ids,
                trigger="scheduled",
                scope_id=scope_id,
            )
        return {"scheduled": int(scheduled), "anchors": len(rows), "due": len(due)}

    async def maintenance_auto_rejudge(self) -> dict[str, Any]:
        return dict(await anchor_rejudge.run_auto_rejudge())

    async def maintenance_projection_drain(self, limit: int = 100) -> dict[str, Any]:
        return dict(
            await asyncio.to_thread(memory_projection.drain_queue, self.context, limit)
        )

    async def maintenance_projection_reconcile(
        self, limit: int = 500
    ) -> dict[str, Any]:
        return dict(
            await asyncio.to_thread(
                memory_projection.reconcile_once, self.context, limit=limit
            )
        )

    async def maintenance_projection_scan(
        self, limit: int | None = None, pages: int = 5
    ) -> dict[str, Any]:
        if not await ensure_hot_memory(self.context):
            return {"status": "error", "error": ERR_HOT_LAYER_NOT_READY}
        return dict(
            await asyncio.to_thread(
                memory_projection.scan_pages,
                self.context,
                limit=limit,
                pages=pages,
                page_size=512,
            )
        )

    async def maintenance_patch_memory_payload(
        self, body: dict[str, Any]
    ) -> dict[str, Any]:
        repairable = frozenset(
            {
                "importance_source",
                "project",
                "disputed",
                "disputed_by",
                "dispute_reason",
                "disputed_at",
                "title_truncated",
                "status",
                "superseded_by",
                "superseded_at",
            }
        )
        items = body.get("items")
        if not isinstance(items, list) or not items:
            return {"error": "items must be a non-empty list", "updated": 0}
        has_hot = any(
            isinstance(raw, dict) and str(raw.get("layer") or "") == "hot"
            for raw in items
        )
        if has_hot and not await ensure_hot_memory(self.context):
            return {"error": ERR_HOT_LAYER_NOT_READY, "updated": 0}
        hot = self.runtime.get_hot_memory()
        hot_store = getattr(hot, "vector_store", None)
        hot_client = getattr(hot_store, "client", None)
        hot_collection = getattr(
            hot_store, "collection_name", self.layout.hot_collection
        )
        cold_client = self._cold_client()
        updated = 0
        failed: list[dict[str, str]] = []
        for raw in items:
            if not isinstance(raw, dict):
                failed.append({"id": "", "error": "item must be object"})
                continue
            layer = str(raw.get("layer") or "")
            point_id = str(raw.get("point_id") or raw.get("id") or "").strip()
            patch = raw.get("payload")
            if (
                layer not in ("hot", "cold")
                or not point_id
                or not isinstance(patch, dict)
            ):
                failed.append({"id": point_id, "error": "invalid item"})
                continue
            clean = {
                str(key): value
                for key, value in patch.items()
                if str(key) in repairable
            }
            if not clean:
                failed.append({"id": point_id, "error": "no repairable keys"})
                continue
            try:
                if layer == "hot":
                    if hot_client is None:
                        raise RuntimeError(ERR_HOT_LAYER_NOT_READY)
                    target_client = hot_client
                    collection = hot_collection
                else:
                    target_client = cold_client
                    collection = self.layout.cold_collection
                found = await asyncio.to_thread(
                    target_client.retrieve,
                    collection_name=collection,
                    ids=[point_id],
                    with_payload=False,
                    with_vectors=False,
                )
                if not found:
                    failed.append({"id": point_id, "error": "point not found"})
                    continue
                await asyncio.to_thread(
                    target_client.set_payload,
                    collection_name=collection,
                    payload=clean,
                    points=[point_id],
                )
                updated += 1
            except Exception as exc:  # noqa: BLE001 - report per point
                failed.append({"id": point_id, "error": str(exc)})
        return {"updated": updated, "failed": failed}

    async def maintenance_rss_sample(self) -> dict[str, Any]:
        from agent_gateway.services.runtime.scheduler_runtime import rss_peak_mb

        return {"rss_peak_mb": round(rss_peak_mb(), 1)}

    async def maintenance_backup_cleanup(
        self, days: int | None = None
    ) -> dict[str, Any]:
        from agent_gateway.services.memory.backup import cleanup_old_backups

        roots = [self.context.root]
        qdrant_path = config.qdrant_path(self.context)
        if qdrant_path:
            qdrant_dir = Path(qdrant_path).expanduser()
            roots.append(str(qdrant_dir.parent))
        result = cleanup_old_backups(
            roots,
            days=days if days is not None else cleanup_retention_days(self.context),
        )
        from agent_gateway.services.archive.retention import prune_archives

        try:
            pruned = prune_archives(self.context)
            result["archives_pruned"] = int(pruned.get("moved_to_trash", 0))
        except Exception as exc:  # noqa: BLE001 - archive pruning must not break cleanup
            logger.warning(f"archive prune failed: {exc}")
            result["archives_pruned"] = 0
        return result


def _recall_keywords(arguments: dict[str, Any]) -> list[str]:
    raw = arguments.get("keywords")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        legacy = str(arguments.get("query") or "").strip()
        return [legacy] if legacy else []
    return [str(term).strip() for term in raw if str(term).strip()]


def _recall_dimensions(
    arguments: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    filters = {
        "project": dimension_text(arguments.get("project")),
        "ticket": dimension_text(arguments.get("ticket")),
        "language": enum_value(arguments.get("language"), LANGUAGE_TYPES),
    }
    boost = {
        "subsystem": dimension_text(arguments.get("subsystem")),
        "task": dimension_text(arguments.get("task")),
        "task_type": enum_value(arguments.get("task_type"), MEMORY_TASK_TYPES),
        "narrative_role": enum_value(arguments.get("role"), MEMORY_ROLES),
        "session_id": dimension_text(arguments.get("session_id")),
    }
    return (
        {key: value for key, value in filters.items() if value},
        {key: value for key, value in boost.items() if value},
    )


def _recall_rerank_enabled() -> bool:
    value = os.environ.get("RECALL_RERANK", "1").strip().lower()
    return value not in ("", "0", "false", "off")


def _bound_catch_up_results(
    results: list[dict[str, Any]], max_chars: int
) -> tuple[list[dict[str, Any]], bool, int]:
    if max_chars <= 0:
        return results, False, 0
    kept: list[dict[str, Any]] = []
    used = 0
    for item in results:
        encoded = _dumps(item)
        if used + len(encoded) <= max_chars:
            kept.append(item)
            used += len(encoded)
            continue
        if not kept:
            trimmed = dict(item)
            content = trimmed.get("content")
            if isinstance(content, str):
                keep = len(content)
                while keep > 0:
                    trimmed["content"] = content[:keep]
                    trimmed["content_truncated"] = True
                    if len(_dumps(trimmed)) <= max_chars:
                        break
                    keep //= 2
                if len(_dumps(trimmed)) > max_chars:
                    trimmed["content"] = ""
            kept.append(trimmed)
            used = len(_dumps(trimmed))
        return kept, True, used
    return kept, False, used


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


def _cold_point(point_id: str, vec: list[float], payload: dict[str, Any]) -> Any:
    from qdrant_client.models import PointStruct

    return PointStruct(id=point_id, vector=vec, payload=payload)
