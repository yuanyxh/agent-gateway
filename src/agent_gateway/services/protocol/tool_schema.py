"""MCP tool schema: names, descriptions, and input schemas.

Split out of server.py so the schema can be built and diffed without booting the
memory layer. Defaults shared with the handlers live here too: the schema's
`default` and the handler fallback must come from the same source.
"""

from __future__ import annotations

from typing import Any

from mcp.types import Tool

from agent_gateway.core.graph_defaults import (
    IMPACT_DEFAULT_DEPTH,
    IMPACT_DEFAULT_LIMIT,
    LOOKUP_DEFAULT_LIMIT,
)
from agent_gateway.core.memory_dimensions import (
    INTERACTION_TYPES,
    LANGUAGE_TYPES,
    MEMORY_ROLES,
    MEMORY_TASK_TYPES,
)
from agent_gateway.services.summarize.text import DEFAULT_MAX_TOKENS
from agent_gateway.core.tool_defaults import arg_default
from agent_gateway.core.tool_text import param_text

#: Default result limit for recall. Authoritative source is
#: `tool_defaults.arg_default` (config surface: gateway YAML `server.mcp.toolDefaults`); the
#: tool schema's default and the runtime fallback both use this constant, avoiding two
#: copies of the literal drifting into "schema declares 6, actually takes 8".
DEFAULT_RECALL_LIMIT = arg_default("recall", "limit")

DEFAULT_WEBSEARCH_LIMIT = max(1, min(arg_default("websearch_engine", "limit"), 10))
DEFAULT_WEBSEARCH_FETCH_TOP = max(
    0, min(arg_default("websearch_engine", "fetch_top"), 3)
)
DEFAULT_WEBSEARCH_MAX_CHARS = max(
    1000, min(arg_default("websearch_engine", "max_chars"), 10000)
)
DEFAULT_READ_MAX_CHARS = max(0, arg_default("read_url", "max_chars"))
DEFAULT_CATCH_UP_LIMIT = max(1, arg_default("catch_up", "limit"))
DEFAULT_CATCH_UP_MAX_CHARS = max(0, arg_default("catch_up", "max_chars"))
DEFAULT_GRAPH_LIMIT = 50
#: recall shares catch_up's budget so both tools bound their response the same way.
DEFAULT_RECALL_MAX_CHARS = DEFAULT_CATCH_UP_MAX_CHARS
DEFAULT_SUMMARIZE_MAX_TOKENS = DEFAULT_MAX_TOKENS


def _enum_text(values: tuple[str, ...]) -> str:
    """Join the dimension constants so schema text cannot drift from them."""
    return ", ".join(values)


TASK_TYPE_ENUM_TEXT = _enum_text(MEMORY_TASK_TYPES)
ROLE_ENUM_TEXT = _enum_text(MEMORY_ROLES)

#: Shared by build_tools and the registered signatures, so remember,
#: remember_batch and recall quote one generated list instead of a second copy.
TASK_TYPE_DESCRIPTION = (
    f"Optional cross-project task classification. One of: {TASK_TYPE_ENUM_TEXT}."
)
ROLE_DESCRIPTION = (
    f"Optional narrative role; stored as narrative_role. One of: {ROLE_ENUM_TEXT}."
)
RECALL_TASK_TYPE_DESCRIPTION = (
    f"Rank memories of this task type higher. One of: {TASK_TYPE_ENUM_TEXT}."
)
RECALL_ROLE_DESCRIPTION = (
    f"Rank memories with this narrative_role higher. One of: {ROLE_ENUM_TEXT}."
)

#: Structured dimensions accepted by remember and remember_batch. Values are
#: enums or ids; the service never infers them from text.
DIMENSION_PROPERTIES: dict[str, Any] = {
    "subsystem": {
        "type": "string",
        "description": "Optional subsystem name declared by the project.",
    },
    "task_type": {
        "type": "string",
        "enum": list(MEMORY_TASK_TYPES),
        "description": TASK_TYPE_DESCRIPTION,
    },
    "ticket": {
        "type": "string",
        "description": "Optional work-item id, e.g. a tracker key.",
    },
    "language": {
        "type": "string",
        "enum": list(LANGUAGE_TYPES),
        "description": "Optional language; detected from content when omitted.",
    },
    "interaction": {
        "type": "string",
        "enum": list(INTERACTION_TYPES),
        "description": "Optional user-interaction type.",
    },
    "session_id": {"type": "string", "description": "Optional session id."},
    "role": {
        "type": "string",
        "enum": list(MEMORY_ROLES),
        "description": ROLE_DESCRIPTION,
    },
}

#: Scoping is opt-in; omit these unless the user asks for a narrower result set.
RECALL_PROJECT_DESCRIPTION = (
    "Optional. Pass only when the user explicitly asks to scope results to "
    "this project; omit otherwise, since memory is shared across projects."
)
RECALL_TICKET_DESCRIPTION = (
    "Optional. Pass only when the user explicitly asks to scope results to "
    "this work item; omit otherwise."
)
RECALL_LANGUAGE_DESCRIPTION = (
    "Optional. Pass only when the user explicitly asks to filter memories by "
    "language; omit otherwise."
)
RECALL_FILTER_PROPERTIES: dict[str, Any] = {
    "project": {"type": "string", "description": RECALL_PROJECT_DESCRIPTION},
    "ticket": {"type": "string", "description": RECALL_TICKET_DESCRIPTION},
    "language": {
        "type": "string",
        "enum": list(LANGUAGE_TYPES),
        "description": RECALL_LANGUAGE_DESCRIPTION,
    },
}

RECALL_BOOST_PROPERTIES: dict[str, Any] = {
    "subsystem": {
        "type": "string",
        "description": "Rank memories from this subsystem higher.",
    },
    "task": {
        "type": "string",
        "description": "Rank memories recorded for this task higher.",
    },
    "task_type": {
        "type": "string",
        "enum": list(MEMORY_TASK_TYPES),
        "description": RECALL_TASK_TYPE_DESCRIPTION,
    },
    "role": {
        "type": "string",
        "enum": list(MEMORY_ROLES),
        "description": RECALL_ROLE_DESCRIPTION,
    },
    "session_id": {
        "type": "string",
        "description": "Rank memories from this session higher.",
    },
}

#: One batch item. Shared by build_tools and the registered tool signature so the
#: per-item descriptions and defaults stay single-sourced.
MEMORY_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "content": {
            "type": "string",
            "description": param_text("param.memory_content"),
        },
        "context": {
            "type": "string",
            "description": param_text("param.memory_context"),
        },
        "type": {
            "type": "string",
            "description": param_text("param.memory_type"),
        },
        "source_files": {
            "type": "array",
            "items": {"type": "string"},
            "description": param_text("param.source_files"),
        },
        "source_url": {
            "type": "string",
            "description": param_text("param.source_url"),
        },
        "agent_id": {
            "type": "string",
            "default": "unknown",
            "description": "Required when visibility=agent-specific.",
        },
        "visibility": {
            "type": "string",
            "enum": ["all", "agent-specific", "user-only"],
            "default": "all",
        },
        "tags": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "number", "default": 1.0},
        "importance": {
            "type": "integer",
            "minimum": 1,
            "maximum": 10,
            "default": 5,
            "description": param_text("param.memory_importance"),
        },
        "protected": {
            "type": "boolean",
            "default": False,
            "description": param_text("param.memory_protected"),
        },
        "supersedes": {"type": "array", "items": {"type": "string"}},
        "episode_id": {
            "type": "string",
            "description": "Optional group key; memories sharing it are recalled together.",
        },
        "project": {
            "type": "string",
            "description": "Optional project dimension, recorded for grouping.",
        },
        "task": {
            "type": "string",
            "description": "Optional task dimension, recorded for grouping.",
        },
        **DIMENSION_PROPERTIES,
    },
    "required": ["content"],
}

#: Fixed English tool descriptions; parameter guidance lives in `tool_text.PARAM_DESCRIPTIONS`.
TOOL_DESCRIPTIONS: dict[str, str] = {
    "remember": "Trigger: the moment you learn a durable fact, fix a bug, make a decision, or discover a reusable convention — record it immediately, do not wait until the session ends. content holds only the fact; context holds the situation and background that make it understandable. Pass supersedes with the id of the memory this fact replaces; the old entry is retired, not deleted.",
    "remember_batch": (
        "Batch version of remember; use it when several durable facts land at once. "
        "Same trigger as remember. "
        "Optional episode_id and dimensions apply to the whole batch."
    ),
    "recall": "Trigger: anytime you are unsure, blocked, debugging, about to change unfamiliar code, or the user refers to earlier work. Search shared memory, knowledge base, and notes first, before guessing or re-deriving. results are confirmed hits and may be empty; near misses promoted by the reranker carry promoted_candidate, and promoted or rerank_rescued rows only appear with status weak_match. candidates are unconfirmed entry points, each carrying a reason (below_floor / filter_miss); rows the reranker rejected are dropped. Short queries may return term-matched rejects flagged rerank_rescued. A short or empty result does not mean the store is empty; same-episode context is returned in related. Matched memory anchors are returned in anchors with a bounded profile.",
    "anchor_get": "Trigger: you need all active anchor-worthy facts, supporting memories, related anchor profiles, and the cached profile summary for one memory anchor. Accepts an anchor entity ID, canonical name, or alias.",
    "anchor_list": "Trigger: you need to inspect or search memory anchors. Lists active anchors with cached summary previews and refresh status; the implicit self anchor is hidden by default.",
    "catch_up": "Trigger: the user asks about recent work, current progress, or unresolved items. Do not substitute git log.",
    "forget": "Trigger: the user asks to delete a memory, or a memory is wrong or outdated. Deletes it permanently.",
    "project_lookup": "Locate a symbol or file and return its definition. Prefer over grep for definition lookup. Omit query for a graph overview (files, symbols, edges, languages), or omit query and set file_path to list files under that path. Pass include_callers=true to include one-hop caller context.",
    "project_impact": "Find callers or callees of a symbol with multi-hop traversal. Prefer over grep to answer what a change affects.",
    "tool_resource": "Load a file under references or a script under scripts when instructed.",
    "set_memory_processed": "Set or reset the processed bit of memories. Idempotent.",
    "memory_get": "Trigger: you have a memory id from recall or remember and need its full body, lifecycle status, or an archived entry.",
    "memory_expand": "Trigger: you already hold one memory id and want to jump along the neuron graph quickly. Walks the in-memory graph only: no SQL, no embedding, no LLM.",
    "memory_graph": "Trigger: you need the version chain, episode group, contradictions, source chain, synapses, or associative path around one memory id. Follows edges until the chain ends.",
    "websearch_engine": "Trigger: the user needs current web information or asks to search online. Returns result links and, when fetch_top>0, Markdown text of top pages.",
    "read_url": "Trigger: a link or URL needs to be read as page content. Returns the page as Markdown.",
    "usage_cost": "Trigger: you need the token usage or computed cost of proxied model calls for a day or a lookback range. Returns usage and cost per provider and model for the selected day and optional preceding days (defaults to today in the system timezone; days=0 means only that day).",
}


def build_tools() -> list[Tool]:
    tools = [
        Tool(
            name="remember",
            description=TOOL_DESCRIPTIONS["remember"],
            input_schema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": param_text("param.memory_content"),
                    },
                    "context": {
                        "type": "string",
                        "description": param_text("param.memory_context"),
                    },
                    "type": {
                        "type": "string",
                        "description": param_text("param.memory_type"),
                    },
                    "source_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": param_text("param.source_files"),
                    },
                    "source_url": {
                        "type": "string",
                        "description": param_text("param.source_url"),
                    },
                    "agent_id": {
                        "type": "string",
                        "default": "unknown",
                        "description": "Required when visibility=agent-specific.",
                    },
                    "visibility": {
                        "type": "string",
                        "enum": ["all", "agent-specific", "user-only"],
                        "default": "all",
                    },
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "confidence": {"type": "number", "default": 1.0},
                    "importance": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 5,
                        "description": param_text("param.memory_importance"),
                    },
                    "protected": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.memory_protected"),
                    },
                    "supersedes": {"type": "array", "items": {"type": "string"}},
                    "disputed_by": {"type": "array", "items": {"type": "string"}},
                    "episode_id": {
                        "type": "string",
                        "description": "Optional group key; memories sharing it are recalled together.",
                    },
                    "project": {
                        "type": "string",
                        "description": "Optional project dimension, recorded for grouping.",
                    },
                    "project_path": {
                        "type": "string",
                        "description": param_text("param.recall_project_path"),
                    },
                    "project_id": {
                        "type": "string",
                        "description": param_text("param.project_id"),
                    },
                    "task": {
                        "type": "string",
                        "description": "Optional task dimension, recorded for grouping.",
                    },
                    **DIMENSION_PROPERTIES,
                },
                "required": ["content"],
            },
        ),
        Tool(
            name="remember_batch",
            description=TOOL_DESCRIPTIONS["remember_batch"],
            input_schema={
                "type": "object",
                "properties": {
                    "memories": {
                        "type": "array",
                        "description": param_text("param.memories"),
                        "items": MEMORY_ITEM_SCHEMA,
                    },
                    "episode_id": {
                        "type": "string",
                        "description": (
                            "Optional group key applied to every memory in the "
                            "batch that does not set its own."
                        ),
                    },
                    "project": {
                        "type": "string",
                        "description": (
                            "Optional project dimension applied to every memory "
                            "in the batch that does not set its own."
                        ),
                    },
                    "project_path": {
                        "type": "string",
                        "description": param_text("param.recall_project_path"),
                    },
                    "project_id": {
                        "type": "string",
                        "description": param_text("param.project_id"),
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "Optional task dimension applied to every memory "
                            "in the batch that does not set its own."
                        ),
                    },
                    **DIMENSION_PROPERTIES,
                },
                "required": ["memories"],
            },
        ),
        Tool(
            name="recall",
            description=TOOL_DESCRIPTIONS["recall"],
            input_schema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": param_text("param.keywords"),
                    },
                    "query": {
                        "type": "string",
                        "description": param_text("param.query"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": DEFAULT_RECALL_LIMIT,
                        "description": param_text("param.max_results"),
                    },
                    "max_chars": {
                        "type": "integer",
                        "default": DEFAULT_RECALL_MAX_CHARS,
                        "description": param_text("param.recall_max_chars"),
                    },
                    "include_archived": {"type": "boolean", "default": False},
                    "include_superseded": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.include_superseded"),
                    },
                    "layers": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["hot", "cold"]},
                        "description": param_text("param.layers"),
                    },
                    "agent_id": {
                        "type": "string",
                        "default": "unknown",
                        "description": "Required when visibility=agent-specific.",
                    },
                    "project_path": {
                        "type": "string",
                        "description": param_text("param.recall_project_path"),
                    },
                    "project_id": {
                        "type": "string",
                        "description": param_text("param.project_id"),
                    },
                    **RECALL_FILTER_PROPERTIES,
                    **RECALL_BOOST_PROPERTIES,
                },
                "required": ["keywords"],
            },
        ),
        Tool(
            name="anchor_get",
            description=TOOL_DESCRIPTIONS["anchor_get"],
            input_schema={
                "type": "object",
                "properties": {
                    "anchor": {
                        "type": "string",
                        "description": param_text("param.anchor"),
                    },
                    "refresh": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.refresh"),
                    },
                },
                "required": ["anchor"],
            },
        ),
        Tool(
            name="anchor_list",
            description=TOOL_DESCRIPTIONS["anchor_list"],
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": param_text("param.anchor_query"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": param_text("param.anchor_limit"),
                    },
                    "include_implicit": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.anchor_include_implicit"),
                    },
                },
            },
        ),
        Tool(
            name="catch_up",
            description=TOOL_DESCRIPTIONS["catch_up"],
            input_schema={
                "type": "object",
                "properties": {
                    "since_days": {
                        "type": "number",
                        "description": param_text("param.since_days"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": DEFAULT_CATCH_UP_LIMIT,
                        "description": param_text("param.max_results"),
                    },
                    "offset": {
                        "type": "integer",
                        "default": 0,
                        "description": param_text("param.offset"),
                    },
                    "max_chars": {
                        "type": "integer",
                        "default": DEFAULT_CATCH_UP_MAX_CHARS,
                        "description": param_text("param.catch_up_max_chars"),
                    },
                    "include_superseded": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.include_superseded"),
                    },
                    "agent_id": {
                        "type": "string",
                        "default": "unknown",
                        "description": "Required when visibility=agent-specific.",
                    },
                },
            },
        ),
        Tool(
            name="forget",
            description=TOOL_DESCRIPTIONS["forget"],
            input_schema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": param_text("param.memory_id"),
                    },
                    "point_id": {
                        "type": "string",
                        "description": param_text("param.point_id"),
                    },
                    "layer": {
                        "type": "string",
                        "enum": ["hot", "cold", "all"],
                        "default": "hot",
                        "description": param_text("param.layer"),
                    },
                },
            },
        ),
        Tool(
            name="set_memory_processed",
            description=TOOL_DESCRIPTIONS["set_memory_processed"],
            input_schema={
                "type": "object",
                "properties": {
                    "memory_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": param_text("param.memory_ids"),
                    },
                    "bit": {
                        "type": "integer",
                        "default": 0,
                        "description": param_text("param.bit"),
                    },
                    "value": {
                        "type": "integer",
                        "default": 1,
                        "description": param_text("param.bit_value"),
                    },
                },
                "required": ["memory_ids"],
            },
        ),
        Tool(
            name="memory_get",
            description=TOOL_DESCRIPTIONS["memory_get"],
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": param_text("param.memory_node_id"),
                    },
                },
                "required": ["node_id"],
            },
        ),
        Tool(
            name="memory_expand",
            description=TOOL_DESCRIPTIONS["memory_expand"],
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": param_text("param.memory_node_id"),
                    },
                    "hops": {
                        "type": "integer",
                        "default": 2,
                        "description": param_text("param.expand_hops"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": param_text("param.max_results"),
                    },
                    "budget": {
                        "type": "integer",
                        "default": 500,
                        "description": param_text("param.expand_budget"),
                    },
                },
                "required": ["node_id"],
            },
        ),
        Tool(
            name="memory_graph",
            description=TOOL_DESCRIPTIONS["memory_graph"],
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": param_text("param.memory_node_id"),
                    },
                    "edge": {
                        "type": "string",
                        "enum": [
                            "supersedes",
                            "episode",
                            "derived_from",
                            "disputes",
                            "relates",
                            "mentions",
                            "fact",
                            "synapse",
                            "associative",
                        ],
                        "default": "supersedes",
                        "description": param_text("param.memory_edge"),
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["up", "down", "both"],
                        "default": "both",
                        "description": param_text("param.memory_direction"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": DEFAULT_GRAPH_LIMIT,
                        "description": param_text("param.max_results"),
                    },
                },
                "required": ["node_id"],
            },
        ),
        # ── Project tools ──
        Tool(
            name="project_lookup",
            description=TOOL_DESCRIPTIONS["project_lookup"],
            input_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": param_text("param.project_dir"),
                    },
                    "project_id": {
                        "type": "string",
                        "description": param_text("param.project_id"),
                    },
                    "query": {
                        "type": "string",
                        "description": param_text("param.graph_query"),
                    },
                    "kind": {
                        "type": "string",
                        "description": param_text("param.symbol_kind"),
                    },
                    "file_path": {
                        "type": "string",
                        "description": param_text("param.file_path"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": LOOKUP_DEFAULT_LIMIT,
                        "description": param_text("param.max_results"),
                    },
                    "include_callers": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.graph_include_callers"),
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="project_impact",
            description=TOOL_DESCRIPTIONS["project_impact"],
            input_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": param_text("param.project_dir"),
                    },
                    "project_id": {
                        "type": "string",
                        "description": param_text("param.project_id"),
                    },
                    "target": {
                        "type": "string",
                        "description": param_text("param.graph_target"),
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["callers", "callees", "both"],
                        "default": "callers",
                        "description": param_text("param.graph_direction"),
                    },
                    "depth": {
                        "type": "integer",
                        "default": IMPACT_DEFAULT_DEPTH,
                        "description": param_text("param.graph_depth"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": IMPACT_DEFAULT_LIMIT,
                        "description": param_text("param.max_results"),
                    },
                    "includeStale": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.graph_include_stale"),
                    },
                },
                "required": ["target"],
            },
        ),
        Tool(
            name="tool_resource",
            description=TOOL_DESCRIPTIONS["tool_resource"],
            input_schema={
                "type": "object",
                "properties": {
                    "parentName": {
                        "type": "string",
                        "description": param_text("param.parent_name"),
                    },
                    "path": {
                        "type": "string",
                        "description": param_text("param.resource_path"),
                    },
                },
                "required": ["parentName", "path"],
            },
        ),
        Tool(
            name="websearch_engine",
            description=TOOL_DESCRIPTIONS["websearch_engine"],
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": param_text("param.websearch_query"),
                    },
                    "limit": {
                        "type": "integer",
                        "default": DEFAULT_WEBSEARCH_LIMIT,
                        "description": param_text("param.websearch_limit"),
                    },
                    "fetch_top": {
                        "type": "integer",
                        "default": DEFAULT_WEBSEARCH_FETCH_TOP,
                        "description": param_text("param.fetch_top"),
                    },
                    "max_chars": {
                        "type": "integer",
                        "default": DEFAULT_WEBSEARCH_MAX_CHARS,
                        "description": param_text("param.max_chars"),
                    },
                    "engines": {
                        "type": "string",
                        "description": param_text("param.engines"),
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="read_url",
            description=TOOL_DESCRIPTIONS["read_url"],
            input_schema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": param_text("param.read_url"),
                    },
                    "max_chars": {
                        "type": "integer",
                        "default": DEFAULT_READ_MAX_CHARS,
                        "description": param_text("param.read_max_chars"),
                    },
                    "use_proxy": {
                        "type": "boolean",
                        "default": False,
                        "description": param_text("param.read_use_proxy"),
                    },
                },
                "required": ["url"],
            },
        ),
        Tool(
            name="usage_cost",
            description=TOOL_DESCRIPTIONS["usage_cost"],
            input_schema={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": param_text("param.usage_cost_date"),
                    },
                    "timezone": {
                        "type": "string",
                        "description": param_text("param.usage_cost_timezone"),
                    },
                    "days": {
                        "type": "integer",
                        "minimum": 0,
                        "description": param_text("param.usage_cost_days"),
                    },
                },
            },
        ),
    ]
    return tools
