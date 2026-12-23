"""Server application assembly: REST routes, mesh, ASGI and uvicorn lifecycle."""

from __future__ import annotations

import asyncio
import os
import resource
import socket
import sys
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
import uvicorn

from agent_gateway.core import config as gateway_config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.runtime_state import get_hot_memory, get_qdrant
from agent_gateway.services.mcp.server_rest import REST_ROUTES
from agent_gateway.services.mcp.server_rest_api import build_rest_endpoints
from agent_gateway.services.mcp.server_rest_spec import SERVER_REST_ROUTE_SPECS
from agent_gateway.services.memory.archive import archive_scheduler
from agent_gateway.services.memory.anchor_summary_refresh import (
    AnchorSummaryRefreshRuntime,
    bind_refresh_runtime,
)
from agent_gateway.services.memory.consolidate import consolidation_scheduler
from agent_gateway.services.memory import schedule_status
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.mesh import state as mesh_state
from agent_gateway.services.mesh.api import build_mesh_routes, remote_token_middleware
from agent_gateway.services.mesh.registry import FileRegistry
from agent_gateway.services.mesh.router import Router
from agent_gateway.services.mesh.settings import load as load_mesh_settings
from agent_gateway.services.mesh.transport import DirectoryTransport, HTTPTransport

logger = setup_logging("server")

MCP_PORT = int(os.environ.get("MCP_PORT", "9001"))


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


def _bind_refresh_runtime(
    app: ASGIApp, runtime: AnchorSummaryRefreshRuntime
) -> ASGIApp:
    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        with bind_refresh_runtime(runtime):
            await app(scope, receive, send)

    return wrapped


async def run_server() -> None:
    runtime = AnchorSummaryRefreshRuntime()
    await runtime.start()
    with bind_refresh_runtime(runtime):
        try:
            await _run_application(runtime)
        finally:
            await runtime.stop()


async def _run_application(runtime: AnchorSummaryRefreshRuntime) -> None:
    from agent_gateway.services.mcp import server as server_module
    from agent_gateway.services.mcp.server_memory import ensure_hot_memory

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

    rest_endpoints = build_rest_endpoints()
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

    app = server_module.build_asgi(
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
    asgi_app = _bind_refresh_runtime(
        remote_token_middleware(
            app, token, allowed_hosts=allowed_hosts, allowed_origins=allowed_origins
        ),
        runtime,
    )
    # Bounded shutdown: idle MCP clients keep a stream open and would block SIGTERM.
    config = uvicorn.Config(
        asgi_app,
        host=bind_host,
        port=MCP_PORT,
        log_level="info",
        timeout_graceful_shutdown=2,
    )
    await uvicorn.Server(config).serve()
