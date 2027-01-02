"""Usage and tool-output persistence."""

from __future__ import annotations

from agent_gateway.core import config as gateway_config
from agent_gateway.core.observability import Event
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from agent_gateway.core import trace_context
from agent_gateway.services.storage.enterprise_sqlite import (
    store_connection as dbconn,
)
from agent_gateway.core.tenant import TenantContext


from agent_gateway.services.proxy.usage_constants import (
    ACTUAL_USER_INPUT_STOP_REASON,
    db_path,
    logger,
    tool_output_db_path,
)
from agent_gateway.services.proxy.usage_extract import (
    compute_session_key,
    extract_request_context,
    extract_response_context,
    extract_response_tool_names,
)
from agent_gateway.services.proxy.usage_resolver import resolver


def record_tool_outputs(
    tool_outputs: list[dict[str, Any]],
    api_usage_id: int | None = None,
    stop_reason: str = "",
    model: str = "",
    session_key: str = "",
    duration_ms: int | None = None,
    context: TenantContext | None = None,
) -> None:
    """Write tool outputs into the independent tool_output_log DB."""
    if not tool_outputs:
        return

    ctx = context if context is not None else TenantContext.default_local()
    now = datetime.now(timezone.utc).isoformat()
    try:
        with dbconn(tool_output_db_path(ctx)) as c:
            c.executemany(
                "INSERT OR IGNORE INTO tool_output_log "
                "(api_usage_id, timestamp, tool_name, tool_call_id, "
                "output_text, output_text_raw, output_size, output_lines, "
                "is_error, stop_reason, model, session_key, tenant_id, user_id, duration_ms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        api_usage_id,
                        now,
                        t.get("tool_name", ""),
                        t.get("tool_call_id", ""),
                        t.get("output_text", ""),
                        (
                            t.get("output_text_raw", "")
                            if t.get("output_text_raw", "") != t.get("output_text", "")
                            else ""
                        ),
                        t.get("output_size", 0),
                        t.get("output_lines", 0),
                        t.get("is_error"),
                        stop_reason,
                        model,
                        session_key,
                        ctx.tenant_id,
                        ctx.user_id,
                        t.get("duration_ms", duration_ms),
                    )
                    for t in tool_outputs
                ],
            )
    except Exception as e:
        logger.error(
            json.dumps({"msg": Event.TOOL_OUTPUT_RECORD_FAILED, "error": str(e)})
        )


async def record_usage(
    request_body: dict[str, Any],
    response_body: dict[str, Any],
    status: int,
    latency_ms: int,
    output_preview: str = "",
    error_message: str = "",
    tool_names_override: list[str] | None = None,
    api_format: str = "anthropic",
    tool_outputs: list[dict[str, Any]] | None = None,
    route_tier: str = "",
    route_reason: str = "",
    route_detail: str = "",
    requested_model: str = "",
    upstream_model: str = "",
    request_started_at: float | None = None,
    context: TenantContext | None = None,
) -> None:
    """Record the token usage of one API call."""
    if status != 200:
        return

    response_finished_at = datetime.now(timezone.utc).isoformat()
    ctx = context if context is not None else TenantContext.default_local()
    usage = await resolver.resolve(response_body, context=ctx)
    req_ctx = extract_request_context(request_body, context=ctx)
    resp_ctx = extract_response_context(response_body)

    session_key = compute_session_key(request_body, context=ctx)

    model = response_body.get("model", "unknown")
    if not upstream_model:
        upstream_model = model
    stop_reason = resp_ctx["stop_reason"]

    # Use error_message from resp_ctx (if not provided)
    if not error_message:
        error_message = resp_ctx.get("error_message", "")

    # Determine request_level
    request_level = "core" if stop_reason == "end_turn" else "process"

    # Tool calls belong to this response: SSE passes them in via the override, while a
    # non-streaming JSON body is parsed here. The old request-body fallback recorded the
    # previous turn's call, so it was removed rather than kept as a last resort.
    tool_names = list(tool_names_override or [])
    if not tool_names:
        tool_names = extract_response_tool_names(response_body, api_format=api_format)
    tool_name = tool_names[0] if tool_names else ""
    tool_names_json = json.dumps(tool_names, ensure_ascii=False) if tool_names else None

    # Only core exchanges (end_turn) keep the actual user input; process turns
    # (tool_use and friends) leave the column empty to bound row size.
    actual_user_input = (
        req_ctx["actual_user_input"]
        if stop_reason == ACTUAL_USER_INPUT_STOP_REASON
        else ""
    )

    record = {
        "timestamp": response_finished_at,
        "request_type": req_ctx["request_type"],
        "context_summary": req_ctx["context_summary"],
        "input_preview": req_ctx["input_preview"],
        "actual_user_input": actual_user_input,
        "input_message_count": req_ctx["input_message_count"],
        "has_tool_result": req_ctx["has_tool_result"],
        "output_preview": output_preview,
        "output_type": resp_ctx["output_type"],
        "stop_reason": stop_reason,
        "response_valid": resp_ctx["response_valid"],
        "model": model,
        "requested_model": requested_model,
        "upstream_model": upstream_model,
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "cache_read_tokens": usage["cache_read_tokens"],
        "cache_write_tokens": usage["cache_write_tokens"],
        "latency_ms": latency_ms,
        "api_format": api_format,
        "request_level": request_level,
        "tool_name": tool_name,
        "tool_names": tool_names_json,
        "parent_id": None,
        "route_tier": route_tier,
        "route_reason": route_reason,
        "route_detail": route_detail,
        "error_message": error_message,
        "session_key": session_key,
    }

    try:
        trace_id = trace_context.current() or None
        from agent_gateway.core.scope import current_principal, current_scope_ref

        principal = current_principal()
        scope_ref = current_scope_ref()
        scope_id = scope_ref.scope_id if scope_ref is not None else ""
        agent_id = principal.agent_id if principal is not None else ""
        tool_duration_ms: int | None = None
        with dbconn(db_path(ctx)) as conn:
            if (
                request_started_at is not None
                and session_key
                and record["has_tool_result"]
            ):
                try:
                    previous = conn.execute(
                        "SELECT timestamp, stop_reason FROM api_usage "
                        "WHERE session_key = ? "
                        "AND COALESCE(tenant_id, '') = ? "
                        "AND COALESCE(user_id, '') = ? "
                        "AND COALESCE(scope_id, '') = ? "
                        "AND COALESCE(agent_id, '') = ? "
                        "ORDER BY timestamp DESC LIMIT 1",
                        (session_key, ctx.tenant_id, ctx.user_id, scope_id, agent_id),
                    ).fetchone()
                except sqlite3.Error:
                    previous = None
                if previous and previous[0] and str(previous[1] or "") == "tool_use":
                    try:
                        previous_at = datetime.fromisoformat(str(previous[0]))
                        if previous_at.tzinfo is None:
                            previous_at = previous_at.replace(tzinfo=timezone.utc)
                        elapsed = request_started_at - previous_at.timestamp()
                        if elapsed >= 0:
                            tool_duration_ms = int(elapsed * 1000)
                    except ValueError:
                        pass
            cursor = conn.execute(
                "INSERT INTO api_usage "
                "(timestamp, request_type, context_summary, "
                "input_preview, actual_user_input, input_message_count, has_tool_result, output_preview, "
                "output_type, stop_reason, response_valid, model, requested_model, "
                "upstream_model, input_tokens, "
                "output_tokens, cache_read_tokens, cache_write_tokens, "
                "latency_ms, api_format, request_level, tool_name, tool_names, parent_id, "
                "route_tier, route_reason, route_detail, error_message, trace_id, "
                "tenant_id, user_id, scope_id, agent_id, session_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record["timestamp"],
                    record["request_type"],
                    record["context_summary"],
                    record["input_preview"],
                    record["actual_user_input"],
                    record["input_message_count"],
                    record["has_tool_result"],
                    record["output_preview"],
                    record["output_type"],
                    record["stop_reason"],
                    record["response_valid"],
                    record["model"],
                    record["requested_model"],
                    record["upstream_model"],
                    record["input_tokens"],
                    record["output_tokens"],
                    record["cache_read_tokens"],
                    record["cache_write_tokens"],
                    record["latency_ms"],
                    record["api_format"],
                    record["request_level"],
                    record["tool_name"],
                    record["tool_names"],
                    record["parent_id"],
                    record["route_tier"],
                    record["route_reason"],
                    record["route_detail"],
                    record["error_message"],
                    trace_id,
                    ctx.tenant_id,
                    ctx.user_id,
                    scope_id,
                    agent_id,
                    session_key,
                ),
            )
            record_id = cursor.lastrowid
        try:
            from agent_gateway.services.usage.cost import (
                invalidate_usage_cost_cache,
            )

            invalidate_usage_cost_cache()
        except Exception:  # noqa: BLE001 - cache invalidation must not break recording
            pass
        try:
            import asyncio

            from agent_gateway.services.alert.cache_rate import CacheRateMonitor
            from agent_gateway.services.alert.runtime import get_alert_registry

            if gateway_config.proxy_cache_alert_enabled(ctx):

                def _evaluate() -> None:
                    CacheRateMonitor(get_alert_registry(ctx)).on_usage(ctx, model)

                await asyncio.to_thread(_evaluate)
        except Exception:  # noqa: BLE001 - alert evaluation must not break recording
            pass
        logger.info(
            json.dumps(
                {
                    "msg": Event.USAGE_RECORDED,
                    "model": model,
                    "input_tokens": usage["input_tokens"],
                    "output_tokens": usage["output_tokens"],
                    "latency_ms": latency_ms,
                    "request_level": request_level,
                    "tool_name": tool_name,
                    "tool_names": tool_names,
                    "tenant_id": ctx.tenant_id,
                    "trace_id": trace_id or "",
                }
            )
        )

        if tool_outputs:
            record_tool_outputs(
                tool_outputs,
                api_usage_id=record_id,
                stop_reason=stop_reason,
                model=model,
                session_key=session_key,
                duration_ms=tool_duration_ms,
                context=ctx,
            )
    except Exception as e:
        logger.error(json.dumps({"msg": Event.USAGE_RECORD_FAILED, "error": str(e)}))
