"""gateway-edge ASGI application: tenant resolution, routing and security."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_gateway.core import config as gateway_config
from agent_gateway.core.auth import (
    AuthError,
    authenticate_request_with_context,
    missing_token_error,
)
from agent_gateway.core.conventions import (
    DEFAULT_EDGE_PORT,
    ERROR_INVALID_TOKEN,
    HEALTH_STATUS_OK,
    MCP_SERVICE_NAME,
    error_envelope,
    format_utc_timestamp,
)
from agent_gateway.core.log_utils import log_unattributed, setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import Principal, ScopeError
from agent_gateway.core.scope import bind_identity, resolve_scope, scope_filter_for
from agent_gateway.core.tenant import (
    LocalTenantResolver,
    RequestContext,
    TenantContext,
    TenantError,
    TenantResolver,
    bind_tenant_context,
)
from agent_gateway.services.edge import routes as edge_routes
from agent_gateway.services.edge.mesh_runtime import MeshRuntime
from agent_gateway.services.edge.worker_client import MemoryWorkerClient
from agent_gateway.services.rest.routes import (
    REST_ROUTES,
    build_memory_rest_routes,
    health_route,
    runtime_metrics_route,
    runtime_status_route,
)

logger = setup_logging("server")

TENANT_ID_HEADER = "x-tenant-id"
TENANT_ROOT_HEADER = "x-tenant-root"


def _header(scope: Scope, name: str) -> str | None:
    headers = scope.get("headers") or []
    for key, value in headers:
        if key.decode("latin-1").lower() == name:
            text = value.decode("latin-1").strip()
            return str(text)
    return None


def _request_context(scope: Scope) -> RequestContext:
    return RequestContext(
        tenant_id=_header(scope, TENANT_ID_HEADER) or None,
        user_id=None,
        root=_header(scope, TENANT_ROOT_HEADER) or None,
        request_id=_header(scope, "x-request-id") or "",
        trace_id=_header(scope, "x-trace-id") or "",
    )


class EdgeApplication:
    """Resolves tenant per request and dispatches to secured tenant apps."""

    def __init__(
        self,
        main_app: ASGIApp,
        *,
        memory_client: Any | None = None,
        scheduler_client: Any | None = None,
        resolver: TenantResolver | None = None,
        mesh_runtime: MeshRuntime | None = None,
        bind_host: str | None = None,
        port: int | None = None,
        enforce_security: bool = True,
        allowed_hosts: list[str] | None = None,
        allowed_origins: list[str] | None = None,
    ) -> None:
        self.main_app = main_app
        self.memory_client = memory_client or MemoryWorkerClient()
        self.scheduler_client = scheduler_client
        self.resolver: TenantResolver = resolver or LocalTenantResolver()
        self.mesh_runtime = mesh_runtime or MeshRuntime()
        self.bind_host = bind_host
        self.port = port
        self.enforce_security = enforce_security
        self.static_allowed_hosts = allowed_hosts
        self.static_allowed_origins = allowed_origins
        self._secured_apps: dict[tuple[Any, ...], ASGIApp] = {}
        self._mesh_apps: dict[tuple[Any, ...], ASGIApp] = {}
        self._security: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _bind_host(self, context: TenantContext) -> str:
        if self.bind_host is not None:
            return self.bind_host
        return str(
            gateway_config.raw("server.mcp.bind", "127.0.0.1", context=context)
            or "127.0.0.1"
        )

    def _port(self, context: TenantContext) -> int:
        if self.port is not None:
            return int(self.port)
        import os

        raw = os.environ.get("MCP_PORT") or str(
            gateway_config.raw("server.mcp.port", DEFAULT_EDGE_PORT, context=context)
            or DEFAULT_EDGE_PORT
        )
        try:
            return int(raw)
        except ValueError:
            return DEFAULT_EDGE_PORT

    def security_for(self, context: TenantContext) -> dict[str, Any]:
        bind_host = self._bind_host(context)
        port = self._port(context)
        fingerprint = edge_routes.security_fingerprint(context, bind_host, port)
        key = (
            *fingerprint,
            tuple(self.static_allowed_hosts or ()),
            tuple(self.static_allowed_origins or ()),
        )
        cached = self._security.get(key)
        if cached is not None:
            return cached
        security = edge_routes.tenant_security(context, bind_host, port)
        if self.static_allowed_hosts is not None:
            security["allowed_hosts"] = list(self.static_allowed_hosts)
        if self.static_allowed_origins is not None:
            security["allowed_origins"] = list(self.static_allowed_origins)
        security["fingerprint"] = fingerprint
        # Drop stale security caches for this tenant root.
        for old_key in [
            item
            for item in self._security
            if len(item) >= 2 and item[:2] == fingerprint[:2] and item != key
        ]:
            self._security.pop(old_key, None)
        self._security[key] = security
        return security

    def _secured_main(self, context: TenantContext) -> ASGIApp:
        security = self.security_for(context)
        key = (
            context.tenant_id,
            tuple(security["allowed_hosts"]),
            tuple(security["allowed_origins"]),
        )
        app = self._secured_apps.get(key)
        if app is None:
            if self.enforce_security:
                app = edge_routes.security_wrapper(
                    self.main_app,
                    security["allowed_hosts"],
                    security["allowed_origins"],
                )
            else:
                app = self.main_app
            self._secured_apps[key] = app
        return app

    def _mesh_app(self, context: TenantContext) -> ASGIApp | None:
        entry = self.mesh_runtime.entry(context)
        if entry is None:
            return None
        security = self.security_for(context)
        key = (
            context.tenant_id,
            context.root,
            security["token"],
            security.get("fingerprint") or (),
            entry.fingerprint,
            entry.settings.gateway_id,
            str(entry.settings.data_dir),
            security["advertised"],
            tuple(security["allowed_hosts"]),
            tuple(security["allowed_origins"]),
        )
        app = self._mesh_apps.get(key)
        if app is None:
            built = edge_routes.mesh_route_app(
                self.mesh_runtime,
                context,
                self._bind_host(context),
                self._port(context),
            )
            if built is None:
                return None
            app = built
            self._mesh_apps[key] = app
        return app

    async def _resolve(
        self, scope: Scope, *, authenticate: bool
    ) -> tuple[TenantContext, Principal | None]:
        request = _request_context(scope)
        if not authenticate:
            base_context = getattr(self.resolver, "base_context", None)
            if callable(base_context):
                context = await asyncio.to_thread(
                    base_context, request.tenant_id, request.root
                )
            else:
                context = await asyncio.to_thread(self.resolver.resolve, request)
            return context, None

        def load(hint: str | None) -> TenantContext:
            tenant_id = hint or request.tenant_id
            base_context = getattr(self.resolver, "base_context", None)
            if callable(base_context):
                resolved_context: TenantContext = base_context(tenant_id, request.root)
                return resolved_context
            return self.resolver.resolve(
                RequestContext(
                    tenant_id=tenant_id,
                    user_id=request.user_id,
                    root=request.root,
                    request_id=request.request_id,
                    trace_id=request.trace_id,
                )
            )

        try:
            context, principal = await asyncio.to_thread(
                authenticate_request_with_context, scope, load
            )
        except TenantError:
            raw_auth = _header(scope, "authorization") or ""
            scheme, _, token = raw_auth.partition(" ")
            has_bearer = scheme.lower() == "bearer" and bool(token.strip())
            if not has_bearer and self._public_health_enabled():
                raise missing_token_error(request.tenant_id or "") from None
            raise
        validator = getattr(self.resolver, "validate_principal", None)
        if callable(validator):
            await asyncio.to_thread(validator, context, principal)
        return context, principal

    async def _send_error(
        self, scope: Scope, receive: Receive, send: Send, code: str, detail: str
    ) -> None:
        status = 404 if code == "mesh_disabled" else 400
        response = JSONResponse(error_envelope(code, detail=detail), status_code=status)
        await response(scope, receive, send)

    def _public_health_enabled(self) -> bool:
        contexts = getattr(self.resolver, "contexts", ()) or ()
        for context in contexts:
            try:
                if gateway_config.auth_mode(context) == "jwt":
                    return True
            except Exception:  # noqa: BLE001 - unresolved context stays protected
                continue
        return False

    def _is_public_health(self, scope: Scope, path: str) -> bool:
        if scope.get("type") != "http" or path != "/health":
            return False
        if str(scope.get("method") or "GET").upper() != "GET":
            return False
        if _header(scope, "authorization"):
            return False
        return self._public_health_enabled()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.main_app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        mesh_path = edge_routes.is_mesh_path(path)
        if self._is_public_health(scope, path):
            payload = {
                "status": HEALTH_STATUS_OK,
                "service": MCP_SERVICE_NAME,
                "ready": True,
                "components": {"gateway_edge": {"status": HEALTH_STATUS_OK}},
            }
            await JSONResponse(payload)(scope, receive, send)
            return
        principal: Principal | None = None
        try:
            context, principal = await self._resolve(scope, authenticate=not mesh_path)
        except AuthError as exc:
            if kind in ("http", "websocket"):
                status = 400 if exc.code == "invalid_request" else 401
                response = JSONResponse(error_envelope(exc.code), status_code=status)
                await response(scope, receive, send)
                return
            raise
        except ScopeError:
            if kind in ("http", "websocket"):
                response = JSONResponse(
                    error_envelope(ERROR_INVALID_TOKEN), status_code=401
                )
                await response(scope, receive, send)
                return
            raise
        except TenantError as exc:
            if kind in ("http", "websocket"):
                status = 401 if exc.code == "unauthorized" else 400
                detail = str(exc) if exc.code == "tenant_invalid" else ""
                response = JSONResponse(
                    error_envelope(exc.code, detail=detail), status_code=status
                )
                await response(scope, receive, send)
                return
            raise
        except Exception as exc:  # noqa: BLE001
            log_unattributed(
                logger,
                logging.WARNING,
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": Event.TENANT_RESOLUTION_FAILED,
                        "event": Event.TENANT_RESOLUTION_FAILED,
                        "error": type(exc).__name__,
                        "tenant_id": "",
                        "user_id": "",
                        "scope_id": "",
                        "agent_id": "",
                    },
                    ensure_ascii=False,
                ),
            )
            if kind in ("http", "websocket"):
                response = JSONResponse(
                    error_envelope("tenant_invalid"), status_code=400
                )
                await response(scope, receive, send)
                return
            raise
        scope_ref = None
        scope_filter = None
        if principal is not None:
            try:
                from agent_gateway.services.memory import store as memory_store

                with bind_tenant_context(context):
                    with memory_store.connect() as connection:
                        scope_filter = scope_filter_for(
                            principal, "authorized", connection
                        )
                        scope_ref = resolve_scope(
                            principal, scope_filter.active_scope_id, connection
                        )
            except ScopeError:
                if kind in ("http", "websocket"):
                    response = JSONResponse(
                        error_envelope(ERROR_INVALID_TOKEN), status_code=401
                    )
                    await response(scope, receive, send)
                    return
                raise
        with (
            bind_tenant_context(context),
            bind_identity(principal, scope_ref, scope_filter),
            self.mesh_runtime.bind(context),
        ):
            state = scope.setdefault("state", {})
            if isinstance(state, dict):
                state["tenant"] = context
                if principal is not None:
                    state["principal"] = principal
                    state["scope"] = scope_ref
            if mesh_path:
                mesh_app = self._mesh_app(context)
                if mesh_app is None:
                    if kind == "http":
                        await self._send_error(
                            scope, receive, send, "mesh_disabled", ""
                        )
                        return
                    raise RuntimeError("mesh disabled")
                await mesh_app(scope, receive, send)
                return
            await self._secured_main(context)(scope, receive, send)

    async def close(self) -> None:
        self.mesh_runtime.close()
        self._secured_apps.clear()
        self._mesh_apps.clear()
        close = getattr(self.memory_client, "close", None)
        if close is not None:
            await close()
        if self.scheduler_client is not None:
            close_scheduler = getattr(self.scheduler_client, "close", None)
            if close_scheduler is not None:
                await close_scheduler()


def _mcp_routes(
    memory_client: Any, scheduler_client: Any | None, rest_app: Starlette | None
) -> Starlette:
    mcp = edge_routes.create_mcp_server(memory_client)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = mcp.streamable_http_app(
        streamable_http_path="/",
        json_response=False,
        stateless_http=True,
        transport_security=security,
        host="127.0.0.1",
    )
    existing = list(app.router.routes)
    root = next(
        route for route in existing if isinstance(route, Route) and route.path == "/"
    )
    prefix: list[Any] = [
        health_route(memory_client, scheduler_client),
        runtime_status_route(memory_client, scheduler_client),
        runtime_metrics_route(memory_client, scheduler_client),
        *REST_ROUTES,
        *build_memory_rest_routes(),
    ]
    if rest_app is not None:
        prefix = [*rest_app.routes, *prefix]
    app.router.routes = [*prefix, *existing, Route("/mcp", endpoint=root.endpoint)]
    app.state.memory_client = memory_client
    app.state.scheduler_client = scheduler_client
    return app


def build_asgi(
    rest_app: Starlette | None = None,
    *,
    memory_client: Any | None = None,
    scheduler_client: Any | None = None,
    resolver: TenantResolver | None = None,
    mesh_runtime: MeshRuntime | None = None,
    bind_host: str | None = None,
    port: int | None = None,
    enforce_security: bool = True,
    allow_remote: bool = False,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> EdgeApplication:
    del allow_remote
    client = memory_client or MemoryWorkerClient()
    main_app = _mcp_routes(client, scheduler_client, rest_app)
    return EdgeApplication(
        main_app,
        memory_client=client,
        scheduler_client=scheduler_client,
        resolver=resolver,
        mesh_runtime=mesh_runtime,
        bind_host=bind_host,
        port=port,
        enforce_security=enforce_security,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def build_mcp_server(memory_client: Any | None = None) -> Any:
    """Build the edge MCP server without assembling HTTP routes (tests/contracts)."""
    return edge_routes.create_mcp_server(memory_client or MemoryWorkerClient())


def tenant_contexts_from_env() -> list[TenantContext]:
    """Optional multi-tenant edge deployment list from tenant env."""
    from agent_gateway.core.tenant import tenant_contexts_from_env as _load

    return _load()
