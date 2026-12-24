"""Token proxy monitoring entry point: HTTP endpoints and startup."""

import json
import sys
import time
from collections.abc import Awaitable, Callable

from aiohttp import web
from agent_gateway.core.observability import Event
from agent_gateway.core import trace_context
from agent_gateway.core.conventions import TRACE_ID_HEADER, is_valid_trace_id
from agent_gateway.llm import client as llm_client  # noqa: F401 - 测试注入点
from agent_gateway.services.proxy.usage_constants import DB_PATH, TOOL_OUTPUT_DB_PATH
from agent_gateway.services.proxy.usage_db import (
    init_db,
    init_tool_output_db,
    record_gateway_log,
)


from agent_gateway.services.proxy.proxy_routes_spec import PROXY_ROUTE_SPECS
from agent_gateway.services.proxy.proxy_config import (
    GATEWAY_ERROR_KEY,
    PORT,
    PROVIDERS,
    UPSTREAM_URL,
    _close_session,
    logger,
)
from agent_gateway.services.proxy.proxy_models import (
    handle_health,
    handle_usage_layers,
    handle_usage_summary,
    handle_usage_tools,
)
from agent_gateway.services.proxy.proxy_state import handle_proxy
# ---------------------------------------------------------------------------
# Gateway-layer log: middleware uniformly records rejected/failed/oversized requests,
# covering api_usage's troubleshooting blind spot. The recording implementation
# (record_gateway_log + constants + gateway_log table) is consolidated into proxy_usage.py;
# this entry point only keeps the middleware that catches exceptions and calls it, no longer
# maintaining the connection boilerplate separately.
# ---------------------------------------------------------------------------

#: 超过该时长的请求单独打点，供后续决定超时策略。
SLOW_REQUEST_MS = 60_000


@web.middleware
async def gateway_log_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Wrap all routes: catch exceptions (including aiohttp 413 over-limit) and record the gateway log, without changing the original behavior."""
    start = time.monotonic()
    incoming = request.headers.get(TRACE_ID_HEADER)
    trace_id = trace_context.new_id()
    if incoming is not None and is_valid_trace_id(incoming):
        trace_id = incoming
    token = trace_context.bind(trace_id)
    method = request.method
    path = request.path
    content_length = request.content_length or 0
    status_code = 0
    error_type: str | None = None
    error_message: str | None = None
    try:
        resp = await handler(request)
        status_code = resp.status
        if not resp.prepared:
            resp.headers["X-Trace-Id"] = trace_id
    except web.HTTPException as e:
        status_code = e.status
        error_type = type(e).__name__
        error_message = e.text
        # HTTPException is an unprepared Response; aiohttp adds this header later.
        e.headers["X-Trace-Id"] = trace_id
        raise
    except Exception as e:
        status_code = 500
        error_type = type(e).__name__
        error_message = str(e)
        raise
    finally:
        latency_ms = int((time.monotonic() - start) * 1000)
        # handler 返回错误响应时不抛异常，错误细节由代理写入 request。
        handled = request.get(GATEWAY_ERROR_KEY) or {}
        upstream = handled.get("upstream") if isinstance(handled, dict) else None
        if not error_type and isinstance(handled, dict):
            error_type = handled.get("error_type")
            error_message = handled.get("error_message")
        record_gateway_log(
            method,
            path,
            content_length,
            status_code,
            error_type,
            error_message,
            latency_ms,
            upstream=upstream,
        )
        if latency_ms >= SLOW_REQUEST_MS:
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.GATEWAY_SLOW_REQUEST,
                        "path": path,
                        "status": status_code,
                        "latency_ms": latency_ms,
                        "upstream": upstream,
                    }
                )
            )
        trace_context.reset(token)
    return resp


def create_app() -> web.Application:
    # aiohttp's default client_max_size is only 1MB; once a Claude Code request body
    # (including CLAUDE.md/skills/MCP tool definitions) exceeds it, it directly returns
    # 413 "Maximum request body size exceeded" and never reaches the upstream.
    # Set 64MB for headroom, with the client's 32MB check as a fallback; the proxy is no
    # longer the bottleneck.
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.middlewares.append(gateway_log_middleware)
    # The upstream pool is process-wide, so it is closed once here, not per request.
    app.on_cleanup.append(_close_session)
    handlers: dict[str, Callable[[web.Request], Awaitable[web.StreamResponse]]] = {
        "handle_health": handle_health,
        "handle_usage_summary": handle_usage_summary,
        "handle_usage_tools": handle_usage_tools,
        "handle_usage_layers": handle_usage_layers,
        "handle_proxy": handle_proxy,
    }
    for spec in PROXY_ROUTE_SPECS:
        app.router.add_route(spec["method"], spec["path"], handlers[spec["handler"]])
    return app


def main() -> None:
    if not UPSTREAM_URL and not PROVIDERS:
        logger.error(
            json.dumps(
                {
                    "msg": Event.STARTUP_FAILED,
                    "error": "MODEL_PROXY_URL / MODEL_PROXY_PROVIDERS not set",
                }
            )
        )
        sys.exit(1)

    init_db()
    init_tool_output_db()
    logger.info(
        json.dumps(
            {
                "msg": Event.STARTUP,
                "port": PORT,
                "upstream": UPSTREAM_URL,
                "providers": [p.get("name", "") for p in PROVIDERS],
                "db": DB_PATH,
                "tool_output_db": TOOL_OUTPUT_DB_PATH,
            }
        )
    )

    app = create_app()
    web.run_app(app, host="127.0.0.1", port=PORT, print=None)


if __name__ == "__main__":
    main()
