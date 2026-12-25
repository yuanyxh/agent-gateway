"""gateway-edge process entry: external MCP/REST/Mesh over uvicorn."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from typing import Any

import uvicorn

from agent_gateway.core import config as gateway_config
from agent_gateway.core import daemon
from agent_gateway.core.auth import AuthConfigError, AuthError, load_auth_config
from agent_gateway.core.conventions import (
    ERROR_INVALID_REQUEST,
    ERROR_UNAUTHORIZED,
    PACKAGE_NAME,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import (
    LOCAL_TENANT_ID,
    LocalTenantResolver,
    StaticTenantResolver,
    TenantContext,
    TenantError,
)
from agent_gateway.services.mesh import settings as mesh_settings
from agent_gateway.services.edge.app import (
    EdgeApplication,
    build_asgi,
    tenant_contexts_from_env,
)
from agent_gateway.services.edge.routes import (
    _warn_dead_letters_if_needed,
)
from agent_gateway.services.edge.worker_client import (
    MemoryWorkerClient,
    SchedulerWorkerClient,
)

logger = setup_logging("server")

SERVICE_NAME = "gateway-edge"
VERSION = PACKAGE_NAME
_LOOPBACK_BIND = frozenset({"127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"})


def _contexts_from_resolver(resolver: Any) -> list[TenantContext]:
    if resolver is None:
        return []
    contexts = getattr(resolver, "contexts", None)
    if contexts:
        return list(contexts)
    local_context = getattr(resolver, "local_context", None)
    if callable(local_context):
        return [local_context()]
    return []


def _effective_contexts(
    resolver: Any, contexts: list[TenantContext] | None
) -> list[TenantContext]:
    if contexts is not None:
        return list(contexts)
    extracted = _contexts_from_resolver(resolver)
    if extracted:
        return extracted
    env_contexts = tenant_contexts_from_env()
    return env_contexts or [TenantContext.default_local()]


def validate_tenant_security(
    contexts: list[TenantContext] | None = None,
    *,
    bind_host: str | None = None,
    port: int | None = None,
) -> None:
    """Reject insecure or conflicting tenant deployments before binding."""
    selected = contexts if contexts else [TenantContext.default_local()]
    gateway_ids: dict[str, str] = {}
    ports: set[str] = set()
    hosts: set[str] = set()
    env_port = (os.environ.get("MCP_PORT") or "").strip()
    for context in selected:
        raw_mode = gateway_config.raw("server.auth.mode", None, context=context)
        if raw_mode is None or raw_mode == "":
            if context.tenant_id != LOCAL_TENANT_ID:
                raise AuthConfigError(
                    "server.auth.mode is required for named tenants",
                    code=ERROR_UNAUTHORIZED,
                )
            mode = "local"
        else:
            mode = str(raw_mode).strip().lower()
            if mode not in ("local", "jwt"):
                raise AuthConfigError(
                    "server.auth.mode must be local or jwt",
                    code=ERROR_UNAUTHORIZED,
                )
        if mode == "jwt":
            load_auth_config(context)
        else:
            host = (
                bind_host
                if bind_host is not None
                else str(
                    gateway_config.raw("server.mcp.bind", "127.0.0.1", context=context)
                    or "127.0.0.1"
                )
            )
            if host not in _LOOPBACK_BIND:
                raise AuthConfigError(
                    "local auth mode requires a loopback bind host",
                    code=ERROR_UNAUTHORIZED,
                )
        if bind_host is None:
            hosts.add(_bind_host(context))
        resolved_mesh = mesh_settings.load(True, context)
        if resolved_mesh is not None:
            owner = gateway_ids.get(resolved_mesh.gateway_id)
            if owner is not None and owner != context.tenant_id:
                raise AuthConfigError(
                    f"duplicate mesh gatewayId: {resolved_mesh.gateway_id}",
                    code=ERROR_INVALID_REQUEST,
                )
            gateway_ids[resolved_mesh.gateway_id] = context.tenant_id
        if port is None and not env_port:
            raw_port = gateway_config.raw("server.mcp.port", None, context=context)
            if isinstance(raw_port, (int, float, str)) and str(raw_port).strip():
                ports.add(str(raw_port).strip())
    if len(hosts) > 1:
        raise AuthConfigError(
            "conflicting server.mcp.bind across tenants",
            code=ERROR_INVALID_REQUEST,
        )
    if len(ports) > 1:
        raise AuthConfigError(
            "conflicting server.mcp.port across tenants",
            code=ERROR_INVALID_REQUEST,
        )


def _port(context: TenantContext) -> int:
    raw = os.environ.get("MCP_PORT") or str(
        gateway_config.raw("server.mcp.port", 9001, context=context) or 9001
    )
    try:
        return int(raw)
    except ValueError:
        return 9001


def _bind_host(context: TenantContext) -> str:
    return str(
        gateway_config.raw("server.mcp.bind", "127.0.0.1", context=context)
        or "127.0.0.1"
    )


def build_edge_application(
    *,
    memory_client: Any | None = None,
    scheduler_client: Any | None = None,
    resolver: Any | None = None,
    contexts: list[TenantContext] | None = None,
    bind_host: str | None = None,
    port: int | None = None,
) -> EdgeApplication:
    raw_selected = contexts if contexts is not None else tenant_contexts_from_env()
    resolved: Any
    if resolver is not None:
        resolved = resolver
    elif raw_selected:
        resolved = StaticTenantResolver(raw_selected)
    else:
        resolved = LocalTenantResolver()
    selected = _effective_contexts(resolved, contexts)
    local = selected[0] if selected else TenantContext.default_local()
    validate_tenant_security(selected, bind_host=bind_host, port=port)
    return build_asgi(
        memory_client=memory_client or MemoryWorkerClient(),
        scheduler_client=scheduler_client or SchedulerWorkerClient(),
        resolver=resolved,
        bind_host=bind_host if bind_host is not None else _bind_host(local),
        port=port if port is not None else _port(local),
        enforce_security=True,
    )


async def serve(
    *,
    resolver: Any | None = None,
    contexts: list[TenantContext] | None = None,
    memory_client: Any | None = None,
    scheduler_client: Any | None = None,
    bind_host: str | None = None,
    port: int | None = None,
    stop_event: asyncio.Event | None = None,
    ready_event: asyncio.Event | None = None,
) -> int:
    try:
        app = build_edge_application(
            memory_client=memory_client,
            scheduler_client=scheduler_client,
            resolver=resolver,
            contexts=contexts,
            bind_host=bind_host,
            port=port,
        )
    except (TenantError, AuthError, ValueError, json.JSONDecodeError) as exc:
        error_code = getattr(exc, "code", "tenant_invalid")
        logger.error(
            json.dumps(
                {
                    "event": "startup_failed",
                    "role": SERVICE_NAME,
                    "error_code": error_code,
                    "error": str(exc),
                }
            )
        )
        return 2
    selected = _effective_contexts(resolver, contexts)
    local = selected[0] if selected else TenantContext.default_local()
    host = app.bind_host or _bind_host(local)
    listen_port = app.port or _port(local)
    if host not in _LOOPBACK_BIND and mesh_settings.load(True, local) is not None:
        token = app.security_for(local)["token"]
        if not token:
            logger.error(
                json.dumps(
                    {
                        "event": "startup_failed",
                        "role": SERVICE_NAME,
                        "error_code": "unauthorized",
                        "error": "server.mesh.token is required for non-loopback bind",
                    }
                )
            )
            return 1
    try:
        _warn_dead_letters_if_needed()
    except Exception:
        pass
    config = uvicorn.Config(
        app,
        host=host,
        port=listen_port,
        log_level="info",
        timeout_graceful_shutdown=2,
        proxy_headers=False,
        server_header=False,
    )
    server = uvicorn.Server(config)
    stop = stop_event or asyncio.Event()
    task = asyncio.create_task(server.serve())
    if stop_event is not None:
        asyncio.create_task(_bridge_stop(stop, server, task))
    try:
        while not server.started and not task.done():
            await asyncio.sleep(0.02)
        if task.done():
            await app.close()
            return 1
        daemon.write_state_for(
            SERVICE_NAME,
            local,
            port=listen_port,
            host=host,
            version=VERSION,
            ready=True,
        )
        if ready_event is not None:
            ready_event.set()
        await stop.wait()
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        daemon.clear_state_for(SERVICE_NAME, local)
        await app.close()
    return 0


async def _bridge_stop(
    stop: asyncio.Event, server: uvicorn.Server, task: asyncio.Task[Any]
) -> None:
    await stop.wait()
    server.should_exit = True
    await asyncio.gather(task, return_exceptions=True)


async def run_server() -> None:
    await serve()


def main() -> int:
    os.environ["GATEWAY_LOG_ROLE"] = SERVICE_NAME
    try:
        contexts = tenant_contexts_from_env()
        os.environ["GATEWAY_TENANT_ID"] = (
            contexts[0].tenant_id
            if len(contexts) == 1
            else ("multi" if contexts else "local")
        )
        if contexts:
            resolver: Any = StaticTenantResolver(contexts)
        else:
            resolver = LocalTenantResolver()
    except (TenantError, ValueError, json.JSONDecodeError) as exc:
        logger.error(
            json.dumps(
                {
                    "event": "tenant_invalid",
                    "role": SERVICE_NAME,
                    "error_code": "tenant_invalid",
                    "error": str(exc),
                }
            )
        )
        return 2
    stop = asyncio.Event()
    loop: asyncio.AbstractEventLoop | None = None

    async def runner() -> int:
        nonlocal loop
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        return await serve(resolver=resolver, contexts=contexts, stop_event=stop)

    try:
        return asyncio.run(runner())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
