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
import resource
import socket
import sys
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, cast
from urllib.parse import urlsplit

from qdrant_client import QdrantClient
import uvicorn
from qdrant_client.models import (
    VectorParams,
    Distance,
    PointStruct,
)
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
    EMBEDDER_DIMS,
    EMBEDDER_MODEL,
    FASTEMBED_CACHE_DIR,
    describe_dim_mismatch,
    embed_doc,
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
from agent_gateway.services.memory import anchor_summary
from agent_gateway.services.memory import archive as memory_archive
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.memory import snapshot as memory_snapshot
from agent_gateway.services.memory.archive import archive_scheduler
from agent_gateway.services.mcp.server_memory import (
    HANDLERS as MEMORY_HANDLERS,
    _cold_episode_id,
    contradiction_check_cold,
    ensure_hot_memory,
    set_memory_status,
    set_processed_bit,
    spawn_contradiction_check,
)
from agent_gateway.core.runtime_state import (
    get_hot_memory,
    get_qdrant,
    set_hot_memory,
    set_qdrant,
)
from agent_gateway.services.mcp.server_memory_graph import (
    handle_memory_expand,
    handle_memory_get,
    handle_memory_graph,
)
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.memory.dimensions import language_of
from agent_gateway.services.memory.consolidate import (
    consolidation_scheduler,
    run_daily,
    run_weekly,
)
from agent_gateway.core import config as gateway_config, trace_context
from agent_gateway.core.conventions import (
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    HEALTH_STATUS_OK,
    MCP_SERVICE_NAME,
    SCHEDULE_RUN_LOG_FIELDS,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
    error_envelope,
    success_envelope,
)
from agent_gateway.services.mesh import state as mesh_state
from agent_gateway.services.mesh.api import build_mesh_routes, remote_token_middleware
from agent_gateway.services.mcp.server_rest_spec import SERVER_REST_ROUTE_SPECS
from agent_gateway.services.mesh.tools import register_mesh_tools
from agent_gateway.services.mesh.registry import FileRegistry
from agent_gateway.services.mesh.router import Router
from agent_gateway.services.mesh.settings import load as load_mesh_settings
from agent_gateway.services.mesh.transport import DirectoryTransport, HTTPTransport
from agent_gateway.services.retrieval import rebuild
from agent_gateway.services.retrieval import trace as retrieval_trace
from agent_gateway.services.retrieval.arms.project_lookup import ProjectLookupArm
from agent_gateway.services.retrieval.fusion.score import MaxScoreFusion
from agent_gateway.services.retrieval.gate.relevance import PassThroughGate
from agent_gateway.services.retrieval.pipeline import Pipeline
from agent_gateway.services.mcp.server_rest import (
    REST_ROUTES,
    read_args,
)
from agent_gateway.services.mcp.server_utils import ToolHandler, dumps, int_arg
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
    QDRANT_PATH,
    PROCESSED_MAX_BIT,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_HIDDEN,
    STATUS_SUPERSEDED,
    err_bit_out_of_range,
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


MCP_PORT = int(os.environ.get("MCP_PORT", "9001"))

logger.info(
    f"ENV CHECK: FASTEMBED_CACHE_PATH={FASTEMBED_CACHE_DIR}, MCP_PORT={MCP_PORT}, "
    f"QDRANT_PATH={QDRANT_PATH}, MEM0_TELEMETRY={os.environ.get('MEM0_TELEMETRY')}"
)

SERVER_NAME = MCP_SERVICE_NAME

SERVER_VERSION = "1.0.0"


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
    except Exception as e:  # noqa: BLE001 - reporting must not block startup
        logger.warning(f"[summarize] dead letter startup check failed: {e}")
        return {}


def _warn_unjudged_facts(judgment: dict[str, Any]) -> None:
    logger.warning(
        "[anchors] anchor_worthy is NULL for %s/%s active fact edges "
        "(ratio=%s); automatic rejudge will process them with "
        "bounded retry/backoff",
        judgment.get("unjudged", 0),
        judgment.get("total", 0),
        judgment.get("ratio", 0.0),
    )


def _derive_remote_security(
    advertised: str = "", bind_host: str = "127.0.0.1", port: int | None = None
) -> tuple[list[str], list[str]]:
    listen_port = int(port if port is not None else MCP_PORT)
    bind_host = bind_host or str(
        gateway_config.raw("server.mcp.bind", "127.0.0.1") or "127.0.0.1"
    )
    advertised = _valid_advertise_url(
        advertised
        or str(gateway_config.raw("server.mesh.advertiseUrl", "") or "").strip()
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


def rss_peak_mb() -> float:
    """Peak RSS in MiB; ru_maxrss is bytes on macOS and KiB on Linux."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


async def rss_sampler() -> None:
    """Log peak RSS so a curve exists before any unload threshold is chosen."""
    raw_interval = os.environ.get("MCP_RSS_SAMPLE_SECONDS") or "600"
    try:
        interval = int(raw_interval)
    except ValueError:
        logger.warning(f"invalid MCP_RSS_SAMPLE_SECONDS={raw_interval!r}, using 600")
        interval = 600
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        try:
            logger.info(f"rss_peak_mb={rss_peak_mb():.0f}")
        except Exception as exc:  # noqa: BLE001 - sampling must never break serving
            logger.warning(f"rss sample failed: {exc}")


def main() -> None:
    """Sync entry: hosts bootstrap by module name (`-c "from <module> import main; main()"`)."""
    asyncio.run(serve())


async def _replay_pending_reconciles_once() -> dict[str, Any]:
    try:
        result = await asyncio.to_thread(memory_entities.replay_pending_reconciles)
    except Exception as e:  # noqa: BLE001 - replay must not break serving
        logger.warning(f"[graph] pending reconcile replay failed: {e}")
        return {"pending": 0, "failed": 1, "remaining": -1, "error": str(e)}
    if result.get("pending"):
        log = logger.warning if result.get("failed") else logger.info
        log(
            "[graph] pending reconcile replay: pending=%s replayed=%s failed=%s remaining=%s",
            result.get("pending"),
            result.get("replayed"),
            result.get("failed"),
            result.get("remaining"),
        )
    return result


async def pending_reconcile_scheduler() -> None:
    interval = 1800
    schedule_status.configure(
        "pending_reconcile",
        enabled=True,
        interval_seconds=interval,
        next_run_in_seconds=0,
    )
    while True:
        trace_id = schedule_status.start("pending_reconcile")
        result = await _replay_pending_reconciles_once()
        failed = int(result.get("failed") or 0)
        schedule_status.finish(
            "pending_reconcile",
            "error" if failed else "ok",
            result=result,
            error=str(result.get("error") or ""),
            trace_id=trace_id,
        )
        schedule_status.configure("pending_reconcile", next_run_in_seconds=interval)
        await asyncio.sleep(interval)


async def serve() -> None:
    anchor_summary.start_refresh_worker()
    asyncio.create_task(
        archive_scheduler(lambda: (get_hot_memory(), get_qdrant()), ensure_hot_memory)
    )
    asyncio.create_task(consolidation_scheduler(ensure_hot_memory))
    asyncio.create_task(rss_sampler())
    asyncio.create_task(pending_reconcile_scheduler())

    async def warm_hot_layer() -> None:
        """Load the hot layer before the first recall triggers a lazy init.

        A first recall racing a concurrent notes prewarm used to get an empty
        hot layer while the embedder was busy.
        """
        await ensure_hot_memory()

    asyncio.create_task(warm_hot_layer())

    async def auto_calibrate_on_start() -> None:
        """Calibrate an unfamiliar embedder before callers judge its results."""
        from agent_gateway.core.embedder import EMBEDDER_SPEC
        from agent_gateway.services.retrieval import autocalibrate
        from agent_gateway.services.retrieval.gate import thresholds

        tag = EMBEDDER_SPEC.tag
        if thresholds.is_calibrated(tag):
            return
        await ensure_hot_memory()
        await asyncio.to_thread(autocalibrate.run, tag)

    asyncio.create_task(auto_calibrate_on_start())

    async def api_memory_add_knowledge(request: Request) -> JSONResponse:
        body = await request.json()
        if not get_qdrant():
            return JSONResponse(
                {"error": "Cold layer not initialized"}, status_code=500
            )
        content = body["content"]
        vec_array = embed_doc(str(content))
        if vec_array is None:
            return JSONResponse(
                {"error": "Cold layer not initialized"}, status_code=500
            )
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
            return JSONResponse(
                {"action": action, **result, **status}, status_code=code
            )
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
            run_weekly(now=now, dry_run=dry_run)
            if job == "weekly"
            else run_daily(now=now)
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
            {"stats": retrieval_trace.stats(), "recent": retrieval_trace.recent(limit)}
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
                    "log_event": "schedule_run",
                    "log_fields": list(SCHEDULE_RUN_LOG_FIELDS),
                },
            )
        )

    async def api_memory_anchor_summaries(request: Request) -> JSONResponse:
        """Read-only anchor summary refresh queue and cache status."""
        status = anchor_summary.refresh_status_snapshot()
        db_stats = await asyncio.to_thread(anchor_summary.db_summary_stats)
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
            client = QdrantClient(
                path=QDRANT_PATH, force_disable_check_same_thread=True
            )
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

    rest_endpoints = {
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
    rest_app = Starlette(
        routes=[
            *REST_ROUTES,
            *[
                Route(
                    spec["path"],
                    endpoint=rest_endpoints[spec["path"]],
                    methods=list(spec["methods"]),
                )
                for spec in SERVER_REST_ROUTE_SPECS
            ],
        ]
    )

    bind_host = str(gateway_config.raw("server.mcp.bind", "127.0.0.1") or "127.0.0.1")
    loopback = bind_host in ("127.0.0.1", "localhost", "::1")
    raw_advertised = str(
        gateway_config.raw("server.mesh.advertiseUrl", "") or ""
    ).strip()
    _warn_advertise_url_if_needed(bind_host, raw_advertised)
    advertised = _valid_advertise_url(raw_advertised)
    if not advertised:
        host = socket.gethostname() if bind_host in ("0.0.0.0", "::") else bind_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        advertised = f"http://{host}:{MCP_PORT}"
    allowed_hosts, allowed_origins = _derive_remote_security(
        advertised, bind_host, MCP_PORT
    )
    _warn_dead_letters_if_needed()
    try:
        judgment = memory_store.anchor_judgment_stats()
        if judgment.get("unjudged"):
            _warn_unjudged_facts(judgment)
    except Exception as e:
        logger.warning(f"[anchors] startup judgment check failed: {e}")
    mesh = load_mesh_settings(True)
    if mesh is not None:
        registry = FileRegistry(mesh.data_dir, mesh.gateway_id)
        remote = HTTPTransport(mesh.peers) if mesh.peers else None
        mesh_router = Router(
            registry,
            DirectoryTransport(mesh.data_dir / "inbox"),
            remote=remote,
            gateway_id=mesh.gateway_id,
        )
        mesh_state.set_router(mesh_router)
        rest_app.routes.extend(
            build_mesh_routes(
                mesh_router,
                mesh.token,
                mesh.gateway_id,
                advertised,
                trusted_hosts=allowed_hosts,
                trusted_origins=allowed_origins,
            )
        )

    app = build_asgi(
        rest_app,
        allow_remote=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    token = str(gateway_config.raw("server.mesh.token", "") or "")
    if not loopback and not token:
        raise RuntimeError(
            "server.mesh.token is required when server.mcp.bind is not loopback"
        )
    asgi_app = remote_token_middleware(
        app, token, allowed_hosts=allowed_hosts, allowed_origins=allowed_origins
    )
    # Bounded shutdown: idle MCP clients keep a stream open and would block SIGTERM.
    config = uvicorn.Config(
        asgi_app,
        host=bind_host,
        port=MCP_PORT,
        log_level="info",
        timeout_graceful_shutdown=2,
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        anchor_summary.stop_refresh_worker()


if __name__ == "__main__":
    main()
