"""Read-only memory graph tools: one node's body and one node's chains.

Both tools read the SQLite node/edge registry; bodies are fetched from the store
that owns them (Mem0, Qdrant, or the notes tree), so an archived node stays
readable after it leaves retrieval.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from mcp.types import TextContent

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.scope import (
    current_scope_filter,
    metadata_visible,
    node_visible,
)
from agent_gateway.core.settings import NotesSettings, StorageLayout
from agent_gateway.core.tenant import require_tenant_context
from agent_gateway.core.runtime_state import get_hot_memory, get_qdrant
from agent_gateway.services.mcp.server_tool_schema import DEFAULT_GRAPH_LIMIT
from agent_gateway.services.mcp.server_utils import dumps, int_arg
from agent_gateway.services.memory import graph, graph_index, network, store

logger = setup_logging("server")

MAX_GRAPH_NODES = 500


def _reply(payload: dict[str, Any]) -> list[TextContent]:
    return [TextContent(type="text", text=dumps(payload))]


def _hot_content(node_id: str) -> str:
    hot = get_hot_memory()
    if hot is None:
        return ""
    row = hot.get(node_id) or {}
    content = str(row.get("memory") or row.get("content") or "")
    if content:
        return content
    from agent_gateway.services.memory import archive as memory_archive

    payload = memory_archive.get_archived_payload(hot, node_id)
    if payload is None:
        return ""
    return str(
        payload.get("data") or payload.get("content") or payload.get("memory") or ""
    )


def _cold_content(node: dict[str, Any]) -> str:
    point_id = str((node.get("metadata") or {}).get("point_id") or "")
    qdrant = get_qdrant()
    if not qdrant or not point_id:
        return ""
    layout = StorageLayout.from_config(require_tenant_context())
    points = qdrant.retrieve(
        collection_name=layout.cold_collection, ids=[point_id], with_payload=True
    )
    if not points:
        return ""
    payload = dict(points[0].payload or {})
    filt = current_scope_filter()
    if filt is not None:
        meta = dict(payload.get("metadata") or {})
        for key in ("owner_scope_id", "visibility_scope_id", "scope_id"):
            if key in payload and key not in meta:
                meta[key] = payload[key]
        if any(
            meta.get(k) for k in ("owner_scope_id", "visibility_scope_id", "scope_id")
        ):
            if not metadata_visible(meta, filt):
                return ""
    return str(payload.get("content") or "")


def _note_content(node: dict[str, Any]) -> str:
    rel = str(node.get("source_file") or "")
    notes_dir = NotesSettings.from_config(require_tenant_context()).notes_dir
    if not rel or not notes_dir:
        return ""
    root = os.path.realpath(notes_dir)
    path = os.path.realpath(os.path.join(root, rel))
    if path != root and not path.startswith(root + os.sep):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def read_node_content(node: dict[str, Any]) -> str:
    layer = str(node.get("layer") or "")
    if layer == "hot":
        return _hot_content(str(node.get("node_id") or ""))
    if layer == "cold":
        return _cold_content(node)
    if layer == "note":
        return _note_content(node)
    return ""


def _resolve(node_id: str) -> dict[str, Any] | None:
    """A tool caller may hand back the Qdrant point id instead of the node id."""
    node = store.get_node(node_id) or store.find_node_by_point_id(node_id)
    if node is None:
        return None
    filt = current_scope_filter()
    if filt is not None and not node_visible(node, filt):
        return None
    return node


def _node_visible(node_id: str, scope_filter: Any) -> bool:
    if scope_filter is None:
        return True
    return store.get_node(node_id, scope_filter=scope_filter) is not None


def _neuron_visible(neuron_id: str, scope_filter: Any) -> bool:
    if scope_filter is None:
        return True
    try:
        members = network.members_of(neuron_id, limit=50)
    except Exception:
        return False
    if members:
        return all(
            _node_visible(str(member.get("node_id") or ""), scope_filter)
            for member in members
        )
    return _node_visible(neuron_id, scope_filter)


async def handle_memory_get(arguments: dict[str, Any]) -> list[TextContent]:
    node_id = str(arguments.get("node_id") or "").strip()
    if not node_id:
        return _reply({"error": "node_id is required"})
    node = _resolve(node_id)
    if node is None:
        logger.info(f"[memory-tool] memory_get miss: {node_id}")
        return _reply({"node_id": node_id, "found": False})
    try:
        content = await asyncio.to_thread(read_node_content, node)
    except Exception as e:  # noqa: BLE001 - one lookup must not break the tool
        logger.warning(f"[memory-tool] memory_get read failed for {node_id}: {e}")
        return _reply({"error": str(e)})
    if not content:
        logger.warning(
            f"[memory-tool] memory_get empty body: {node_id} layer={node.get('layer')}"
        )
    return _reply({"found": True, "node": node, "content": content})


async def handle_memory_expand(arguments: dict[str, Any]) -> list[TextContent]:
    node_id = str(arguments.get("node_id") or "").strip()
    if not node_id:
        return _reply({"error": "node_id is required"})
    hops = max(1, min(10, int_arg(arguments, "hops", 2)))
    limit = max(1, min(50, int_arg(arguments, "limit", 20)))
    budget = max(1, min(5000, int_arg(arguments, "budget", 500)))
    node = _resolve(node_id)
    if node is None:
        return _reply({"node_id": node_id, "found": False})
    canonical = str(node.get("node_id") or node_id)
    neuron_id = await asyncio.to_thread(network.neuron_of, canonical)
    if not neuron_id:
        return _reply({"node_id": canonical, "found": False})
    index = await asyncio.to_thread(graph_index.current)
    result = await asyncio.to_thread(
        index.expand, neuron_id, hops=hops, limit=limit, budget=budget
    )
    scope_filter = current_scope_filter()
    if scope_filter is not None:
        result = dict(result)
        result["neurons"] = [
            item
            for item in result.get("neurons") or []
            if all(
                _neuron_visible(str(path_id), scope_filter)
                for path_id in item.get("path") or []
            )
        ]
    return _reply(
        {"node_id": canonical, "neuron_id": neuron_id, "found": True, **result}
    )


async def handle_memory_graph(arguments: dict[str, Any]) -> list[TextContent]:
    node_id = str(arguments.get("node_id") or "").strip()
    if not node_id:
        return _reply({"error": "node_id is required"})
    edge = str(arguments.get("edge") or "supersedes").strip()
    direction = str(arguments.get("direction") or "both").strip()
    limit = max(
        1, min(int_arg(arguments, "limit", DEFAULT_GRAPH_LIMIT), MAX_GRAPH_NODES)
    )
    if edge not in (*graph.EDGE_TYPES, "synapse", "associative"):
        return _reply(
            {
                "error": "edge must be one of: "
                + ", ".join((*graph.EDGE_TYPES, "synapse", "associative"))
            }
        )
    if direction not in ("up", "down", "both"):
        return _reply({"error": "direction must be up, down or both"})
    node = _resolve(node_id)
    if node is None:
        logger.info(f"[memory-tool] memory_graph miss: {node_id}")
        return _reply({"node_id": node_id, "found": False})
    canonical = str(node.get("node_id") or node_id)
    if edge in ("synapse", "associative"):
        group = network.neuron_of(canonical) or str(
            (node.get("metadata") or {}).get("episode_id") or ""
        )
        if not group:
            return _reply(
                {"found": True, "node_id": canonical, "group": "", "links": []}
            )
        scope_filter = current_scope_filter()
        if edge == "synapse":
            links = []
            for link in await asyncio.to_thread(
                network.synapses_of, group, limit=limit
            ):
                if not _neuron_visible(str(link["other"]), scope_filter):
                    continue
                other = await asyncio.to_thread(network.get_neuron, link["other"])
                links.append(
                    {
                        "group": link["other"],
                        "weight": link["weight"],
                        "relation": link.get("relation") or "",
                        "status": link.get("status") or "",
                        "member_count": (other or {}).get("member_count", 0),
                    }
                )
            return _reply(
                {
                    "found": True,
                    "node_id": canonical,
                    "group": group,
                    "links": links,
                }
            )
        from agent_gateway.services.retrieval.arms.associative import spread

        result = await asyncio.to_thread(
            spread,
            [{"memory_id": canonical, "neuron_id": group, "activation": 1.0}],
            visited_cap=limit,
        )
        if scope_filter is not None:
            result = dict(result)
            result["activated"] = [
                item
                for item in result.get("activated") or []
                if _neuron_visible(str(item.get("neuron_id") or ""), scope_filter)
                and all(
                    _neuron_visible(str(step.get("neuron") or ""), scope_filter)
                    for step in item.get("path") or []
                    if isinstance(step, dict)
                )
            ]
        no_neighbor = all(
            item.get("neuron_id") == group for item in result["activated"]
        )
        return _reply(
            {
                "found": True,
                "node_id": canonical,
                "group": group,
                "activated": result["activated"],
                "visited": result["visited"],
                "truncated": result["truncated"],
                "no_neighbor": no_neighbor,
            }
        )
    scope_filter = current_scope_filter()
    try:
        if edge == "derived_from":
            result = await asyncio.to_thread(
                graph.walk_sources,
                canonical,
                max_nodes=limit,
                scope_filter=scope_filter,
            )
        else:
            result = await asyncio.to_thread(
                graph.walk,
                canonical,
                edge,
                direction=direction,
                max_nodes=limit,
                scope_filter=scope_filter,
            )
    except ValueError as e:
        return _reply({"error": str(e)})
    except Exception as e:  # noqa: BLE001 - graph reads must not crash the tool
        logger.warning(f"[memory-tool] memory_graph walk failed for {canonical}: {e}")
        return _reply({"error": str(e)})
    if result.get("truncated"):
        logger.info(
            f"[memory-tool] memory_graph truncated: {canonical} edge={edge} limit={limit}"
        )
    return _reply({"found": True, **result})
