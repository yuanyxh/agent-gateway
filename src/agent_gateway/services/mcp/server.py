#!/usr/bin/env python3
"""
MCP MinoBraiN — hot/cold two-tier shared memory + project call-graph query

Hot layer: Mem0 → Qdrant (raw fragment memories, auto extract/dedup/conflict resolution)
Cold layer: Qdrant separate collection (archived knowledge index)
Project: SQLite call-graph query (graph.sqlite)

Ported from demo-mcp, adapted for the Utility.app subprocess model.

Refactor (2026-08-30, phase 4): shared embedder → server_embed.py; this entry
point keeps memory operations / cold layer / skills / HTTP service / main().
"""

# mem0's built-in PostHog telemetry hangs initialization in an offline environment,
# so it must be disabled before any import
import os

os.environ["POSTHOG_DISABLED"] = "1"
# mem0 ships its own PostHog telemetry (a separate instance, unaffected by
# posthog.disabled); set this env var before import so AnonymousTelemetry skips init
os.environ["MEM0_TELEMETRY"] = "False"

import time
import asyncio
import concurrent.futures
import functools
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from qdrant_client import QdrantClient
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    TextContent,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_gateway.core.embedder import (
    FASTEMBED_CACHE_DIR,
)
from agent_gateway.services.mcp.server_tool_schema import (
    DEFAULT_WEBSEARCH_FETCH_TOP,
    DEFAULT_WEBSEARCH_LIMIT,
    DEFAULT_WEBSEARCH_MAX_CHARS,
)
from agent_gateway.services.mcp.server_tools import register_tools
from agent_gateway.services.graph.tools import (
    IMPACT_DEFAULT_DEPTH,
    IMPACT_DEFAULT_LIMIT,
    LOOKUP_DEFAULT_LIMIT,
    _graph_db_path,
    tool_project_impact,
    tool_project_lookup,
)
from agent_gateway.services.memory import anchor_summary_refresh
from agent_gateway.services.mcp import server_anchor_tools  # noqa: F401
from agent_gateway.services.mcp.server_app import MCP_PORT, run_server
from agent_gateway.services.mcp import server_recall_tools  # noqa: F401
from agent_gateway.services.mcp.server_utils import HANDLERS as MEMORY_HANDLERS
from agent_gateway.core.runtime_state import (
    set_qdrant,
)
from agent_gateway.services.mcp.server_memory_graph import (
    handle_memory_expand,
    handle_memory_get,
    handle_memory_graph,
)
from agent_gateway.core import trace_context
from agent_gateway.core.conventions import (
    HEALTH_STATUS_OK,
    MCP_SERVICE_NAME,
)
from agent_gateway.services.mcp.server_rest_api import (
    _cleanup_qdrant_locks,
    _prepare_cold_layer,
)
from agent_gateway.services.mesh.tools import register_mesh_tools
from agent_gateway.services.retrieval import trace as retrieval_trace
from agent_gateway.services.retrieval.arms.project_lookup import ProjectLookupArm
from agent_gateway.services.retrieval.fusion.score import MaxScoreFusion
from agent_gateway.services.retrieval.gate.relevance import PassThroughGate
from agent_gateway.services.retrieval.pipeline import Pipeline
from agent_gateway.services.mcp.server_rest import (
    read_args,
)
from agent_gateway.services.mcp.server_utils import ToolHandler, dumps, int_arg
from agent_gateway.core.settings import (
    MEM0_QDRANT_PATH,
    QDRANT_PATH,
)
from agent_gateway.services.mcp.server_skills import (
    SKILL_SKIP_DIRS,
    find_skill_dir,
    register_skill_tools,
)
from agent_gateway.services.read.read_service import read_url
from agent_gateway.services.search import web_search
from agent_gateway.core.log_utils import setup_logging

logger = setup_logging("server")

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.WARNING)
for _handler in logger.handlers:
    _root_logger.addHandler(_handler)
logger.propagate = False


logger.info(
    f"ENV CHECK: FASTEMBED_CACHE_PATH={FASTEMBED_CACHE_DIR}, MCP_PORT={MCP_PORT}, "
    f"QDRANT_PATH={QDRANT_PATH}, MEM0_TELEMETRY={os.environ.get('MEM0_TELEMETRY')}"
)

SERVER_NAME = MCP_SERVICE_NAME

SERVER_VERSION = "1.0.0"


try:
    _cleanup_qdrant_locks([QDRANT_PATH, MEM0_QDRANT_PATH])
    cold_client = QdrantClient(path=QDRANT_PATH, force_disable_check_same_thread=True)
    client: QdrantClient | None = cold_client
    if not _prepare_cold_layer(cold_client):
        client = None
    set_qdrant(client)
    if client is not None:
        logger.info("Cold layer (Qdrant direct) initialized")
except Exception as e:
    logger.error(f"Cold layer Qdrant init failed: {e}")
    set_qdrant(None)


# mem0 hot-layer results are emitted as-is, and fields vary across versions; a blacklist
# would miss some, so a whitelist is used. Removal rationale: memory and content are
# byte-identical duplicates (measured 248/248, 38% of output); hash/role/user_id are
# unused by the model or always the same value; inside metadata, archived is already


mcp = MCPServer(SERVER_NAME, version=SERVER_VERSION)

_HealthHandler = Callable[[Request], Awaitable[JSONResponse]]
_register_health_route = cast(
    Callable[[_HealthHandler], _HealthHandler],
    mcp.custom_route("/health", methods=["GET"]),
)


@_register_health_route
async def health_check(request: Request) -> JSONResponse:
    payload: dict[str, Any] = {"status": HEALTH_STATUS_OK, "service": SERVER_NAME}
    try:
        from agent_gateway.services.memory import network

        payload["memory_network"] = await asyncio.to_thread(network.stats)
    except Exception as e:  # noqa: BLE001 - health must answer even without a graph
        payload["memory_network"] = {"error": str(e)}
    try:
        from agent_gateway.services.quality import service as quality_service

        payload["quality"] = await asyncio.to_thread(quality_service.health_snapshot)
    except Exception as e:  # noqa: BLE001 - health must answer even without quality
        payload["quality"] = {"error": str(e)}
    return JSONResponse(payload)


HANDLERS: dict[str, ToolHandler] = dict(MEMORY_HANDLERS)


async def _dispatch_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Single dispatch point so every tool call keeps its timing log."""
    started = time.perf_counter()
    ok = True
    trace_id = trace_context.new_id()
    token = trace_context.bind(trace_id)
    try:
        return await HANDLERS[name](arguments)
    except Exception as e:
        ok = False
        logger.error(f"Error in {name}: {e}", exc_info=True)
        raise
    finally:
        logger.info(
            f"tool_call name={name} ok={ok} "
            f"elapsed_ms={int((time.perf_counter() - started) * 1000)} "
            f"trace_id={trace_id}"
        )
        trace_context.reset(token)


def _register(name: str) -> Callable[[ToolHandler], ToolHandler]:
    def decorator(func: ToolHandler) -> ToolHandler:
        HANDLERS[name] = func
        return func

    return decorator


@_register("memory_get")
async def _handle_memory_get(arguments: dict[str, Any]) -> list[TextContent]:
    return await handle_memory_get(arguments)


@_register("memory_graph")
async def _handle_memory_graph(arguments: dict[str, Any]) -> list[TextContent]:
    return await handle_memory_graph(arguments)


@_register("memory_expand")
async def _handle_memory_expand(arguments: dict[str, Any]) -> list[TextContent]:
    return await handle_memory_expand(arguments)


async def _schedule_project_refresh(path: str) -> None:
    def _schedule() -> bool:
        from agent_gateway.services.graph.refresh import (
            schedule_project_graph_refresh,
        )

        return schedule_project_graph_refresh(path)

    try:
        await asyncio.to_thread(_schedule)
    except Exception:
        logger.warning("failed to schedule graph refresh: %s", path, exc_info=True)


@_register("project_lookup")
async def _handle_project_lookup(arguments: dict[str, Any]) -> list[TextContent]:
    path = arguments["path"]
    query = str(arguments.get("query", "")).strip()
    kind = arguments.get("kind", "")
    file_path = arguments.get("file_path", "")
    limit = int_arg(arguments, "limit", LOOKUP_DEFAULT_LIMIT)
    await _schedule_project_refresh(path)

    # Validation, a missing graph, the empty-query overview and file listing
    # are not retrieval, so they keep the original response shape.
    if not query or not os.path.isdir(path) or not os.path.isfile(_graph_db_path(path)):
        result = await asyncio.to_thread(
            tool_project_lookup, path, query, kind, file_path, limit
        )
        return [TextContent(type="text", text=dumps(result))]

    pipeline = Pipeline(
        name="project_lookup",
        arms=[ProjectLookupArm(path, kind, file_path)],
        fusion=MaxScoreFusion(),
        gate=PassThroughGate(),
    )
    out = await asyncio.to_thread(pipeline.run, query, limit, None, "project_lookup")
    results = [
        {
            "name": row.get("name", ""),
            "kind": row.get("kind", ""),
            "file": (row.get("locator") or {}).get("file", ""),
            "startLine": (row.get("locator") or {}).get("line", 0),
            "endLine": (row.get("locator") or {}).get("end_line", 0),
            "callerCount": row.get("caller_count", 0),
            "topCallers": row.get("top_callers", []),
            "resolver": row.get("resolver", ""),
        }
        for row in out["results"]
    ]
    payload: dict[str, Any] = {
        "status": out["status"],
        "query": query,
        "results": results,
        "errors": out["errors"],
        "trace_id": out["trace_id"],
    }
    if out["status"] == "no_match":
        diagnostic = await asyncio.to_thread(
            tool_project_lookup, path, query, kind, file_path, limit
        )
        payload.update(
            {
                key: diagnostic[key]
                for key in ("searched", "coverage")
                if key in diagnostic
            }
        )
    return [TextContent(type="text", text=dumps(payload))]


@_register("project_impact")
async def _handle_project_impact(arguments: dict[str, Any]) -> list[TextContent]:
    path = arguments["path"]
    await _schedule_project_refresh(path)
    result = await asyncio.to_thread(
        tool_project_impact,
        path,
        arguments["target"],
        arguments.get("direction", "callers"),
        int_arg(arguments, "depth", IMPACT_DEFAULT_DEPTH),
        int_arg(arguments, "limit", IMPACT_DEFAULT_LIMIT),
        arguments.get("includeStale", False) is True,
    )
    return [TextContent(type="text", text=dumps(result))]


@_register("tool_resource")
async def _handle_tool_resource(arguments: dict[str, Any]) -> list[TextContent]:
    parent_name = str(arguments.get("parentName", "")).strip()
    rel_path = str(arguments.get("path", "")).strip()
    if not parent_name or not rel_path:
        return [
            TextContent(
                type="text",
                text=dumps({"error": "parentName and path are required"}),
            )
        ]
    skill_dir = find_skill_dir(parent_name)
    if skill_dir is None:
        return [
            TextContent(
                type="text",
                text=dumps({"error": f"skill not found: {parent_name}"}),
            )
        ]
    # Only allow referencing resources inside the companion subdirectories (references/agents/scripts)
    top = rel_path.split("/", 1)[0]
    if top not in SKILL_SKIP_DIRS:
        return [
            TextContent(
                type="text",
                text=dumps(
                    {"error": f"path must be under one of: {sorted(SKILL_SKIP_DIRS)}"}
                ),
            )
        ]
    full = os.path.normpath(os.path.join(skill_dir, rel_path))
    if full != skill_dir and not full.startswith(skill_dir + os.sep):
        return [
            TextContent(
                type="text",
                text=dumps({"error": "path escapes the skill directory"}),
            )
        ]
    # symlink protection: normpath only blocks syntactic ../ and does not resolve
    # symlinks. After resolving the real path it must still be inside the skill
    # directory's real path, preventing a symlink inside the skill's companion
    # directories from pointing at an external file and leaking information. Reads
    # uniformly use real_full (already resolved), avoiding a second follow between
    # validation and open (TOCTOU).
    real_skill = os.path.realpath(skill_dir)
    real_full = os.path.realpath(full)
    if real_full != real_skill and not real_full.startswith(real_skill + os.sep):
        return [
            TextContent(
                type="text",
                text=dumps({"error": "path escapes the skill directory via symlink"}),
            )
        ]
    full = real_full
    if not os.path.isfile(full):
        return [
            TextContent(
                type="text",
                text=dumps({"error": f"resource not found: {rel_path}"}),
            )
        ]
    try:
        with open(full, "r", encoding="utf-8") as fh:
            content = fh.read()
    except UnicodeDecodeError:
        return [
            TextContent(
                type="text",
                text=dumps({"error": "resource is not utf-8 text"}),
            )
        ]
    except Exception as e:
        # Same as handle_call_tool: unexpected exceptions must be re-raised, otherwise isError is always False
        logger.error(f"[tool_resource] {e}", exc_info=True)
        raise
    return [TextContent(type="text", text=content)]


def _record_web_trace(
    tool: str,
    query: str,
    payload: Mapping[str, Any],
    started: float,
    *,
    status: str,
) -> str:
    """Trace a web call; returned ids match the ids in the tool payload."""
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
    """Retrieve a progress result; a cancelled future raises on exception()."""
    if not future.cancelled():
        future.exception()


@_register("websearch_engine")
async def _handle_websearch_engine(arguments: dict[str, Any]) -> list[TextContent]:
    ctx = arguments.pop("_ctx", None)
    query = str(arguments.get("query", "")).strip()
    if not query:
        return [TextContent(type="text", text=dumps({"error": "query is required"}))]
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
    # urllib is blocking; keep the MCP event loop free for other calls.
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
    return [TextContent(type="text", text=dumps(result))]


@_register("read_url")
async def _handle_read_url(arguments: dict[str, Any]) -> list[TextContent]:
    url, max_chars, use_proxy, render = read_args(arguments)
    started = time.perf_counter()
    result = await asyncio.to_thread(read_url, url, max_chars, use_proxy, render)
    trace_id = _record_web_trace(
        "read_url",
        url,
        result,
        started,
        status="ok" if result.get("ok") else "error",
    )
    result["trace_id"] = trace_id
    return [TextContent(type="text", text=dumps(result))]


register_tools(
    mcp, {name: functools.partial(_dispatch_tool, name) for name in HANDLERS}
)
register_skill_tools(mcp)
register_mesh_tools(mcp)


def build_asgi(
    rest_app: Starlette,
    allow_remote: bool = False,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> Starlette:
    # Host/Origin validation is centralized in remote_token_middleware; the SDK
    # check runs inside it and would reject token-authenticated LAN Hosts again.
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = mcp.streamable_http_app(
        streamable_http_path="/",
        # SSE stream is required for notifications/progress; JSON mode drops them.
        json_response=False,
        stateless_http=True,
        transport_security=security,
        host="127.0.0.1",
    )
    # Scripts under scripts/ default to /mcp; the v1 transport accepted every path,
    # so the same endpoint is mounted there to keep them working.
    root = next(
        route
        for route in app.router.routes
        if isinstance(route, Route) and route.path == "/"
    )
    app.router.routes.append(Route("/mcp", endpoint=root.endpoint))
    app.router.routes[:0] = rest_app.routes
    return app


def main() -> None:
    """Sync entry: hosts bootstrap by module name (`-c "from <module> import main; main()"`)."""
    asyncio.run(serve())


async def serve() -> None:
    anchor_summary_refresh.start_refresh_worker()
    try:
        await run_server()
    finally:
        anchor_summary_refresh.stop_refresh_worker()


if __name__ == "__main__":
    main()
