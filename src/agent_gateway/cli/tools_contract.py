"""MCP tool catalog introspected from the live MCPServer registration."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp.server import MCPServer
from mcp.types import TextContent

from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    MCP_SERVICE_NAME,
    ERROR_NAMESPACES,
    TOOL_STATUS_ERROR,
    TOOL_STATUS_NO_MATCH,
    TOOL_STATUS_OK,
    is_registered_error,
)
from agent_gateway.core.tool_defaults import (
    TOOL_ARG_DEFAULTS,
    TOOL_DEFAULTS_ENV_KEY,
)
from agent_gateway.services.mcp.server_tools import register_tools
from agent_gateway.services.mesh.tools import register_mesh_tools

SERVER_TOOL_NAMES: tuple[str, ...] = (
    "remember",
    "remember_batch",
    "recall",
    "anchor_get",
    "anchor_list",
    "catch_up",
    "forget",
    "set_memory_processed",
    "memory_get",
    "memory_graph",
    "memory_expand",
    "project_lookup",
    "project_impact",
    "tool_resource",
    "websearch_engine",
    "read_url",
    "usage_cost",
)
MESH_TOOL_NAMES: tuple[str, ...] = (
    "service_list",
    "service_send",
    "service_inbox",
    "service_start",
    "service_heartbeat",
    "service_probe",
    "service_register",
    "service_deregister",
)
CATEGORIES: dict[str, str] = {
    "remember": "memory",
    "remember_batch": "memory",
    "recall": "memory",
    "anchor_get": "memory_anchor",
    "anchor_list": "memory_anchor",
    "catch_up": "memory",
    "forget": "memory",
    "set_memory_processed": "memory",
    "memory_get": "memory_graph",
    "memory_graph": "memory_graph",
    "memory_expand": "memory_graph",
    "project_lookup": "project_graph",
    "project_impact": "project_graph",
    "tool_resource": "resource",
    "websearch_engine": "web",
    "read_url": "web",
    "usage_cost": "usage",
    "service_list": "mesh",
    "service_send": "mesh",
    "service_inbox": "mesh",
    "service_start": "mesh",
    "service_heartbeat": "mesh",
    "service_probe": "mesh",
    "service_register": "mesh",
    "service_deregister": "mesh",
}
READ_ERRORS = sorted(ERROR_NAMESPACES["read"])
MESH_ERRORS = sorted(ERROR_NAMESPACES["mesh"])
GRAPH_STATUSES = [TOOL_STATUS_OK, TOOL_STATUS_NO_MATCH, TOOL_STATUS_ERROR]


def _tool_payload(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "input_schema", None)
    if schema is None and hasattr(tool, "model_dump"):
        schema = tool.model_dump(by_alias=True).get("inputSchema") or {}
    schema = json.loads(json.dumps(schema or {}, ensure_ascii=False))
    properties = schema.get("properties") or {}
    defaults = {
        name: spec["default"]
        for name, spec in properties.items()
        if isinstance(spec, dict) and "default" in spec
    }
    return {
        "name": tool.name,
        "description": tool.description or "",
        "input_schema": schema,
        "required": list(schema.get("required") or []),
        "properties": sorted(properties),
        "defaults": defaults,
    }


def _error_codes_for(name: str) -> list[str]:
    if name in ("anchor_get", "anchor_list"):
        return ["anchor_not_found"] if name == "anchor_get" else []
    if name == "read_url":
        return READ_ERRORS
    if name in MESH_TOOL_NAMES:
        return MESH_ERRORS
    return []


def _response_for(name: str) -> dict[str, Any]:
    if name in ("project_lookup", "project_impact"):
        return {
            "content": "text",
            "format": "json",
            "status_values": GRAPH_STATUSES,
            "status_field": "status",
            "trace_id_field": "trace_id",
        }
    if name == "anchor_get":
        return {
            "content": "text",
            "format": "json",
            "fields": ["ok", "anchor", "error_code", "summary_refresh_requested"],
        }
    if name in MESH_TOOL_NAMES:
        return {
            "content": "text",
            "format": "json",
            "fields": ["ok", "error_code", "detail"],
            "disabled_shape": {"ok": False, "error_code": "mesh_disabled"},
        }
    if name == "read_url":
        return {
            "content": "text",
            "format": "json",
            "fields": [
                "ok",
                "id",
                "requested_url",
                "url",
                "title",
                "markdown",
                "chars",
                "truncated",
                "tier",
                "attempts",
                "error_code",
                "message",
                "failure_kind",
                "hint",
            ],
        }
    if name == "recall":
        return {
            "content": "text",
            "format": "json",
            "fields": [
                "results",
                "candidates",
                "related",
                "anchors",
                "status",
                "truncated",
                "remaining",
                "trace_id",
            ],
            "status_values": ["ok", "weak_match", "no_match", "empty"],
        }
    return {
        "content": "text",
        "format": "json",
        "fields": ["ok", "results", "error", "success"],
        "notes": "handler-specific JSON; error field is a message when no stable code applies",
    }


def _introspect_tools() -> list[dict[str, Any]]:
    mcp = MCPServer("contract-probe")

    async def fake(arguments: dict[str, Any]) -> list[TextContent]:
        return []

    register_tools(mcp, {name: fake for name in SERVER_TOOL_NAMES})
    register_mesh_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    payloads: list[dict[str, Any]] = []
    for tool in tools:
        item = _tool_payload(tool)
        name = item["name"]
        if name not in CATEGORIES:
            raise ValueError(f"unregistered MCP tool category: {name}")
        item["category"] = CATEGORIES[name]
        item["source"] = (
            "services.mcp.server_tools.register_tools"
            if name in SERVER_TOOL_NAMES
            else "services.mesh.tools.register_mesh_tools"
        )
        item["error_codes"] = _error_codes_for(name)
        for code in item["error_codes"]:
            if not is_registered_error(code):
                raise ValueError(f"unregistered tool error code {code}: {name}")
        item["response"] = _response_for(name)
        payloads.append(item)
    return payloads


def tools_contract() -> dict[str, Any]:
    tools = _introspect_tools()
    names = [tool["name"] for tool in tools]
    if names != list(SERVER_TOOL_NAMES) + list(MESH_TOOL_NAMES):
        raise ValueError(f"tool registration order changed: {names}")
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "server": {
            "name": MCP_SERVICE_NAME,
            "version": "1.0.0",
            "transport": "mcp-streamable-http",
            "result_shape": {
                "structured_output": False,
                "content": [{"type": "text", "text": "string"}],
            },
        },
        "tool_count": len(tools),
        "tools": tools,
        "dynamic_tools": {
            "skill_tools": {
                "registered_by": "services.mcp.server_skills.register_skill_tools",
                "source": "<notes.dir>/MCP/Skills/**/*.md or SKILL.md",
                "name": "normalized skill name from frontmatter",
                "description": "frontmatter description",
                "input_schema": {"type": "object", "properties": {}},
                "structured_output": False,
                "enabled_flag": "frontmatter enable != false",
                "contract_note": (
                    "user-installed skills are dynamic and excluded from static tools"
                ),
            }
        },
        "arg_defaults": {
            "source": "core.tool_defaults.arg_default",
            "env": TOOL_DEFAULTS_ENV_KEY,
            "config_key": "server.mcp.toolDefaults",
            "table": json.loads(json.dumps(TOOL_ARG_DEFAULTS, ensure_ascii=False)),
        },
    }
