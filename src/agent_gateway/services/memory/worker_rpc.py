"""Internal RPC method table for the memory worker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.server import IpcDispatcher

if TYPE_CHECKING:
    from agent_gateway.services.memory.service import MemoryService

ServiceLookup = Callable[[TenantContext], "MemoryService"]
HealthProvider = Callable[[TenantContext], dict[str, Any]]
StatusProvider = Callable[[TenantContext], dict[str, Any]]


class _ActiveService:
    """Proxy that binds the tenant runtime around each async service call."""

    def __init__(
        self,
        service: Any,
        *,
        context: TenantContext | None = None,
        maintenance: bool = False,
    ) -> None:
        self._service = service
        self._context = context
        self._maintenance = maintenance

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._service, name)
        if not callable(attr):
            return attr

        async def _run(*args: Any, **kwargs: Any) -> Any:
            async with self._service.active():
                if self._maintenance and self._context is not None:
                    from agent_gateway.core.principal import ScopeRef
                    from agent_gateway.core.scope import (
                        bind_identity,
                        current_principal,
                        tenant_wide_scope_filter,
                    )

                    wide = tenant_wide_scope_filter(self._context)
                    scope_ref = ScopeRef(self._context.tenant_id, wide.active_scope_id)
                    with bind_identity(current_principal(), scope_ref, wide):
                        return await attr(*args, **kwargs)
                return await attr(*args, **kwargs)

        return _run


TOOL_METHODS: dict[str, str] = {
    "tool.remember": "remember",
    "tool.remember_batch": "remember_batch",
    "tool.forget": "forget",
    "tool.set_memory_processed": "set_memory_processed",
    "tool.recall": "recall",
    "tool.catch_up": "catch_up",
    "tool.memory_get": "memory_get",
    "tool.memory_graph": "memory_graph",
    "tool.memory_expand": "memory_expand",
    "tool.anchor_get": "anchor_get",
    "tool.anchor_list": "anchor_list",
    "tool.project_lookup": "project_lookup",
    "tool.project_impact": "project_impact",
}


def _tool_arguments(params: dict[str, Any]) -> dict[str, Any]:
    raw = params.get("arguments")
    if isinstance(raw, dict):
        return raw
    return params


def _body(params: dict[str, Any]) -> dict[str, Any]:
    raw = params.get("body")
    if isinstance(raw, dict):
        return raw
    return {}


def _query(params: dict[str, Any]) -> dict[str, Any]:
    raw = params.get("query")
    if isinstance(raw, dict):
        return raw
    return {}


def _response(result: Any) -> dict[str, Any]:
    return {
        "status_code": int(result.status_code),
        "body": result.body,
        "headers": result.headers,
    }


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def register_memory_methods(
    dispatcher: IpcDispatcher,
    raw_lookup: ServiceLookup,
    health: HealthProvider,
    status: StatusProvider,
) -> None:
    def lookup(context: TenantContext) -> Any:
        return _ActiveService(raw_lookup(context))

    def maintenance_lookup(context: TenantContext) -> Any:
        return _ActiveService(raw_lookup(context), context=context, maintenance=True)

    async def _health(
        context: TenantContext, _params: dict[str, Any], _progress: Any
    ) -> dict[str, Any]:
        result: dict[str, Any] = health(context)
        return result

    async def _status(
        context: TenantContext, _params: dict[str, Any], _progress: Any
    ) -> dict[str, Any]:
        result: dict[str, Any] = status(context)
        return result

    async def _service_health(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        result: dict[str, Any] = await lookup(context).health()
        return result

    async def _service_status(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        result: dict[str, Any] = await lookup(context).status()
        return result

    dispatcher.register("health", _health)
    dispatcher.register("status", _status)
    dispatcher.register("service.health", _service_health)
    dispatcher.register("service.status", _service_status)

    for method, tool_name in TOOL_METHODS.items():

        async def _tool(
            context: TenantContext,
            params: dict[str, Any],
            _progress: Any,
            name: str = tool_name,
        ) -> Any:
            service = lookup(context)
            return await service.call_tool(name, _tool_arguments(params))

        dispatcher.register(method, _tool)

    async def _add_knowledge(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memory_add_knowledge(_body(params)))

    async def _recent(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        query = _query(params)
        return _response(
            await lookup(context).memories_recent(
                str(query.get("since") or params.get("since") or ""),
                _int(query.get("limit", params.get("limit", 200)), 200),
                _int(query.get("offset", params.get("offset", 0)), 0),
            )
        )

    async def _processed(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memories_processed(_body(params)))

    async def _status_change(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memories_status(_body(params)))

    async def _archive(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        method = str(params.get("method") or "POST")
        return _response(await lookup(context).memories_archive(method, _body(params)))

    async def _consolidation(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).consolidation_run(_body(params)))

    async def _rebuild(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).retrieval_rebuild(_body(params)))

    async def _rebuild_status(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).retrieval_rebuild_status())

    async def _stats(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        query = _query(params)
        limit = _int(query.get("limit", params.get("limit", 50)), 50)
        return _response(await lookup(context).retrieval_stats(limit))

    async def _calibrate(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).retrieval_calibrate(_body(params)))

    async def _diagnose(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).retrieval_diagnose(_body(params)))

    async def _schedules(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memory_schedules())

    async def _anchor_summaries(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memory_anchor_summaries())

    async def _promote(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memories_promote(_body(params)))

    async def _network_promote(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memory_network_promote(_body(params)))

    async def _snapshot_export(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memory_snapshot_export(_body(params)))

    async def _snapshot_restore(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return _response(await lookup(context).memory_snapshot_restore(_body(params)))

    rest_handlers: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
        "rest.memory.add_knowledge": _add_knowledge,
        "rest.memories.recent": _recent,
        "rest.memories.processed": _processed,
        "rest.memories.status": _status_change,
        "rest.memories.archive": _archive,
        "rest.memories.promote": _promote,
        "rest.memory.network_promote": _network_promote,
        "rest.consolidation.run": _consolidation,
        "rest.retrieval.rebuild": _rebuild,
        "rest.retrieval.rebuild_status": _rebuild_status,
        "rest.retrieval.stats": _stats,
        "rest.retrieval.calibrate": _calibrate,
        "rest.retrieval.diagnose": _diagnose,
        "rest.memory.schedules": _schedules,
        "rest.memory.anchor_summaries": _anchor_summaries,
        "rest.memory.snapshot_export": _snapshot_export,
        "rest.memory.snapshot_restore": _snapshot_restore,
    }
    for method, handler in rest_handlers.items():
        dispatcher.register(method, handler)

    async def _result(value: Any) -> dict[str, Any]:
        result: dict[str, Any] = await value
        return result

    async def _archive_job(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(maintenance_lookup(context).maintenance_archive())

    async def _consolidation_job(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(
            maintenance_lookup(context).maintenance_consolidation(
                str(params.get("job") or "daily"), bool(params.get("dry_run", False))
            )
        )

    async def _pending_reconcile(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(
            maintenance_lookup(context).maintenance_pending_reconcile()
        )

    async def _warm_hot(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(maintenance_lookup(context).maintenance_warm_hot())

    async def _auto_calibrate(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(maintenance_lookup(context).maintenance_auto_calibrate())

    async def _anchor_refresh(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(maintenance_lookup(context).maintenance_anchor_refresh())

    async def _auto_rejudge(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(maintenance_lookup(context).maintenance_auto_rejudge())

    async def _drain(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(
            maintenance_lookup(context).maintenance_projection_drain(
                _int(params.get("limit", 100), 100)
            )
        )

    async def _scan(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        raw_limit = params.get("limit")
        limit = int(raw_limit) if isinstance(raw_limit, (int, float)) else None
        pages = _int(params.get("pages", 5), 5)
        return await _result(
            maintenance_lookup(context).maintenance_projection_scan(limit, pages=pages)
        )

    async def _reconcile(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(
            maintenance_lookup(context).maintenance_projection_reconcile(
                _int(params.get("limit", 500), 500)
            )
        )

    async def _patch_payload(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(
            maintenance_lookup(context).maintenance_patch_memory_payload(params)
        )

    async def _rss_sample(
        context: TenantContext, _params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        return await _result(maintenance_lookup(context).maintenance_rss_sample())

    async def _backup_cleanup(
        context: TenantContext, params: dict[str, Any], _p: Any
    ) -> dict[str, Any]:
        raw = params.get("days")
        return await _result(
            maintenance_lookup(context).maintenance_backup_cleanup(
                days=int(raw) if raw is not None else None
            )
        )

    maintenance_handlers: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
        "maintenance.archive": _archive_job,
        "maintenance.consolidation": _consolidation_job,
        "maintenance.pending_reconcile": _pending_reconcile,
        "maintenance.warm_hot": _warm_hot,
        "maintenance.auto_calibrate": _auto_calibrate,
        "maintenance.anchor_refresh": _anchor_refresh,
        "maintenance.auto_rejudge": _auto_rejudge,
        "maintenance.projection_drain": _drain,
        "maintenance.projection_reconcile": _reconcile,
        "maintenance.projection_scan": _scan,
        "maintenance.patch_memory_payload": _patch_payload,
        "maintenance.rss_sample": _rss_sample,
        "maintenance.backup_cleanup": _backup_cleanup,
    }
    for method, handler in maintenance_handlers.items():
        dispatcher.register(method, handler)
