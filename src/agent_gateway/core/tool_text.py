"""Fixed-English MCP tool parameter descriptions.

Tool and parameter descriptions are always English; this layer is not tied to `GATEWAY_LANG`.
Keys are semantic, so text shared by several tools is defined once.
"""

from __future__ import annotations

from agent_gateway.core.l10n import MissingText

MissingParamText = MissingText

PARAM_DESCRIPTIONS: dict[str, str] = {
    "param.memory_content": (
        "One fact, stated directly. Do not include background, scenario, or reasons; "
        "put those in context."
    ),
    "param.memory_context": (
        "Background that makes the fact understandable: the situation, problem, "
        "or trigger that produced it; when and where it applies; which items it "
        "relates to. Do not put validation status, to-do notes, or 'why we keep "
        "this' remarks here."
    ),
    "param.memory_type": (
        "Optional memory type, e.g. decision, preference, bug, convention"
    ),
    "param.memory_importance": (
        "Optional 1-10 importance. Contradiction checks skip values at or above "
        "the configured protect threshold."
    ),
    "param.memory_protected": (
        "Optional flag; protected memories are never archived or retired by the "
        "weekly maintenance pass."
    ),
    "param.source_files": "Optional file paths this fact is about",
    "param.source_url": "Optional URL this fact came from",
    "param.memories": (
        "Facts to write; same semantics as remember's content and context."
    ),
    "param.keywords": (
        "Required. 2-5 keywords or short phrases; the main query. "
        "Chinese and English are supported"
    ),
    "param.query": (
        "Optional. One sentence describing what you are looking for; searched in a "
        "second pass and merged with the keyword results"
    ),
    "param.max_results": "Max results",
    "param.since_days": "Days back to look; default 3",
    "param.offset": "Number of results to skip before returning; default 0",
    "param.catch_up_max_chars": (
        "Max JSON characters returned; default 24000, 0 = unlimited"
    ),
    "param.recall_max_chars": (
        "Max JSON characters returned; default 24000, 0 = unlimited. Related rows "
        "are dropped when the primary results fill the budget"
    ),
    "param.anchor": "Anchor entity ID, canonical name, or alias.",
    "param.refresh": (
        "Request an asynchronous background summary refresh; returns current cache "
        "without waiting; default false"
    ),
    "param.anchor_query": "Optional substring to filter anchors by name or alias.",
    "param.anchor_limit": "Max anchors returned; default 20, max 100",
    "param.anchor_include_implicit": (
        "Include the default implicit self anchor; default false"
    ),
    "param.memory_ids": "Memory IDs",
    "param.memory_node_id": (
        "A valid memory UUID returned by recall, remember, or memory_graph. "
        "Project names, file paths, and free text are not accepted. "
        "A cold point id is still accepted"
    ),
    "param.memory_edge": (
        "Edge to follow: supersedes (version chain), episode (same event), "
        "derived_from (cold sources), disputes, relates, mentions, "
        "synapse (neuron links), associative (multi-hop path)"
    ),
    "param.memory_direction": (
        "up follows to_id -> from_id, down follows from_id -> to_id, both (default)"
    ),
    "param.expand_hops": "Hops to walk from the start neuron; default 2, max 10",
    "param.expand_budget": (
        "Max neurons visited per call; defaults to 500 and truncates the result"
    ),
    "param.memory_id": "Memory ID to delete",
    "param.point_id": "Optional point ID",
    "param.layer": "Layer to delete from; default hot",
    "param.layers": "Layers to search: hot, cold, or both; default both",
    "param.include_superseded": (
        "Include memories retired by a newer revision (history); deleted memories "
        "are never returned"
    ),
    "param.bit": "Bit index; 0 = summarized, 1 = retired",
    "param.bit_value": "1 = set, 0 = reset",
    "param.graph_query": (
        "Optional. Symbol name or file path to locate; omit with file_path to "
        "list files, otherwise returns a graph overview"
    ),
    "param.graph_target": (
        "Required. Symbol name, Class.method, file path, or file:<path> to analyze"
    ),
    "param.graph_direction": (
        "callers, callees, or both; callers means incoming references"
    ),
    "param.graph_depth": "Max hops to traverse; default 2",
    "param.graph_include_stale": (
        "Include edges marked stale after a file changed; default false"
    ),
    "param.graph_include_callers": (
        "Include one-hop topCallers for each result; default false"
    ),
    "param.file_path": (
        "Optional. Restrict to a file path (fuzzy match); lists files when "
        "query is omitted"
    ),
    "param.symbol_kind": "Optional. Restrict to a symbol kind (class/fun/val/...)",
    "param.project_dir": (
        "Absolute path to the target project being queried or analyzed; "
        "not the current session's working directory"
    ),
    "param.project_id": "Registered project id; alternative to a registered path",
    "param.recall_project_path": (
        "Optional registered project path; applies its memory.retrievalMode "
        "as the recall scope mode"
    ),
    "param.parent_name": "Registered tool name, e.g. check/write/think",
    "param.resource_path": (
        "Path relative to the tool directory, e.g. references/durable-context.md"
    ),
    "param.websearch_query": "Search query; Chinese and English are supported",
    "param.websearch_limit": "Max results; default 5",
    "param.fetch_top": "Read the top N result pages as Markdown; default 0, max 3",
    "param.max_chars": "Max Markdown chars per page; default 6000",
    "param.engines": "Optional comma-separated engines; default is a language-aware cascade",
    "param.read_url": "Absolute http/https URL to read",
    "param.read_max_chars": "Max Markdown chars to return; 0 = unlimited (default)",
    "param.read_use_proxy": (
        "Allow third-party readers (defuddle.md, r.jina.ai) when local extraction "
        "fails or is a login shell; only for public, non-sensitive URLs"
    ),
    "param.usage_cost_date": (
        "Optional date in YYYY-MM-DD; defaults to today in the selected timezone"
    ),
    "param.usage_cost_timezone": (
        "Optional IANA timezone name such as Asia/Shanghai; defaults to the system timezone"
    ),
    "param.usage_cost_days": (
        "Optional non-negative integer days to count back from date/today; "
        "0 = only that day (default)"
    ),
}


def param_text(key: str) -> str:
    try:
        return PARAM_DESCRIPTIONS[key]
    except KeyError:
        raise MissingParamText(f"unregistered parameter text key: {key!r}") from None
