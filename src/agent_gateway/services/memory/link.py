"""Mirror memory-store writes into the node/edge graph.

The graph is a side index: a failure here is logged and never blocks the memory
write itself, but it must be loud, because a silent failure shows up later as a
chain that cannot be traced.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_lifecycle import OWNER_AGENT_FIELD, VISIBILITY_FIELD
from agent_gateway.services.memory import graph, store
from agent_gateway.services.memory.dimensions import GROUPING_DIMENSIONS

logger = setup_logging("server")

_TITLE_CHARS = 120


def _title(content: str) -> tuple[str, bool]:
    line = " ".join(str(content or "").split())
    truncated = len(line) > _TITLE_CHARS
    return line[:_TITLE_CHARS], truncated


def fact_from_data(data: str) -> str:
    """mem0 stores `fact\\nContext: context`; the graph keeps only the fact."""
    return str(data or "").rsplit("\nContext: ", 1)[0]


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _tags(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(tag) for tag in value if tag]


def record_hot_memory(
    memory_id: str,
    content: str,
    metadata: dict[str, Any],
    *,
    supersedes: tuple[str, ...] = (),
    created_at: str = "",
    db_path: str | None = None,
) -> None:
    """Register a hot memory plus its supersede and episode edges."""
    if not memory_id:
        return
    try:
        meta = dict(metadata or {})
        episode_id = str(meta.get("episode_id") or "").strip()
        source_files = [str(item) for item in meta.get("source_files") or [] if item]
        title, title_truncated = _title(content)
        node_meta = {
            "point_id": memory_id,
            "episode_id": episode_id,
            "revision": meta.get("revision", 1),
            "supersedes": [sid for sid in supersedes if sid],
            "type": str(meta.get("type") or ""),
            "context": str(meta.get("context") or ""),
            "fact": str(meta.get("fact") or content),
            "project": str(meta.get("project") or ""),
            "subsystem": str(meta.get("subsystem") or ""),
            "task": str(meta.get("task") or ""),
            "task_type": str(meta.get("task_type") or ""),
            "ticket": str(meta.get("ticket") or ""),
            "language": str(meta.get("language") or ""),
            "interaction": str(meta.get("interaction") or ""),
            "session_id": str(meta.get("session_id") or ""),
            "narrative_role": str(meta.get("narrative_role") or ""),
            "source_files": source_files,
            "source_url": str(meta.get("source_url") or ""),
            "generated_by": str(meta.get("generated_by") or ""),
            # Upsert replaces metadata wholesale, so anything not listed here is
            # dropped on the next write.
            "level": _int(meta.get("level"), 0),
            "importance": _int(meta.get("importance"), 5),
            "importance_source": str(meta.get("importance_source") or "default"),
            "title_truncated": title_truncated,
            "protected": bool(meta.get("protected", False)),
            "tags": _tags(meta.get("tags")),
            "confidence": _float(meta.get("confidence"), 1.0),
            # Scope must survive the mirror: consolidation reads graph metadata.
            VISIBILITY_FIELD: str(meta.get(VISIBILITY_FIELD) or "all"),
            OWNER_AGENT_FIELD: str(meta.get(OWNER_AGENT_FIELD) or "unknown"),
        }
        store.upsert_node(
            memory_id,
            layer="hot",
            status=str(meta.get("status") or "active"),
            content_hash_value=store.content_hash(content),
            type=str(meta.get("type") or ""),
            title=title,
            source_file=source_files[0] if source_files else "",
            created_at=created_at or str(meta.get("created_at") or ""),
            metadata=node_meta,
            db_path=db_path,
        )
        edges = [
            (memory_id, sid, "supersedes") for sid in supersedes if sid != memory_id
        ]
        if episode_id:
            members = store.find_nodes_by_metadata(
                "episode_id",
                episode_id,
                layer="hot",
                exclude=memory_id,
                db_path=db_path,
            )
            edges.extend(
                (memory_id, member["node_id"], "episode") for member in members
            )
        graph.add_edges(edges, db_path=db_path)
    except Exception as e:  # noqa: BLE001 - graph is a side index
        logger.warning(f"[graph] hot node write failed for {memory_id}: {e}")


def record_hot_status(
    memory_ids: list[str],
    status: str,
    *,
    superseded_by: str = "",
    db_path: str | None = None,
) -> None:
    """Propagate a lifecycle change into the node table and the version chain."""
    if not memory_ids:
        return
    try:
        edges = []
        for memory_id in memory_ids:
            store.set_status(memory_id, status, db_path=db_path)
            if status == "superseded" and superseded_by and superseded_by != memory_id:
                edges.append((superseded_by, memory_id, "supersedes"))
        graph.add_edges(edges, db_path=db_path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[graph] status write failed for {memory_ids[:3]}: {e}")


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
    db_path: str | None = None,
) -> str:
    """Register a cold point and link it back to the hot memories it came from."""
    body_hash = store.content_hash(content)
    node_id = store.cold_node_id(source_file, body_hash)
    try:
        # A legacy uuid4 point and the deterministic point can both exist for the
        # same body; keep the old id reachable so an id handed out earlier still
        # resolves through memory_get.
        previous = (store.get_node(node_id, db_path=db_path) or {}).get(
            "metadata"
        ) or {}
        legacy = list(previous.get("legacy_ids") or [])
        previous_point = str(previous.get("point_id") or "")
        if (
            previous_point
            and previous_point != point_id
            and previous_point not in legacy
        ):
            legacy.append(previous_point)
        cold_title, cold_title_truncated = _title(content)
        store.upsert_node(
            node_id,
            layer="cold",
            status="active",
            content_hash_value=body_hash,
            title=cold_title,
            source_file=source_file,
            created_at=created_at or datetime.now().isoformat(),
            metadata={
                "point_id": point_id,
                "legacy_ids": legacy,
                "episode_id": episode_id,
                "fact": str(content or ""),
                **dict(dimensions or {}),
                "source_memory_ids": list(source_memory_ids or []),
                "importance": int(importance),
                "importance_source": importance_source,
                "title_truncated": cold_title_truncated,
            },
            db_path=db_path,
        )
        edges = [
            (node_id, source, "derived_from")
            for source in source_memory_ids or []
            if source
        ]
        if episode_id:
            members = store.find_nodes_by_metadata(
                "episode_id", episode_id, exclude=node_id, db_path=db_path
            )
            edges.extend((node_id, member["node_id"], "episode") for member in members)
        graph.add_edges(edges, db_path=db_path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[graph] cold node write failed for {point_id}: {e}")
    return node_id


def record_dispute(
    left_id: str,
    right_id: str,
    reason: str = "",
    *,
    db_path: str | None = None,
) -> None:
    """One edge per disputed pair; the pair is symmetric, so it is stored once."""
    if not left_id or not right_id or left_id == right_id:
        return
    first, second = sorted((left_id, right_id))
    try:
        graph.add_edge(
            first,
            second,
            "disputes",
            metadata={"reason": reason},
            db_path=db_path,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[graph] dispute edge failed {left_id} <-> {right_id}: {e}")
