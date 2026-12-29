"""Mirror memory-store writes into the node/edge graph through projection."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.core import storage
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import graph, projection, store
from agent_gateway.services.memory.dimensions import GROUPING_DIMENSIONS


def fact_from_data(data: str) -> str:
    """mem0 stores `fact\nContext: context`; the graph keeps only the fact."""
    return str(data or "").rsplit("\nContext: ", 1)[0]


def _scope(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _graph_path(context: TenantContext | None, db_path: str | None) -> str | None:
    if db_path:
        return db_path
    scope = _scope(context)
    return str(Path(scope.root).expanduser() / storage.MEMORY_GRAPH_DB)


def record_hot_memory(
    memory_id: str,
    content: str,
    metadata: dict[str, Any],
    *,
    supersedes: tuple[str, ...] = (),
    created_at: str = "",
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> None:
    """Register a hot memory plus its supersede and episode edges."""
    if not memory_id:
        return
    meta = dict(metadata or {})
    payload = {
        "node_id": memory_id,
        "content": content,
        "metadata": meta,
        "supersedes": [sid for sid in supersedes if sid],
        "created_at": created_at or str(meta.get("created_at") or ""),
    }
    projection.project_one(_scope(context), "hot", payload, db_path=db_path)


def record_hot_status(
    memory_ids: list[str],
    status: str,
    *,
    superseded_by: str = "",
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> None:
    """Propagate a lifecycle change into the node table and the version chain."""
    if not memory_ids:
        return
    scope = _scope(context)
    for memory_id in memory_ids:
        record = projection.project_status(
            scope,
            "hot",
            memory_id,
            status,
            superseded_by=superseded_by,
            generation=projection.next_generation(),
        )
        projection.apply_record(scope, record, db_path=db_path)


def inherit_source_dimensions(
    source_memory_ids: list[str] | None, db_path: str | None = None
) -> dict[str, str]:
    """Dimensions every source memory agrees on; disagreement drops the key."""
    ids = [str(item) for item in source_memory_ids or [] if item]
    if not ids:
        return {}
    nodes = store.get_nodes(ids, db_path=db_path)
    agreed: dict[str, str] = {}
    for key in GROUPING_DIMENSIONS:
        values = {
            str((node.get("metadata") or {}).get(key) or "") for node in nodes.values()
        }
        values.discard("")
        if len(values) == 1:
            agreed[key] = values.pop()
    return agreed


def record_cold_memory(
    point_id: str,
    content: str,
    *,
    source_file: str = "",
    source_memory_ids: list[str] | None = None,
    episode_id: str = "",
    dimensions: dict[str, str] | None = None,
    created_at: str = "",
    importance: int = 5,
    importance_source: str = "default",
    protected: bool = False,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> str:
    """Register a cold point and link it back to the hot memories it came from."""
    body_hash = store.content_hash(content)
    from agent_gateway.core.scope import current_scope_filter, request_scope_id

    resolved = _scope(context)
    filt = current_scope_filter()
    scope_id = filt.active_scope_id if filt is not None else request_scope_id(resolved)
    node_id = store.cold_node_id(source_file, body_hash, scope_id)
    payload = {
        "node_id": node_id,
        "point_id": point_id,
        "content": content,
        "source_file": source_file,
        "source_memory_ids": list(source_memory_ids or []),
        "episode_id": episode_id,
        "created_at": created_at or datetime.now().isoformat(),
        "metadata": {
            **dict(dimensions or {}),
            "importance": int(importance),
            "importance_source": importance_source,
            "protected": bool(protected),
            "scope_id": scope_id,
            "owner_scope_id": scope_id,
            "visibility_scope_id": scope_id,
        },
    }
    projection.project_one(_scope(context), "cold", payload, db_path=db_path)
    return node_id


def record_dispute(
    left_id: str,
    right_id: str,
    reason: str = "",
    *,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> None:
    """One edge per disputed pair; the pair is symmetric, so it is stored once."""
    if not left_id or not right_id or left_id == right_id:
        return
    first, second = sorted((left_id, right_id))
    graph.add_edge(
        first,
        second,
        "disputes",
        metadata={"reason": reason},
        db_path=_graph_path(context, db_path),
    )
