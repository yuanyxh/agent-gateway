"""MCP anchor tool handlers: anchor_get and anchor_list."""

from __future__ import annotations

import asyncio
from typing import Any

from mcp.types import TextContent

from agent_gateway.core import config
from agent_gateway.core.conventions import ERROR_ANCHOR_NOT_FOUND
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import require_tenant_context
from agent_gateway.services.mcp.server_utils import dumps, int_arg, register
from agent_gateway.services.memory import anchor_summary_refresh, anchor_summary_store
from agent_gateway.services.memory import anchors as memory_anchors

logger = setup_logging("server")


@register("anchor_get")
async def _handle_anchor_get(arguments: dict[str, Any]) -> list[TextContent]:
    anchor = str(arguments.get("anchor") or "").strip()
    if not anchor:
        return [
            TextContent(
                type="text",
                text=dumps({"ok": False, "error_code": ERROR_ANCHOR_NOT_FOUND}),
            )
        ]
    context = require_tenant_context()
    user_id = context.user_id
    await asyncio.to_thread(
        memory_anchors.ensure_default_anchors,
        user_id,
        context=context,
    )
    profile = await asyncio.to_thread(
        memory_anchors.anchor_profile,
        anchor,
        user_id=user_id,
        max_related=config.memory_anchors_recall_max_related(context),
        include_related_profiles=True,
    )
    if profile is None:
        return [
            TextContent(
                type="text",
                text=dumps({"ok": False, "error_code": ERROR_ANCHOR_NOT_FOUND}),
            )
        ]

    entity_id = str(profile["entity_id"])
    runtime = anchor_summary_refresh.current_refresh_runtime()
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
        except Exception as exc:  # noqa: BLE001 - summary refresh is best-effort
            logger.warning(f"[anchor_summary] refresh request failed: {exc}")
    try:
        view = await asyncio.to_thread(
            anchor_summary_store.summary_view,
            entity_id,
            facts=profile.get("facts") or [],
        )
    except Exception as exc:  # noqa: BLE001 - summary must not break anchor_get
        logger.warning(f"[anchor_summary] summary read failed: {exc}")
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
        except Exception as exc:  # noqa: BLE001 - summary refresh is best-effort
            logger.warning(f"[anchor_summary] access trigger failed: {exc}")
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "ok": True,
                    "anchor": profile,
                    "summary_refresh_requested": refresh_requested,
                }
            ),
        )
    ]


@register("anchor_list")
async def _handle_anchor_list(arguments: dict[str, Any]) -> list[TextContent]:
    query = str(arguments.get("query") or "")
    limit = max(1, min(int_arg(arguments, "limit", 20), 100))
    include_implicit = bool(arguments.get("include_implicit", False))
    context = require_tenant_context()
    await asyncio.to_thread(
        memory_anchors.ensure_default_anchors,
        context.user_id,
        context=context,
    )
    rows = await asyncio.to_thread(
        memory_anchors.list_anchors,
        query,
        limit=limit,
        include_implicit=include_implicit,
    )
    return [
        TextContent(
            type="text",
            text=dumps({"anchors": rows, "count": len(rows)}),
        )
    ]
