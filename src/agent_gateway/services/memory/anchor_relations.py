"""Read-only anchor relationship neighbors and related profile expansion."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from agent_gateway.services.memory import anchor_facts, store

RELATED_MAX_HOPS = 3
RELATED_MAX_NODES = 30
RELATED_MAX_FACTS = 60
RELATED_FACTS_PER_ANCHOR = 10


def iter_neighbor_edges(
    connection: sqlite3.Connection, entity_id: str, now_dt: datetime
) -> list[dict[str, Any]]:
    rows: list[tuple[Any, ...]] = connection.execute(
        "SELECT me.edge_id, me.to_id, e.name, a.kind, a.role, a.implicit, "
        "me.predicate, me.supports, me.valid_from, 'out' FROM memory_edges me "
        "JOIN anchors a ON a.entity_id=me.to_id AND a.status='active' "
        "JOIN entities e ON e.entity_id=me.to_id "
        "WHERE me.from_id=? AND me.type='fact' AND me.valid_to IS NULL "
        "AND me.anchor_worthy=1 "
        "UNION ALL "
        "SELECT me.edge_id, me.from_id, e.name, a.kind, a.role, a.implicit, "
        "me.predicate, me.supports, me.valid_from, 'in' FROM memory_edges me "
        "JOIN anchors a ON a.entity_id=me.from_id AND a.status='active' "
        "JOIN entities e ON e.entity_id=me.from_id "
        "WHERE me.to_id=? AND me.type='fact' AND me.valid_to IS NULL "
        "AND me.anchor_worthy=1 "
        "ORDER BY supports DESC, valid_from DESC",
        (entity_id, entity_id),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for (
        edge_id,
        neighbor_id,
        name,
        kind,
        role,
        implicit,
        predicate,
        supports,
        valid_from,
        direction,
    ) in rows:
        neighbor = str(neighbor_id)
        if neighbor == entity_id or not anchor_facts.is_current(
            valid_from, None, now_dt
        ):
            continue
        result.append(
            {
                "edge_id": int(edge_id),
                "neighbor_id": neighbor,
                "name": str(name or ""),
                "kind": str(kind or ""),
                "role": str(role or ""),
                "implicit": bool(implicit),
                "predicate": str(predicate or ""),
                "supports": int(supports or 0),
                "valid_from": valid_from,
                "direction": str(direction),
            }
        )
    return result


def anchor_neighbors(
    connection: sqlite3.Connection, entity_id: str, now_dt: datetime
) -> list[tuple[str, dict[str, Any]]]:
    candidates: list[tuple[int, int, str, str, str, str, str]] = []
    for edge in iter_neighbor_edges(connection, entity_id, now_dt):
        neighbor = str(edge["neighbor_id"])
        display = anchor_facts.display_name(
            neighbor,
            str(edge["name"]),
            role=str(edge["role"]),
            implicit=bool(edge["implicit"]),
        )
        candidates.append(
            (
                int(edge["supports"]),
                int(edge["edge_id"]),
                neighbor,
                display,
                str(edge["kind"]),
                str(edge["predicate"]),
                str(edge["direction"]),
            )
        )
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    seen: set[str] = set()
    result: list[tuple[str, dict[str, Any]]] = []
    for supports, edge_id, neighbor, display, kind, predicate, direction in candidates:
        if neighbor in seen:
            continue
        seen.add(neighbor)
        result.append(
            (
                neighbor,
                {
                    "edge_id": edge_id,
                    "direction": direction,
                    "predicate": predicate,
                    "name": display,
                    "kind": kind,
                    "supports": supports,
                },
            )
        )
    return result


def related_anchor_profiles(
    entity_id: str,
    *,
    max_anchors: int,
    max_hops: int = RELATED_MAX_HOPS,
    max_nodes: int = RELATED_MAX_NODES,
    max_facts: int = RELATED_MAX_FACTS,
    max_facts_per_anchor: int = RELATED_FACTS_PER_ANCHOR,
    db_path: str | None = None,
) -> dict[str, Any]:
    hops = max(1, min(int(max_hops), RELATED_MAX_HOPS))
    fanout = max(0, min(20, int(max_anchors)))
    node_cap = max(1, min(int(max_nodes), RELATED_MAX_NODES))
    fact_cap = max(0, min(int(max_facts), RELATED_MAX_FACTS))
    per_anchor = max(1, min(int(max_facts_per_anchor), RELATED_FACTS_PER_ANCHOR))
    if fanout <= 0 or fact_cap <= 0:
        return {"profiles": [], "truncated": False, "remaining": 0}
    now_dt = datetime.now().astimezone()
    visited: set[str] = {str(entity_id)}
    deferred: set[str] = set()
    frontier: list[tuple[str, list[dict[str, Any]]]] = [(str(entity_id), [])]
    profiles: list[dict[str, Any]] = []
    truncated = False
    remaining = 0
    total_facts = 0
    with store.connect(db_path) as connection:
        for depth in range(1, hops + 1):
            next_frontier: list[tuple[str, list[dict[str, Any]]]] = []
            for parent_id, parent_path in frontier:
                taken = 0
                for neighbor_id, info in anchor_neighbors(
                    connection, parent_id, now_dt
                ):
                    if neighbor_id in visited or neighbor_id in deferred:
                        continue
                    if taken >= fanout or len(profiles) >= node_cap:
                        deferred.add(neighbor_id)
                        truncated = True
                        remaining += 1
                        continue
                    taken += 1
                    visited.add(neighbor_id)
                    hop = {
                        "edge_id": info["edge_id"],
                        "direction": info["direction"],
                        "predicate": info["predicate"],
                        "from_entity_id": (
                            parent_id if info["direction"] == "out" else neighbor_id
                        ),
                        "to_entity_id": (
                            neighbor_id if info["direction"] == "out" else parent_id
                        ),
                    }
                    via_path = [*parent_path, hop]
                    facts, _evidence, _unjudged, _non_anchor = (
                        anchor_facts.load_anchor_facts(connection, neighbor_id, now_dt)
                    )
                    limit = min(per_anchor, max(0, fact_cap - total_facts))
                    kept = facts[:limit]
                    fact_remaining = max(0, len(facts) - limit)
                    total_facts += len(kept)
                    if fact_remaining:
                        truncated = True
                        remaining += fact_remaining
                    profiles.append(
                        {
                            "entity_id": neighbor_id,
                            "name": info["name"],
                            "kind": info["kind"],
                            "depth": depth,
                            "via_path": via_path,
                            "facts": kept,
                            "truncated": fact_remaining > 0,
                            "remaining": fact_remaining,
                        }
                    )
                    next_frontier.append((neighbor_id, via_path))
            frontier = next_frontier
            if not frontier:
                break
    return {"profiles": profiles, "truncated": truncated, "remaining": remaining}
