"""Edge tool handlers, security helpers and per-tenant routing support."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import socket
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.types import TextContent

from agent_gateway.core import config as gateway_config
from agent_gateway.core.conventions import MCP_SERVICE_NAME
from agent_gateway.core import trace_context
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.ipc.protocol import RpcProgress, RpcResponse
from agent_gateway.services.protocol.args import int_arg
from agent_gateway.services.protocol.skills import (
    SKILL_SKIP_DIRS,
    find_skill_dir,
    register_skill_tools,
)
from agent_gateway.services.protocol.tool_registration import register_tools
from agent_gateway.services.protocol.tool_schema import (
    DEFAULT_WEBSEARCH_FETCH_TOP,
    DEFAULT_WEBSEARCH_LIMIT,
    DEFAULT_WEBSEARCH_MAX_CHARS,
)
from agent_gateway.services.mesh.api import build_mesh_routes
from agent_gateway.services.mesh.tools import register_mesh_tools
from agent_gateway.services.rest.routes import read_args
from agent_gateway.services.retrieval import trace as retrieval_trace
from agent_gateway.services.search import web_search

logger = setup_logging("server")

_MEMORY_TOOLS = (
    "remember",
    "remember_batch",
    "recall",
    "catch_up",
    "forget",
    "set_memory_processed",
    "memory_get",
    "memory_graph",
    "memory_expand",
    "anchor_get",
    "anchor_list",
    "project_lookup",
    "project_impact",
)
LOCAL_TOOLS = ("tool_resource", "websearch_engine", "read_url", "usage_cost")
MESH_ROUTE_PATHS = {
    "/mesh/register",
    "/mesh/deregister",
    "/mesh/send",
    "/mesh/heartbeat",
    "/mesh/services",
    "/mesh/health",
    "/.well-known/agent-card.json",
}


def _valid_advertise_url(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    return text


def _warn_advertise_url_if_needed(bind_host: str, advertised: str) -> bool:
    raw = str(advertised or "").strip()
    if raw:
        if _valid_advertise_url(raw):
            return False
        logger.warning(
            "[security] server.mesh.advertiseUrl=%r is invalid (expected http(s)://host[:port]); "
            "ignoring it and deriving the allowlist from server.mcp.bind instead.",
            raw,
        )
        return True
    if str(bind_host or "") in ("127.0.0.1", "localhost", "::1", ""):
        return False
    logger.warning(
        "[security] server.mesh.advertiseUrl is not configured while server.mcp.bind=%s; "
        "Host/Origin allowlists only cover the hostname and loopback. Set advertiseUrl to a "
        "reachable LAN URL or rely on server.mesh.token authentication for address-based clients.",
        bind_host,
    )
    return True


def _warn_dead_letters_if_needed() -> dict[str, Any]:
    try:
        from agent_gateway.services.summarize import storage as summarize_storage

        return summarize_storage.warn_dead_letters("startup")
    except Exception as exc:  # noqa: BLE001 - reporting must not block startup
        logger.warning("[summarize] dead letter startup check failed: %s", exc)
        return {}


def _warn_unjudged_facts(judgment: Mapping[str, Any]) -> None:
    logger.warning(
        "[anchors] anchor_worthy is NULL for %s/%s active fact edges "
        "(ratio=%s); automatic rejudge will process them with bounded retry/backoff",
        judgment.get("unjudged", 0),
        judgment.get("total", 0),
        judgment.get("ratio", 0.0),
    )


def _derive_remote_security(
    advertised: str = "",
    bind_host: str = "127.0.0.1",
    port: int | None = None,
    *,
    context: TenantContext | None = None,
) -> tuple[list[str], list[str]]:
    listen_port = int(port if port is not None else 9001)
    resolved = context if context is not None else current_tenant_context()
    bind_host = bind_host or str(
        gateway_config.raw("server.mcp.bind", "127.0.0.1", context=resolved)
        or "127.0.0.1"
    )
    advertised = _valid_advertise_url(
        advertised
        or str(
            gateway_config.raw("server.mesh.advertiseUrl", "", context=resolved) or ""
        ).strip()
    )
    if not advertised:
        host = socket.gethostname() if bind_host in ("0.0.0.0", "::") else bind_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        advertised = f"http://{host}:{listen_port}"
    hosts: list[str] = []
    origins: list[str] = []

    def add(scheme: str, hostname: str, port_value: int) -> None:
        scheme = scheme.lower()
        if ":" in hostname and not hostname.startswith("["):
            netloc = f"[{hostname}]:{port_value}"
        else:
            netloc = f"{hostname}:{port_value}"
        hosts.extend([netloc, hostname])
        origins.append(f"{scheme}://{netloc}")

    parts = urlsplit(advertised)
    scheme = parts.scheme.lower() if parts.scheme in ("http", "https") else "http"
    if parts.hostname:
        if parts.port:
            add(scheme, parts.hostname, parts.port)
        else:
            hosts.append(parts.hostname)
            origins.append(f"{scheme}://{parts.hostname}")
            add(scheme, parts.hostname, listen_port)
    for local_host in ("127.0.0.1", "localhost", "::1"):
        add("http", local_host, listen_port)
        if scheme == "https":
            add("https", local_host, listen_port)
    if bind_host not in ("0.0.0.0", "::", "::0", ""):
        add(scheme, bind_host, listen_port)
    return sorted(set(hosts)), sorted(set(origins))


def _advertised_base(bind_host: str, port: int, context: TenantContext) -> str:
    raw = str(
        gateway_config.raw("server.mesh.advertiseUrl", "", context=context) or ""
    ).strip()
    _warn_advertise_url_if_needed(bind_host, raw)
    advertised = _valid_advertise_url(raw)
    if advertised:
        return advertised
    host = socket.gethostname() if bind_host in ("0.0.0.0", "::") else bind_host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def security_fingerprint(
    context: TenantContext, bind_host: str, port: int
) -> tuple[Any, ...]:
    from agent_gateway.core import config as gateway_config

    revision = gateway_config.config_file_fingerprint(context)
    return (
        context.tenant_id,
        context.root,
        bind_host,
        int(port),
        *revision,
    )


def tenant_security(
    context: TenantContext, bind_host: str, port: int
) -> dict[str, Any]:
    advertised = _advertised_base(bind_host, port, context)
    allowed_hosts, allowed_origins = _derive_remote_security(
        advertised, bind_host, port, context=context
    )
    token = str(gateway_config.raw("server.mesh.token", "", context=context) or "")
    return {
        "advertised": advertised,
        "allowed_hosts": allowed_hosts,
        "allowed_origins": allowed_origins,
        "token": token,
    }


def _record_web_trace(
    tool: str,
    query: str,
    payload: Mapping[str, Any],
    started: float,
    *,
    status: str,
) -> str:
    trace_id = retrieval_trace.current_or_new()
    rows: list[dict[str, Any]] = []
    for key in ("results", "pages"):
        value = payload.get(key)
        if isinstance(value, list):
            rows.extend(row for row in value if isinstance(row, dict))
    if not rows and payload.get("id"):
        rows = [dict(payload)]
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        item_id = str(row.get("id") or "")
        if item_id and item_id not in seen:
            seen.add(item_id)
            items.append(
                {
                    "id": item_id,
                    "url": str(row.get("url") or ""),
                    "title": str(row.get("title") or ""),
                }
            )
    row = {
        "trace_id": trace_id,
        "tool": tool,
        "query": query,
        "status": status,
        "returned": items,
        "lead": items[0] if items else None,
        "latency_ms": {"total": round((time.perf_counter() - started) * 1000, 2)},
    }
    error_code = payload.get("error_code")
    if error_code:
        row["error"] = str(error_code)
    retrieval_trace.record(row)
    return trace_id


def _consume_future(future: concurrent.futures.Future[Any]) -> None:
    if not future.cancelled():
        future.exception()


def _dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False)


async def _handle_websearch_engine(
    arguments: dict[str, Any],
) -> list[TextContent]:
    ctx = arguments.pop("_ctx", None)
    query = str(arguments.get("query", "")).strip()
    if not query:
        return [TextContent(type="text", text=_dumps({"error": "query is required"}))]
    limit = max(1, min(int_arg(arguments, "limit", DEFAULT_WEBSEARCH_LIMIT), 10))
    fetch_top = max(
        0, min(int_arg(arguments, "fetch_top", DEFAULT_WEBSEARCH_FETCH_TOP), 3)
    )
    max_chars = max(
        1000, min(int_arg(arguments, "max_chars", DEFAULT_WEBSEARCH_MAX_CHARS), 10000)
    )
    engines = arguments.get("engines")
    if isinstance(engines, list):
        engines = tuple(str(e).strip() for e in engines if str(e).strip())
    elif not isinstance(engines, str) or not engines.strip():
        engines = None
    started = time.perf_counter()
    loop = asyncio.get_running_loop() if ctx is not None else None

    def on_progress(value: int, total: int, message: str) -> None:
        if loop is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(
                ctx.report_progress(value, total, message), loop
            )
        except Exception:
            return
        future.add_done_callback(_consume_future)

    result = await asyncio.to_thread(
        web_search.websearch, query, limit, fetch_top, max_chars, engines, on_progress
    )
    trace_id = _record_web_trace(
        "websearch_engine",
        query,
        result,
        started,
        status="ok" if result.get("results") else "no_match",
    )
    result["trace_id"] = trace_id
    return [TextContent(type="text", text=_dumps(result))]


async def _handle_read_url(arguments: dict[str, Any]) -> list[TextContent]:
    arguments.pop("_ctx", None)
    url, max_chars, use_proxy, render = read_args(arguments)
    started = time.perf_counter()
    from agent_gateway.services.read.read_service import read_url

    result = await asyncio.to_thread(read_url, url, max_chars, use_proxy, render)
    trace_id = _record_web_trace(
        "read_url",
        url,
        result,
        started,
        status="ok" if result.get("ok") else "error",
    )
    result["trace_id"] = trace_id
    return [TextContent(type="text", text=_dumps(result))]


async def _handle_usage_cost(arguments: dict[str, Any]) -> list[TextContent]:
    arguments.pop("_ctx", None)
    date_arg = arguments.get("date")
    tz_arg = arguments.get("timezone")
    days_arg = arguments.get("days")
    if days_arg is None:
        days = 0
    elif isinstance(days_arg, bool) or not isinstance(days_arg, int) or days_arg < 0:
        return [
            TextContent(
                type="text",
                text=_dumps({"error": "days must be a non-negative integer"}),
            )
        ]
    else:
        days = days_arg
    if date_arg is not None and not isinstance(date_arg, str):
        return [
            TextContent(type="text", text=_dumps({"error": "date must be a string"}))
        ]
    if tz_arg is not None and not isinstance(tz_arg, str):
        return [
            TextContent(
                type="text", text=_dumps({"error": "timezone must be a string"})
            )
        ]
    context = current_tenant_context()
    if context is None:
        return [TextContent(type="text", text=_dumps({"error": "tenant_invalid"}))]
    from agent_gateway.core.scope import current_principal, current_scope_filter
    from agent_gateway.services.usage.cost import (
        UsageCostError,
        usage_cost_for_day,
    )

    principal = current_principal()
    scope_filter = current_scope_filter()
    try:
        result = await asyncio.to_thread(
            usage_cost_for_day,
            context,
            date_arg,
            tz_arg,
            days=days,
            principal=principal,
            scope_filter=scope_filter,
        )
    except UsageCostError as exc:
        return [TextContent(type="text", text=_dumps({"error": str(exc)}))]
    return [TextContent(type="text", text=_dumps(result.to_dict()))]


async def _handle_tool_resource(arguments: dict[str, Any]) -> list[TextContent]:
    arguments.pop("_ctx", None)
    parent_name = str(arguments.get("parentName", "")).strip()
    rel_path = str(arguments.get("path", "")).strip()
    if not parent_name or not rel_path:
        return [
            TextContent(
                type="text",
                text=_dumps({"error": "parentName and path are required"}),
            )
        ]
    skill_dir = find_skill_dir(parent_name)
    if skill_dir is None:
        return [
            TextContent(
                type="text",
                text=_dumps({"error": f"skill not found: {parent_name}"}),
            )
        ]
    top = rel_path.split("/", 1)[0]
    if top not in SKILL_SKIP_DIRS:
        return [
            TextContent(
                type="text",
                text=_dumps(
                    {"error": f"path must be under one of: {sorted(SKILL_SKIP_DIRS)}"}
                ),
            )
        ]
    full = os.path.normpath(os.path.join(skill_dir, rel_path))
    if full != skill_dir and not full.startswith(skill_dir + os.sep):
        return [
            TextContent(
                type="text",
                text=_dumps({"error": "path escapes the skill directory"}),
            )
        ]
    real_skill = os.path.realpath(skill_dir)
    real_full = os.path.realpath(full)
    if real_full != real_skill and not real_full.startswith(real_skill + os.sep):
        return [
            TextContent(
                type="text",
                text=_dumps({"error": "path escapes the skill directory via symlink"}),
            )
        ]
    full = real_full
    if not os.path.isfile(full):
        return [
            TextContent(
                type="text",
                text=_dumps({"error": f"resource not found: {rel_path}"}),
            )
        ]
    try:
        with open(full, "r", encoding="utf-8") as fh:
            content = fh.read()
    except UnicodeDecodeError:
        return [
            TextContent(
                type="text", text=_dumps({"error": "resource is not utf-8 text"})
            )
        ]
    except Exception as exc:
        logger.error("[tool_resource] %s", exc, exc_info=True)
        raise
    return [TextContent(type="text", text=content)]


def _progress_reporter(ctx: Any) -> Callable[[int, int, str], Awaitable[None]] | None:
    if ctx is None:
        return None

    async def report(value: int, total: int, message: str) -> None:
        try:
            await ctx.report_progress(value, total, message)
        except Exception:
            return

    return report


class EdgeToolDispatcher:
    """Builds MCP tool handlers: memory over IPC, stateless tools locally."""

    def __init__(self, memory_client: Any) -> None:
        self.memory_client = memory_client

    async def _forward(self, name: str, arguments: dict[str, Any]) -> list[TextContent]:
        context = current_tenant_context()
        if context is None:
            return [
                TextContent(
                    type="text",
                    text=_dumps({"error": "tenant_invalid"}),
                )
            ]
        ctx = arguments.pop("_ctx", None)
        reporter = _progress_reporter(ctx)
        method = f"tool.{name}"
        params = {"arguments": arguments}
        result: Any
        if reporter is not None and hasattr(self.memory_client, "stream"):
            final: Any = None
            async for item in self.memory_client.stream(method, params, context):
                if isinstance(item, RpcProgress):
                    await reporter(item.value, item.total, item.message)
                elif isinstance(item, RpcResponse):
                    final = item.result
            result = final
            if result is None and final is None:
                raise RuntimeError(f"memory worker returned no response: {name}")
        elif hasattr(self.memory_client, "tool"):
            result = await self.memory_client.tool(
                name,
                arguments,
                context,
                on_progress=reporter,
            )
        else:
            result = await self.memory_client.call(method, params, context)
        return [TextContent(type="text", text=_dumps(result))]

    def _impl(
        self, name: str
    ) -> Callable[[dict[str, Any]], Awaitable[list[TextContent]]]:
        if name in _MEMORY_TOOLS:

            async def _memory_handler(arguments: dict[str, Any]) -> list[TextContent]:
                return await self._forward(name, arguments)

            return _memory_handler
        if name == "websearch_engine":
            return _handle_websearch_engine
        if name == "read_url":
            return _handle_read_url
        if name == "tool_resource":
            return _handle_tool_resource
        if name == "usage_cost":
            return _handle_usage_cost
        raise KeyError(name)

    async def dispatch(self, name: str, arguments: dict[str, Any]) -> list[TextContent]:
        started = time.perf_counter()
        ok = True
        trace_id = trace_context.new_id()
        token = trace_context.bind(trace_id)
        try:
            return await self._impl(name)(arguments)
        except Exception as exc:
            ok = False
            logger.error("Error in %s: %s", name, exc, exc_info=True)
            raise
        finally:
            logger.info(
                "%s name=%s ok=%s elapsed_ms=%d trace_id=%s",
                Event.TOOL_CALL.value,
                name,
                ok,
                int((time.perf_counter() - started) * 1000),
                trace_id,
            )
            trace_context.reset(token)

    def handler(
        self, name: str
    ) -> Callable[[dict[str, Any]], Awaitable[list[TextContent]]]:
        impl = self._impl(name)
        if name not in _MEMORY_TOOLS:

            async def _local_handler(arguments: dict[str, Any]) -> list[TextContent]:
                started = time.perf_counter()
                ok = True
                trace_id = trace_context.new_id()
                token = trace_context.bind(trace_id)
                try:
                    return await impl(arguments)
                except Exception as exc:
                    ok = False
                    logger.error("Error in %s: %s", name, exc, exc_info=True)
                    raise
                finally:
                    logger.info(
                        "%s name=%s ok=%s elapsed_ms=%d trace_id=%s",
                        Event.TOOL_CALL.value,
                        name,
                        ok,
                        int((time.perf_counter() - started) * 1000),
                        trace_id,
                    )
                    trace_context.reset(token)

            return _local_handler

        async def _memory_dispatch(arguments: dict[str, Any]) -> list[TextContent]:
            return await self.dispatch(name, arguments)

        return _memory_dispatch

    def handlers(self) -> dict[str, Callable[..., Awaitable[list[TextContent]]]]:
        return {name: self.handler(name) for name in (*_MEMORY_TOOLS, *LOCAL_TOOLS)}


def create_mcp_server(memory_client: Any) -> MCPServer:
    mcp = MCPServer(MCP_SERVICE_NAME, version="1.0.0")
    dispatcher = EdgeToolDispatcher(memory_client)
    handlers = dispatcher.handlers()
    register_tools(mcp, handlers)
    register_skill_tools(mcp)
    register_mesh_tools(mcp)
    return mcp


def mesh_route_app(
    runtime: Any, context: TenantContext, bind_host: str, port: int
) -> Any:
    from starlette.applications import Starlette

    entry = runtime.entry(context)
    if entry is None:
        return None
    security = tenant_security(context, bind_host, port)
    routes = build_mesh_routes(
        entry.router,
        security["token"],
        entry.settings.gateway_id,
        security["advertised"],
        trusted_hosts=security["allowed_hosts"],
        trusted_origins=security["allowed_origins"],
    )
    return Starlette(routes=routes)


def is_mesh_path(path: str) -> bool:
    return path in MESH_ROUTE_PATHS or path.startswith("/mesh/services/")


def security_wrapper(
    app: Any,
    allowed_hosts: list[str] | None,
    allowed_origins: list[str] | None,
) -> Any:
    from agent_gateway.services.mesh.api import host_origin_middleware

    return host_origin_middleware(
        app, allowed_hosts=allowed_hosts, allowed_origins=allowed_origins
    )
