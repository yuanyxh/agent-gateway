"""Build and reconcile neurons, membership and synapses from the memory graph."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
from qdrant_client import models

from agent_gateway.core import config, prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import network, retention, sparse, store
from agent_gateway.services.retrieval import tuning

logger = setup_logging("server")


@dataclass(frozen=True)
class NetworkBuildSettings:
    page_size: int
    llm_pairs: int
    llm_batch: int
    llm_max_calls: int
    max_synapse_degree: int
    prompt_pair_chars: int
    bridge_max_main: int
    vector_chunk: int

    @classmethod
    def from_config(cls, context: TenantContext) -> NetworkBuildSettings:
        return cls(
            page_size=int(
                config.yaml_value("memory.network.pageSize", 2000, context=context)
            ),
            llm_pairs=int(
                config.yaml_value("memory.network.llmPairs", 200, context=context)
            ),
            llm_batch=int(
                config.yaml_value("memory.network.llmBatch", 10, context=context)
            ),
            llm_max_calls=int(
                config.yaml_value("memory.network.llmMaxCalls", 20, context=context)
            ),
            max_synapse_degree=int(
                config.yaml_value(
                    "memory.network.maxSynapseDegree", 20, context=context
                )
            ),
            prompt_pair_chars=int(
                config.yaml_value(
                    "memory.network.promptPairChars", 120_000, context=context
                )
            ),
            bridge_max_main=int(
                config.yaml_value("memory.network.bridgeMaxMain", 4000, context=context)
            ),
            vector_chunk=int(
                config.yaml_value("memory.network.vectorChunk", 500, context=context)
            ),
        )


def _ctx(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _settings(context: TenantContext | None) -> NetworkBuildSettings:
    return NetworkBuildSettings.from_config(_ctx(context))


RELATIONS = ("same_task", "follow_up", "cause", "reference", "none")
_ALL_MEMBERS = 10_000_000
_ALL_SYNAPSES = 10_000_000


def _active_nodes(
    db_path: str | None = None,
    *,
    layer: str = "",
    context: TenantContext | None = None,
) -> list[dict[str, Any]]:
    page_size = max(1, _settings(context).page_size)
    nodes: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = store.list_nodes(
            layer=layer,
            status="active",
            limit=page_size,
            offset=offset,
            db_path=db_path,
        )
        nodes.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return nodes


def _initial_strength(
    node: dict[str, Any], now: datetime, context: TenantContext | None = None
) -> float:
    meta = dict(node.get("metadata") or {})
    meta.setdefault("created_at", node.get("created_at"))
    importance = int(meta.get("importance") or 5)
    quality = retention.quality_score(meta, now, context)
    return min(1.0, 0.3 + 0.5 * importance / 10 + 0.2 * quality)


def _last_active(node: dict[str, Any]) -> str:
    meta = node.get("metadata") or {}
    return str(
        meta.get("last_accessed_at")
        or meta.get("created_at")
        or node.get("created_at")
        or ""
    )


def _scope_node_visible(node: dict[str, Any], scope_id: str) -> bool:
    if not scope_id or scope_id == "default":
        return True
    owner = str(node.get("owner_scope_id") or "")
    visibility = str(node.get("visibility_scope_id") or "")
    if scope_id in (owner, visibility):
        return True
    return not owner and not visibility


_SCOPE_PREFIXES = (
    "personal:",
    "tenant:",
    "tenant_public:",
    "department:",
    "group:",
    "role:",
    "solo:",
)


def _prefixed_episode(episode: str, scope_id: str) -> bool:
    if not episode:
        return False
    if scope_id and episode.startswith(f"{scope_id}:"):
        return True
    return episode.startswith(_SCOPE_PREFIXES)


def _migrate_groups_for_scope(
    nodes: list[dict[str, Any]],
    scope_id: str,
    *,
    skipped: list[dict[str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for node in nodes:
        if not _scope_node_visible(node, scope_id):
            continue
        episode = str((node.get("metadata") or {}).get("episode_id") or "").strip()
        if _prefixed_episode(episode, scope_id):
            if skipped is not None:
                skipped.append(
                    {
                        "node_id": str(node["node_id"]),
                        "reason": "prefixed_episode_id",
                    }
                )
            episode = ""
        if episode and scope_id and scope_id not in ("default", "local"):
            episode = f"{scope_id}:{episode}"
        neuron_id = episode or f"solo:{node['node_id']}"
        groups[neuron_id].append(node)
    return groups


def _migrate_apply_connection(
    connection: Any,
    network_scope: network.NetworkScope,
    groups: dict[str, list[dict[str, Any]]],
    *,
    now: datetime,
    context: TenantContext | None,
    skipped: list[dict[str, str]] | None = None,
) -> None:
    network._ensure_network_connection(connection, network_scope)
    current_members = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            "SELECT memory_id, neuron_id FROM neuron_members"
        ).fetchall()
    }
    current_activation = {
        str(row[0])
        for row in connection.execute(
            "SELECT node_id FROM memory_activation"
        ).fetchall()
    }
    scope_id = network_scope.scope_id
    for neuron_id, members in groups.items():
        if scope_id and scope_id not in ("default", "local"):
            prefix = f"{scope_id}:"
            if neuron_id.startswith(prefix + prefix):
                if skipped is not None:
                    skipped.append(
                        {
                            "node_id": str(members[0]["node_id"]),
                            "reason": "duplicate_scope_prefix",
                        }
                    )
                continue
        episode_id = "" if neuron_id.startswith("solo:") else neuron_id
        created = min(
            (str(item.get("created_at") or now.isoformat()) for item in members),
            default=now.isoformat(),
        )
        connection.execute(
            """
            INSERT INTO neurons
              (neuron_id, episode_id, title, member_count, created_at, updated_at,
               metadata, scope_id, network_id)
            VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?)
            ON CONFLICT(neuron_id) DO UPDATE SET
              member_count=excluded.member_count,
              updated_at=excluded.updated_at,
              scope_id=CASE WHEN neurons.scope_id='' THEN excluded.scope_id
                ELSE neurons.scope_id END,
              network_id=CASE WHEN neurons.network_id='' THEN excluded.network_id
                ELSE neurons.network_id END
            """,
            (
                neuron_id,
                episode_id or None,
                members[0].get("title") or "",
                len(members),
                created,
                now.isoformat(),
                scope_id,
                network_scope.network_id,
            ),
        )
        for node in members:
            node_id = str(node["node_id"])
            if current_members.get(node_id) != neuron_id:
                connection.execute(
                    "DELETE FROM neuron_members WHERE memory_id=?", (node_id,)
                )
                connection.execute(
                    """
                    INSERT INTO neuron_members
                      (neuron_id, memory_id, layer, weight, role, joined_at)
                    VALUES (?, ?, ?, 1.0, 'member', ?)
                    ON CONFLICT(neuron_id, memory_id) DO UPDATE SET
                      layer=excluded.layer
                    """,
                    (
                        neuron_id,
                        node_id,
                        str(node.get("layer") or "hot"),
                        str(node.get("created_at") or now.isoformat()),
                    ),
                )
            if node_id not in current_activation:
                connection.execute(
                    """
                    INSERT INTO memory_activation
                      (node_id, strength, tier, last_activated_at, activation_count,
                       metadata, scope_id, network_id)
                    VALUES (?, ?, 'active', ?, 0, '{}', ?, ?)
                    ON CONFLICT(node_id) DO NOTHING
                    """,
                    (
                        node_id,
                        _initial_strength(node, now, context),
                        _last_active(node),
                        scope_id,
                        network_scope.network_id,
                    ),
                )
    connection.execute(
        "UPDATE neurons SET member_count=("
        "SELECT COUNT(*) FROM neuron_members m WHERE m.neuron_id=neurons.neuron_id)"
    )
    connection.execute(
        "UPDATE neurons SET importance=COALESCE(("
        "SELECT MIN(1.0, AVG(CAST(COALESCE("
        "json_extract(n.metadata, '$.importance'), 5) AS REAL)) / 10.0) "
        "FROM neuron_members m JOIN memory_nodes n ON n.node_id=m.memory_id "
        "WHERE m.neuron_id=neurons.neuron_id), 0.0)"
    )
    for key in ("migrated_at", f"migrated_at:{network_scope.network_id}"):
        connection.execute(
            "INSERT INTO network_meta (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, now.isoformat(), now.isoformat()),
        )


def migrate_network(
    connection: Any = None,
    network_scope: Any = None,
    cursor: str | None = None,
    limit: int = 200,
    *,
    db_path: str | None = None,
    apply: bool | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
    group_scope_id: str | None = None,
) -> dict[str, Any]:
    now = now or datetime.now()
    ctx = _ctx(context)
    scope = network.resolve_network_scope(network_scope, context=ctx)
    groups_scope_id = scope.scope_id if group_scope_id is None else group_scope_id
    opened = connection if isinstance(connection, sqlite3.Connection) else None
    resolved_apply = (opened is not None) if apply is None else apply
    layer = "" if config.memory_brain_pair_mode(ctx) == "v3" else "hot"
    path = db_path or (connection if isinstance(connection, str) else None)
    if opened is None and isinstance(connection, str):
        path = connection

    def _read(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], int, bool, str]:
        from agent_gateway.core.scope import legacy_unscoped_visible

        sql = f"SELECT {', '.join(store.NODE_FIELDS)} FROM memory_nodes WHERE status='active'"
        params: list[Any] = []
        if layer:
            sql += " AND layer=?"
            params.append(layer)
        scope_sql = ""
        scope_params: list[Any] = []
        if scope.scope_id and scope.scope_id != "default":
            if legacy_unscoped_visible():
                scope_sql = (
                    " AND (owner_scope_id=? OR visibility_scope_id=? OR "
                    "(owner_scope_id='' AND visibility_scope_id=''))"
                )
            else:
                scope_sql = " AND (owner_scope_id=? OR visibility_scope_id=?)"
            scope_params = [scope.scope_id, scope.scope_id]
            sql += scope_sql
            params.extend(scope_params)
        if cursor:
            sql += " AND node_id > ?"
            params.append(str(cursor))
        sql += " ORDER BY node_id LIMIT ?"
        params.append(max(1, int(limit)) + 1)
        rows = conn.execute(sql, params).fetchall()
        nodes = [node for node in (store._decode(row) for row in rows) if node]
        truncated = len(nodes) > max(1, int(limit))
        page = nodes[: max(1, int(limit))]
        remaining = 0
        if truncated:
            count_sql = "SELECT COUNT(*) FROM memory_nodes WHERE status='active'"
            count_params: list[Any] = []
            if layer:
                count_sql += " AND layer=?"
                count_params.append(layer)
            if scope_sql:
                count_sql += scope_sql
                count_params.extend(scope_params)
            last_id = str(page[-1]["node_id"])
            count_sql += " AND node_id > ?"
            count_params.append(last_id)
            remaining = int(conn.execute(count_sql, count_params).fetchone()[0])
        next_cursor = str(page[-1]["node_id"]) if truncated and page else None
        return page, remaining, truncated, str(next_cursor or "")

    skipped: list[dict[str, str]] = []
    if opened is not None:
        nodes, remaining, truncated, next_cursor = _read(opened)
        groups = _migrate_groups_for_scope(nodes, groups_scope_id, skipped=skipped)
        if resolved_apply:
            _migrate_apply_connection(
                opened, scope, groups, now=now, context=ctx, skipped=skipped
            )
            opened.commit()
    else:
        with store.connect(path) as conn:
            nodes, remaining, truncated, next_cursor = _read(conn)
            groups = _migrate_groups_for_scope(nodes, groups_scope_id, skipped=skipped)
            if resolved_apply:
                _migrate_apply_connection(
                    conn, scope, groups, now=now, context=ctx, skipped=skipped
                )
                conn.commit()
    return {
        "nodes": len(nodes),
        "neurons": len(groups),
        "members": len(nodes),
        "solo": sum(1 for key in groups if key.startswith("solo:")),
        "skipped": skipped,
        "applied": resolved_apply,
        "truncated": truncated,
        "remaining": remaining,
        "next_cursor": next_cursor,
        "network_id": scope.network_id,
        "scope_id": scope.scope_id,
    }


def reconcile_network(
    db_path: str | None = None, *, context: TenantContext | None = None
) -> dict[str, Any]:
    empty_sql = (
        "SELECT neuron_id FROM neurons WHERE NOT EXISTS "
        "(SELECT 1 FROM neuron_members m WHERE m.neuron_id=neurons.neuron_id)"
    )
    inactive_sql = (
        "SELECT neurons.neuron_id FROM neurons WHERE EXISTS "
        "(SELECT 1 FROM neuron_members m WHERE m.neuron_id=neurons.neuron_id) "
        "AND NOT EXISTS (SELECT 1 FROM neuron_members m "
        "JOIN memory_nodes n ON n.node_id=m.memory_id "
        "WHERE m.neuron_id=neurons.neuron_id AND n.status='active')"
    )
    with store.connect(db_path, readonly=True) as check:
        total_synapses = int(
            check.execute("SELECT count(*) FROM synapses").fetchone()[0]
        )
        empty = [row[0] for row in check.execute(empty_sql)]
        inactive = [row[0] for row in check.execute(inactive_sql)]
        removed = empty + inactive
        at_risk = int(
            check.execute(
                "SELECT count(*) FROM synapses s WHERE "
                "NOT EXISTS (SELECT 1 FROM neurons n WHERE n.neuron_id=s.from_neuron) "
                "OR NOT EXISTS (SELECT 1 FROM neurons n WHERE n.neuron_id=s.to_neuron) "
                + (
                    " OR s.from_neuron IN (" + ",".join("?" * len(removed)) + ")"
                    if removed
                    else ""
                )
                + (
                    " OR s.to_neuron IN (" + ",".join("?" * len(removed)) + ")"
                    if removed
                    else ""
                ),
                (*removed, *removed) if removed else (),
            ).fetchone()[0]
        )
    if total_synapses >= 50 and at_risk / total_synapses > 0.5:
        return {
            "aborted": "dangling_guard",
            "total_synapses": total_synapses,
            "at_risk_synapses": at_risk,
            "empty_neurons": len(empty),
            "inactive_neurons": len(inactive),
        }
    with store.connect(db_path) as connection:
        ghost_members = connection.execute(
            "DELETE FROM neuron_members WHERE memory_id NOT IN "
            "(SELECT node_id FROM memory_nodes) OR neuron_id NOT IN "
            "(SELECT neuron_id FROM neurons)"
        ).rowcount
        orphan_activation = connection.execute(
            "DELETE FROM memory_activation WHERE node_id NOT IN "
            "(SELECT node_id FROM memory_nodes)"
        ).rowcount
        for neuron_id in removed:
            connection.execute(
                "DELETE FROM synapses WHERE from_neuron=? OR to_neuron=?",
                (neuron_id, neuron_id),
            )
            connection.execute(
                "DELETE FROM neuron_members WHERE neuron_id=?", (neuron_id,)
            )
            connection.execute("DELETE FROM neurons WHERE neuron_id=?", (neuron_id,))
        dangling = connection.execute(
            "DELETE FROM synapses WHERE from_neuron NOT IN (SELECT neuron_id FROM neurons) "
            "OR to_neuron NOT IN (SELECT neuron_id FROM neurons)"
        ).rowcount
    network.refresh_neuron_counts(db_path=db_path)
    return {
        "ghost_members": ghost_members,
        "orphan_activation": orphan_activation,
        "empty_neurons": len(empty),
        "inactive_neurons": len(inactive),
        "dangling_synapses": dangling,
    }


def sync_episode_change(
    memory_id: str,
    old_episode: str,
    new_episode: str,
    *,
    db_path: str | None = None,
) -> bool:
    if not memory_id or not new_episode or old_episode == new_episode:
        return False
    network.ensure_neuron(
        {"neuron_id": new_episode, "episode_id": new_episode}, db_path=db_path
    )
    network.remove_member(memory_id, db_path=db_path)
    network.upsert_member(new_episode, memory_id, db_path=db_path)
    return True


def merge_neurons(
    source: str, target: str, *, db_path: str | None = None
) -> dict[str, Any]:
    if not source or not target or source == target:
        return {"members": 0, "synapses": 0}
    network.ensure_neuron({"neuron_id": target, "episode_id": target}, db_path=db_path)
    members = network.members_of(source, limit=_ALL_MEMBERS, db_path=db_path)
    for member in members:
        network.upsert_member(
            target,
            member["node_id"],
            layer=member.get("member_layer") or member.get("layer") or "hot",
            weight=member.get("member_weight") or 1.0,
            role=member.get("member_role") or "member",
            db_path=db_path,
        )
    links = network.synapses_of(source, limit=_ALL_SYNAPSES, db_path=db_path)
    for link in links:
        other = link["other"]
        if other == target:
            continue
        network.upsert_synapse(
            {
                "from_neuron": target,
                "to_neuron": other,
                "weight": link["weight"],
                "base_weight": link.get("base_weight") or link["weight"],
                "relation": link.get("relation") or "",
            },
            db_path=db_path,
        )
    with store.connect(db_path) as connection:
        connection.execute("DELETE FROM neuron_members WHERE neuron_id=?", (source,))
        connection.execute(
            "DELETE FROM synapses WHERE from_neuron=? OR to_neuron=?",
            (source, source),
        )
        connection.execute("DELETE FROM neurons WHERE neuron_id=?", (source,))
    network.refresh_neuron_counts(db_path=db_path)
    return {"members": len(members), "synapses": len(links)}


def split_neuron(
    source: str, groups: dict[str, list[str]], *, db_path: str | None = None
) -> dict[str, Any]:
    total = sum(len(ids) for ids in groups.values())
    if not source or total == 0:
        return {"groups": 0, "members": 0}
    external = network.synapses_of(source, limit=_ALL_SYNAPSES, db_path=db_path)
    for neuron_id, memory_ids in groups.items():
        network.ensure_neuron(
            {"neuron_id": neuron_id, "episode_id": neuron_id}, db_path=db_path
        )
        for memory_id in memory_ids:
            network.upsert_member(neuron_id, memory_id, db_path=db_path)
    for neuron_id, memory_ids in groups.items():
        share = len(memory_ids) / total
        for link in external:
            other = link["other"]
            if other == source or other in groups:
                continue
            network.upsert_synapse(
                {
                    "from_neuron": neuron_id,
                    "to_neuron": other,
                    "weight": round(float(link["weight"]) * share, 3),
                    "base_weight": round(float(link["weight"]) * share, 3),
                    "relation": link.get("relation") or "",
                },
                db_path=db_path,
            )
    with store.connect(db_path) as connection:
        connection.execute("DELETE FROM neuron_members WHERE neuron_id=?", (source,))
        connection.execute(
            "DELETE FROM synapses WHERE from_neuron=? OR to_neuron=?",
            (source, source),
        )
        connection.execute("DELETE FROM neurons WHERE neuron_id=?", (source,))
    network.refresh_neuron_counts(db_path=db_path)
    return {"groups": len(groups), "members": total}


def _metadata(raw: Any) -> dict[str, Any]:
    try:
        parsed: dict[str, Any] = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed


def _dense(raw: Any) -> Any:
    if isinstance(raw, dict):
        raw = raw.get("") or raw.get("dense")
    return raw or None


def _try_hot() -> Any:
    try:
        from agent_gateway.core.runtime_state import get_hot_memory

        loader: Callable[[], Any] = get_hot_memory
        return loader()
    except Exception:  # noqa: BLE001 - offline builds run without the server
        return None


def _group_nodes(
    db_path: str | None = None,
    network_scope: network.NetworkScope | None = None,
) -> dict[str, list[dict[str, Any]]]:
    from agent_gateway.core.scope import current_scope_filter, node_visible

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    scope_filter = current_scope_filter()
    scope = network_scope or network.resolve_network_scope()
    clause, clause_params = network._network_filter(scope, alias="nr")
    network_sql = f" AND {clause}" if clause else ""
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT m.neuron_id, n.node_id, n.title, n.metadata, n.created_at, "
            "n.layer, n.owner_scope_id, n.visibility_scope_id "
            "FROM neuron_members m JOIN memory_nodes n ON n.node_id=m.memory_id "
            f"JOIN neurons nr ON nr.neuron_id=m.neuron_id "
            f"WHERE n.status='active'{network_sql} ORDER BY m.neuron_id",
            clause_params,
        ).fetchall()
    for row in rows:
        if scope_filter is not None and not node_visible(
            {
                "owner_scope_id": row[6],
                "visibility_scope_id": row[7],
                "metadata": row[3],
            },
            scope_filter,
        ):
            continue
        groups[str(row[0])].append(
            {
                "node_id": str(row[1]),
                "title": str(row[2] or ""),
                "metadata": _metadata(row[3]),
                "created_at": str(row[4] or ""),
                "layer": str(row[5] or "hot"),
            }
        )
    return {key: value for key, value in groups.items() if value}


def group_centroids(
    groups: dict[str, list[dict[str, Any]]],
    hot: Any,
    *,
    cold_loader: Callable[[list[str]], dict[str, list[float]]] | None = None,
    network_scope: network.NetworkScope | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> tuple[dict[str, np.ndarray], int]:
    """Accumulate one centroid per group from hot vectors, then cold ones."""
    if cursor is not None or limit is not None:
        keys = sorted(groups)
        if cursor:
            keys = [key for key in keys if key > cursor]
        if limit is not None:
            keys = keys[: max(0, int(limit))]
        groups = {key: groups[key] for key in keys}
    node_to_neuron = {
        item["node_id"]: neuron_id
        for neuron_id, members in groups.items()
        for item in members
    }
    sums: dict[str, np.ndarray] = {}
    counts: dict[str, int] = defaultdict(int)
    if hot is not None:
        vector_store = hot.vector_store
        ids = list(node_to_neuron)
        for start in range(0, len(ids), 100):
            batch = ids[start : start + 100]
            try:
                points = vector_store.client.retrieve(
                    collection_name=vector_store.collection_name,
                    ids=batch,
                    with_payload=False,
                    with_vectors=True,
                )
            except Exception as e:  # noqa: BLE001 - a missing vector store is degraded
                logger.warning(f"[memory-network] vector load failed: {e}")
                continue
            for point in points:
                vector = _dense(getattr(point, "vector", None))
                neuron_id = node_to_neuron.get(str(point.id))
                if not vector or neuron_id is None:
                    continue
                dense = np.asarray(vector, dtype=np.float32)
                sums[neuron_id] = (
                    sums[neuron_id] + dense if neuron_id in sums else dense
                )
                counts[neuron_id] += 1
    remaining = [node for node, neuron in node_to_neuron.items() if neuron not in sums]
    if cold_loader is not None and remaining:
        try:
            vectors = cold_loader(remaining)
        except Exception as e:  # noqa: BLE001 - cold vectors are an enhancement
            logger.warning(f"[memory-network] cold vector load failed: {e}")
            vectors = {}
        for node, vector in (vectors or {}).items():
            neuron_id = node_to_neuron.get(str(node))
            dense = _dense(vector)
            if neuron_id is None or not dense:
                continue
            array = np.asarray(dense, dtype=np.float32)
            sums[neuron_id] = sums[neuron_id] + array if neuron_id in sums else array
            counts[neuron_id] += 1
    centroids: dict[str, np.ndarray] = {}
    for neuron_id, total in sums.items():
        center = np.asarray(total, dtype=np.float32) / counts[neuron_id]
        norm = float(np.linalg.norm(center))
        if norm > 0:
            center = center / norm
        centroids[neuron_id] = np.asarray(center, dtype=np.float32)
    return centroids, len(groups) - len(centroids)


def _cold_loader(
    db_path: str | None, context: TenantContext | None = None
) -> Callable[[list[str]], dict[str, list[float]]]:
    """Fetch cold-node vectors from the cold Qdrant collection by point id."""
    cold_collection = StorageLayout.from_config(_ctx(context)).cold_collection
    chunk_size = max(1, _settings(context).vector_chunk)

    def load(node_ids: list[str]) -> dict[str, list[float]]:
        from agent_gateway.core.runtime_state import get_qdrant

        client: Any = get_qdrant()
        if client is None:
            return {}
        node_ids = [str(node) for node in node_ids if node]
        mapping: dict[str, str] = {}
        with store.connect(db_path) as connection:
            for start in range(0, len(node_ids), chunk_size):
                chunk = node_ids[start : start + chunk_size]
                marks = ",".join("?" for _ in chunk)
                rows = connection.execute(
                    "SELECT node_id, json_extract(metadata, '$.point_id') "
                    "FROM memory_nodes WHERE layer='cold' AND json_valid(metadata) "
                    f"AND node_id IN ({marks})",
                    chunk,
                ).fetchall()
                for node, point in rows:
                    if point:
                        mapping[str(point)] = str(node)
        if not mapping:
            return {}
        points = client.retrieve(
            collection_name=cold_collection,
            ids=list(mapping),
            with_vectors=True,
        )
        vectors: dict[str, list[float]] = {}
        for point in points:
            node = mapping.get(str(point.id))
            vector = _dense(getattr(point, "vector", None))
            if node and vector:
                vectors[node] = vector
        return vectors

    return load


def _stored_centroids(
    groups: dict[str, list[dict[str, Any]]], db_path: str | None
) -> tuple[dict[str, np.ndarray], int]:
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT neuron_id, centroid FROM neurons WHERE centroid IS NOT NULL"
        ).fetchall()
    wanted = set(groups)
    centroids: dict[str, np.ndarray] = {}
    for neuron_id, raw in rows:
        key = str(neuron_id)
        if key not in wanted:
            continue
        values = network.decode_centroid(raw)
        if not values:
            continue
        center = np.asarray(values, dtype=np.float32)
        norm = float(np.linalg.norm(center))
        centroids[key] = center / norm if norm > 0 else center
    return centroids, len(groups) - len(centroids)


def _as_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _sample(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(member.get("node_id") or ""),
            "text": str(member["metadata"].get("fact") or member.get("title") or ""),
        }
        for member in members
    ]


def candidate_pairs(
    groups: dict[str, list[dict[str, Any]]],
    centroids: dict[str, np.ndarray],
    *,
    hot: Any,
    anchors: set[str] | None = None,
    per_anchor: int | None = None,
    floor: float | None = None,
    limit: int | None = None,
    pair_mode: str = "v2",
    codes: dict[str, np.ndarray] | None = None,
    sparse_floor: float = 0.0,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    if per_anchor is None:
        per_anchor = tuning.int_value("network.perAnchor", 5, context=context)
    if floor is None:
        floor = tuning.float_value("network.pairFloor", 0.56, context=context)
    if limit is None:
        limit = tuning.int_value("network.pairLimit", 2000, context=context)
    member_min = tuning.int_value("network.memberMin", 2, context=context)
    member_max = tuning.int_value("network.memberMax", 8, context=context)
    node_to_neuron = {
        item["node_id"]: neuron_id
        for neuron_id, members in groups.items()
        for item in members
    }
    anchor_ids = [
        neuron_id
        for neuron_id, members in groups.items()
        if (pair_mode != "v2" or member_min <= len(members) <= member_max)
        and neuron_id in centroids
        and (anchors is None or neuron_id in anchors)
    ]
    if not anchor_ids:
        return {"pairs": [], "budget_exhausted": False}
    if hot is None:
        return _centroid_pairs(
            anchor_ids,
            centroids,
            groups,
            per_anchor=per_anchor,
            floor=floor,
            limit=limit,
            pair_mode=pair_mode,
            codes=codes,
            sparse_floor=sparse_floor,
        )
    vector_store = hot.vector_store
    scored: dict[tuple[str, str], dict[str, Any]] = {}
    per_anchor_count: dict[str, int] = defaultdict(int)
    for start in range(0, len(anchor_ids), 50):
        batch = anchor_ids[start : start + 50]
        requests = [
            models.QueryRequest(
                query=centroids[neuron_id].tolist(),
                limit=per_anchor + 2,
                with_payload=False,
            )
            for neuron_id in batch
        ]
        try:
            hits = vector_store.client.query_batch_points(
                collection_name=vector_store.collection_name,
                requests=requests,
            )
        except Exception as e:  # noqa: BLE001 - candidate build must degrade
            logger.warning(f"[memory-network] centroid query failed: {e}")
            hits = []
            for request in requests:
                try:
                    single = vector_store.client.query_batch_points(
                        collection_name=vector_store.collection_name,
                        requests=[request],
                    )
                    hits.append(single[0] if single else None)
                except Exception:  # noqa: BLE001 - one bad anchor must not stop all
                    hits.append(None)
        for neuron_id, result in zip(batch, hits):
            if result is None:
                continue
            for point in getattr(result, "points", result) or []:
                target = node_to_neuron.get(str(point.id))
                if not target or target == neuron_id:
                    continue
                cosine = float(point.score)
                if cosine < floor:
                    continue
                score = _blend_score(
                    neuron_id,
                    target,
                    cosine,
                    pair_mode=pair_mode,
                    codes=codes,
                    sparse_floor=sparse_floor,
                )
                if score is None:
                    continue
                if per_anchor_count[neuron_id] >= per_anchor:
                    continue
                left_key, right_key = sorted((neuron_id, target))
                key = (left_key, right_key)
                if key not in scored:
                    scored[key] = {
                        "left": key[0],
                        "right": key[1],
                        "score": score,
                        "cosine": cosine,
                    }
                    per_anchor_count[neuron_id] += 1
                else:
                    scored[key]["score"] = max(scored[key]["score"], score)
                    scored[key]["cosine"] = max(scored[key]["cosine"], cosine)
    return _shape_pairs(scored, groups, limit)


def _blend_score(
    neuron_id: str,
    target: str,
    score: float,
    *,
    pair_mode: str,
    codes: dict[str, np.ndarray] | None,
    sparse_floor: float,
) -> float | None:
    if pair_mode != "v3" or not codes:
        return score
    left_code = codes.get(neuron_id)
    right_code = codes.get(target)
    if left_code is None or right_code is None:
        return score
    overlap = sparse.jaccard(left_code, right_code)
    if overlap < sparse_floor:
        return None
    return 0.5 * score + 0.5 * overlap


def _shape_pairs(
    scored: dict[tuple[str, str], dict[str, Any]],
    groups: dict[str, list[dict[str, Any]]],
    limit: int,
) -> dict[str, Any]:
    ordered = sorted(scored.values(), key=lambda item: -item["score"])
    budget_exhausted = len(ordered) > limit
    pairs: list[dict[str, Any]] = []
    for item in ordered[:limit]:
        pair_id = f"syn:{item['left']}|{item['right']}"
        pairs.append(
            {
                "pair_id": pair_id,
                "left_group": item["left"],
                "right_group": item["right"],
                "score": round(item["score"], 3),
                "cosine": round(item.get("cosine", item["score"]), 3),
                "left_samples": _sample(groups.get(item["left"], [])),
                "right_samples": _sample(groups.get(item["right"], [])),
            }
        )
    return {"pairs": pairs, "budget_exhausted": budget_exhausted}


def _centroid_pairs(
    anchor_ids: list[str],
    centroids: dict[str, np.ndarray],
    groups: dict[str, list[dict[str, Any]]],
    *,
    per_anchor: int,
    floor: float,
    limit: int,
    pair_mode: str,
    codes: dict[str, np.ndarray] | None,
    sparse_floor: float,
) -> dict[str, Any]:
    ids: dict[int, list[str]] = defaultdict(list)
    for key, vector in centroids.items():
        ids[len(vector)].append(key)
    scored: dict[tuple[str, str], dict[str, Any]] = {}
    per_anchor_count: dict[str, int] = defaultdict(int)
    for dims, keys in ids.items():
        matrix = np.stack([centroids[key] for key in keys]).astype(np.float32)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / np.clip(norms, 1e-8, None)
        position = {key: index for index, key in enumerate(keys)}
        block_index = [position[node] for node in anchor_ids if node in position]
        for start in range(0, len(block_index), 32):
            block = block_index[start : start + 32]
            scores = matrix[block] @ matrix.T
            for offset, index in enumerate(block):
                neuron_id = keys[index]
                row = scores[offset]
                take = min(len(row), per_anchor + 3)
                order = np.argpartition(-row, take - 1)[:take]
                order = order[np.argsort(-row[order])]
                for target_index in order:
                    if int(target_index) == index:
                        continue
                    target = keys[int(target_index)]
                    cosine = float(row[int(target_index)])
                    if cosine < floor:
                        continue
                    score = _blend_score(
                        neuron_id,
                        target,
                        cosine,
                        pair_mode=pair_mode,
                        codes=codes,
                        sparse_floor=sparse_floor,
                    )
                    if score is None:
                        continue
                    if per_anchor_count[neuron_id] >= per_anchor:
                        continue
                    left_key, right_key = sorted((neuron_id, target))
                    pair_key = (left_key, right_key)
                    if pair_key not in scored:
                        scored[pair_key] = {
                            "left": pair_key[0],
                            "right": pair_key[1],
                            "score": score,
                            "cosine": cosine,
                        }
                        per_anchor_count[neuron_id] += 1
                    else:
                        scored[pair_key]["score"] = max(
                            scored[pair_key]["score"], score
                        )
                        scored[pair_key]["cosine"] = max(
                            scored[pair_key]["cosine"], cosine
                        )
    return _shape_pairs(scored, groups, limit)


def render_pairs(pairs: list[dict[str, Any]]) -> str:
    payload = [
        {
            "pair_id": pair["pair_id"],
            "left": pair.get("left_samples") or [],
            "right": pair.get("right_samples") or [],
        }
        for pair in pairs
    ]
    return json.dumps(payload, ensure_ascii=False)


def _parse_json(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def merge_weight(cosine: float, strength: float) -> float:
    return round(0.5 * float(cosine) + 0.5 * float(strength), 3)


def _pair_chars(pair: dict[str, Any]) -> int:
    samples = (pair.get("left_samples") or []) + (pair.get("right_samples") or [])
    return sum(len(str(sample.get("text") or "")) for sample in samples)


def _batch_pairs(
    pairs: list[dict[str, Any]], batch_size: int, char_budget: int
) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    batch: list[dict[str, Any]] = []
    used = 0
    for pair in pairs:
        size = _pair_chars(pair)
        if batch and (len(batch) >= batch_size or used + size > char_budget):
            batches.append(batch)
            batch, used = [], 0
        batch.append(pair)
        used += size
    if batch:
        batches.append(batch)
    return batches


async def review_pairs(
    pairs: list[dict[str, Any]],
    *,
    limit: int | None = None,
    batch_size: int | None = None,
    max_calls: int | None = None,
    concurrency: int = 1,
    llm: Callable[..., Awaitable[str | None]] = llm_client.achat,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    settings = _settings(context)
    resolved_limit = settings.llm_pairs if limit is None else limit
    resolved_batch = settings.llm_batch if batch_size is None else batch_size
    resolved_calls = settings.llm_max_calls if max_calls is None else max_calls
    selected = pairs[:resolved_limit]
    batches = _batch_pairs(selected, resolved_batch, settings.prompt_pair_chars)[
        :resolved_calls
    ]
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def run_batch(
        batch: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], str | None]:
        async with semaphore:
            prompt = prompt_loader.prompt("neuron_link", pairs_text=render_pairs(batch))
            try:
                raw = await llm(
                    prompt,
                    temperature=0.1,
                    disable_thinking=True,
                    retry=llm_client.BACKGROUND_RETRY,
                )
            except Exception as e:  # noqa: BLE001 - one failed batch must not stop review
                logger.warning(f"[memory-network] LLM review failed: {e}")
                return batch, None
            return batch, raw

    results = await asyncio.gather(*[run_batch(batch) for batch in batches])
    decisions: list[dict[str, Any]] = []
    parse_failed = 0
    failed_pairs = 0
    rejected = 0
    for batch, raw in results:
        by_id = {pair["pair_id"]: pair for pair in batch}
        parsed = _parse_json(raw)
        if parsed is None or not isinstance(parsed.get("decisions"), list):
            parse_failed += 1
            failed_pairs += len(batch)
            continue
        for decision in parsed["decisions"]:
            if not isinstance(decision, dict):
                rejected += 1
                continue
            pair_id = str(decision.get("pair_id") or "")
            pair = by_id.get(pair_id)
            relation = str(decision.get("relation") or "")
            if pair is None or relation not in RELATIONS:
                rejected += 1
                continue
            strength_value: Any = decision.get("strength")
            try:
                strength = float(strength_value)
            except (TypeError, ValueError):
                rejected += 1
                continue
            if not 0.0 <= strength <= 1.0:
                rejected += 1
                continue
            if relation == "none" or strength < 0.5:
                rejected += 1
                continue
            decisions.append(
                {
                    **pair,
                    "relation": relation,
                    "strength": strength,
                    "final_weight": merge_weight(
                        pair.get("cosine", pair["score"]), strength
                    ),
                }
            )
    return {
        "decisions": decisions,
        "calls": len(results),
        "parse_failed": parse_failed,
        "failed_pairs": failed_pairs,
        "rejected": rejected,
    }


def _load_codes(db_path: str | None) -> dict[str, np.ndarray]:
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT neuron_id, sparse_code FROM neurons WHERE sparse_code IS NOT NULL"
        ).fetchall()
    return {str(row[0]): sparse.decode(row[1]) for row in rows}


def _persist_centroids(centroids: dict[str, np.ndarray], db_path: str | None) -> None:
    if not centroids:
        return
    now = datetime.now().isoformat()
    rows = [
        (network.encode_centroid(center), now, neuron_id)
        for neuron_id, center in centroids.items()
    ]
    with store.connect(db_path) as connection:
        connection.executemany(
            "UPDATE neurons SET centroid=?, updated_at=? WHERE neuron_id=?", rows
        )


def orphan_neurons(
    db_path: str | None = None,
    limit: int = 0,
    *,
    member_max: int = 0,
    order: str = "balanced",
    network_scope: network.NetworkScope | None = None,
) -> list[str]:
    """Active neurons without an active synapse.

    ``balanced`` keeps the newest half plus the oldest half. ``oldest`` returns
    the oldest first so a small sweep budget can target legacy gaps.
    """
    if limit <= 0:
        return []
    scope = network_scope or network.resolve_network_scope()
    clause, clause_params = network._network_filter(scope, alias="n")
    network_sql = f" AND {clause}" if clause else ""
    base = (
        "SELECT n.neuron_id FROM neurons n WHERE n.status='active' "
        "AND EXISTS (SELECT 1 FROM neuron_members m2 JOIN memory_nodes mn "
        "ON mn.node_id=m2.memory_id WHERE m2.neuron_id=n.neuron_id "
        "AND mn.status='active') "
        "AND NOT EXISTS (SELECT 1 FROM synapses s WHERE s.status='active' "
        "AND (s.from_neuron=n.neuron_id OR s.to_neuron=n.neuron_id)) "
        f"{network_sql}"
    )
    params: list[object] = list(clause_params)
    if member_max > 0:
        base += (
            "AND (SELECT COUNT(*) FROM neuron_members m JOIN memory_nodes mn "
            "ON mn.node_id=m.memory_id WHERE m.neuron_id=n.neuron_id "
            "AND mn.status='active') <= ? "
        )
        params.append(member_max)
    with store.connect(db_path) as connection:
        if order == "oldest":
            rows = connection.execute(
                base + "ORDER BY n.created_at ASC LIMIT ?", (*params, limit)
            ).fetchall()
            return [str(row[0]) for row in rows]
        newest_limit = limit - max(1, limit // 2)
        newest = connection.execute(
            base + "ORDER BY n.created_at DESC LIMIT ?", (*params, newest_limit)
        ).fetchall()
        oldest = connection.execute(
            base + "ORDER BY n.created_at ASC LIMIT ?", (*params, limit)
        ).fetchall()
    picked: list[str] = []
    for row in list(newest) + list(oldest):
        node_id = str(row[0])
        if node_id not in picked:
            picked.append(node_id)
        if len(picked) >= limit:
            break
    return picked


async def build_synapse_candidates(
    *,
    db_path: str | None = None,
    since: str = "",
    hot: Any = None,
    pair_limit: int | None = None,
    llm_limit: int | None = None,
    concurrency: int = 1,
    seed_neurons: list[str] | None = None,
    seed_only: bool = False,
    pair_mode: str = "v2",
    sparse_floor: float = 0.0,
    persist_centroids: bool = True,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    settings = _settings(context)
    layout = StorageLayout.from_config(_ctx(context))
    spec = layout.embedder_spec
    resolved_llm_limit = settings.llm_pairs if llm_limit is None else llm_limit
    scope = network.resolve_network_scope(network_scope, context=context)
    stored_tag, tag_ok = await asyncio.to_thread(
        network.verify_embedder_tag,
        spec.identity,
        spec.dims,
        db_path,
    )
    if not tag_ok:
        raise RuntimeError(
            f"centroid embedder mismatch: stored={stored_tag} current={spec.identity}; "
            "run scripts/memory_centroids.py before rebuilding synapses"
        )
    if network_scope is not None:
        all_groups = await asyncio.to_thread(_group_nodes, db_path, network_scope=scope)
    else:
        all_groups = await asyncio.to_thread(_group_nodes, db_path)
    keys = sorted(all_groups)
    if cursor:
        keys = [key for key in keys if key > cursor]
    truncated = limit is not None and len(keys) > max(0, int(limit))
    page_keys = keys[: max(0, int(limit))] if limit is not None else keys
    remaining = len(keys) - len(page_keys)
    next_cursor = page_keys[-1] if truncated and page_keys else None
    groups = {key: all_groups[key] for key in page_keys}
    injected_hot = hot is not None
    hot = hot if hot is not None else _try_hot()
    centroids, missing = await asyncio.to_thread(group_centroids, groups, hot)
    if hot is not None and not centroids:
        hot = None
    pending = {key: value for key, value in groups.items() if key not in centroids}
    if pending:
        cold, _ = await asyncio.to_thread(
            group_centroids,
            pending,
            None,
            cold_loader=_cold_loader(db_path, context),
        )
        centroids.update(cold)
        missing = len(groups) - len(centroids)
    if not centroids:
        centroids, missing = await asyncio.to_thread(_stored_centroids, groups, db_path)
        hot = None
    elif missing:
        pending = {key: value for key, value in groups.items() if key not in centroids}
        stored, _ = await asyncio.to_thread(_stored_centroids, pending, db_path)
        centroids.update(stored)
        missing = len(groups) - len(centroids)
    dims = sorted({int(vector.shape[0]) for vector in centroids.values()})
    if len(dims) > 1:
        raise RuntimeError(
            f"centroid dimension mismatch: found={dims} expected={spec.dims}; "
            "run scripts/memory_centroids.py before rebuilding synapses"
        )
    if not injected_hot and dims and dims != [spec.dims]:
        raise RuntimeError(
            f"centroid dimension mismatch: found={dims} expected={spec.dims}; "
            "run scripts/memory_centroids.py before rebuilding synapses"
        )
    if not centroids:
        return {
            "pairs": [],
            "decisions": [],
            "calls": 0,
            "parse_failed": 0,
            "rejected": 0,
            "budget_exhausted": False,
            "vector_missing": missing,
            "vector_unavailable": True,
            "truncated": truncated,
            "remaining": remaining,
            "next_cursor": next_cursor,
        }
    anchors: set[str] | None = None
    if seed_only:
        anchors = set()
    else:
        since_at = _as_datetime(since)
        if since_at is not None:
            anchors = set()
            for neuron_id, members in groups.items():
                for item in members:
                    created = _as_datetime(item.get("created_at"))
                    if created is not None and created >= since_at:
                        anchors.add(neuron_id)
                        break
        elif since:
            logger.warning(
                f"[memory-network] unparsable since={since!r}; scanning all groups"
            )
    seeds = {str(value) for value in (seed_neurons or []) if value}
    if seeds:
        anchors = (anchors or set()) | seeds
    if hot is not None and persist_centroids:
        await asyncio.to_thread(_persist_centroids, centroids, db_path)
    if persist_centroids:
        await asyncio.to_thread(
            network.set_meta,
            network.EMBEDDER_TAG_KEY,
            spec.identity,
            db_path,
        )
    codes = await asyncio.to_thread(_load_codes, db_path) if pair_mode == "v3" else {}
    if pair_limit is None:
        pair_limit = tuning.int_value("network.pairLimit", 2000, context=context)
    built = await asyncio.to_thread(
        candidate_pairs,
        groups,
        centroids,
        hot=hot,
        anchors=anchors,
        limit=pair_limit,
        pair_mode=pair_mode,
        codes=codes,
        sparse_floor=sparse_floor,
        context=context,
    )
    pairs = built["pairs"]
    use_llm = resolved_llm_limit > 0 and bool(pairs) and llm_client.is_configured()
    if use_llm:
        reviewed = await review_pairs(
            pairs,
            limit=resolved_llm_limit,
            max_calls=max(
                1, math.ceil(resolved_llm_limit / max(1, settings.llm_batch))
            ),
            concurrency=concurrency,
            context=context,
        )
        decisions = reviewed["decisions"]
    else:
        reviewed = {"calls": 0, "parse_failed": 0, "failed_pairs": 0, "rejected": 0}
        decisions = [
            {
                **pair,
                "relation": "centroid",
                "strength": pair["score"],
                "final_weight": pair.get("cosine", pair["score"]),
            }
            for pair in pairs
        ]
    return {
        "pairs": pairs,
        "decisions": decisions,
        "calls": reviewed["calls"],
        "parse_failed": reviewed["parse_failed"],
        "failed_pairs": reviewed.get("failed_pairs", 0),
        "rejected": reviewed["rejected"],
        "budget_exhausted": built["budget_exhausted"],
        "llm_skipped": bool(pairs) and not use_llm,
        "vector_missing": missing,
        "vector_unavailable": hot is None,
        "truncated": truncated,
        "remaining": remaining,
        "next_cursor": next_cursor,
    }


def write_synapses(
    decisions: list[dict[str, Any]],
    *,
    db_path: str | None = None,
    min_weight: float | None = None,
    run_tag: str = "",
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    if min_weight is None:
        min_weight = tuning.float_value(
            "network.minSynapseWeight", 0.62, context=context
        )
    scope = network.resolve_network_scope(network_scope, context=context)
    written = 0
    for decision in decisions:
        final = float(decision.get("final_weight") or 0.0)
        if final < min_weight:
            continue
        method = (
            "centroid" if decision.get("relation") == "centroid" else "centroid+llm"
        )
        metadata = {"method": method}
        if run_tag:
            metadata["run"] = run_tag
        if network.upsert_synapse(
            {
                "from_neuron": decision["left_group"],
                "to_neuron": decision["right_group"],
                "weight": final,
                "base_weight": final,
                "relation": decision.get("relation") or "",
                "metadata": metadata,
                "network_id": scope.network_id,
                "scope_id": scope.scope_id,
            },
            db_path=db_path,
        ):
            written += 1
    return written


BRIDGE_KIND = "bridge"


def _components(edges: Iterable[tuple[str, str]]) -> list[list[str]]:
    adjacency: dict[str, set[str]] = defaultdict(set)
    for left, right in edges:
        adjacency[left].add(right)
        adjacency[right].add(left)
    components: list[list[str]] = []
    seen: set[str] = set()
    for start in adjacency:
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        members: list[str] = []
        while stack:
            node = stack.pop()
            members.append(node)
            for neighbor in adjacency[node]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    stack.append(neighbor)
        components.append(members)
    components.sort(key=len, reverse=True)
    return components


def _vectors_for(
    ids: Iterable[str],
    db_path: str | None,
    context: TenantContext | None = None,
) -> dict[str, np.ndarray]:
    wanted = sorted(set(ids))
    chunk_size = max(1, _settings(context).vector_chunk)
    vectors: dict[str, np.ndarray] = {}
    with store.connect(db_path) as connection:
        for start in range(0, len(wanted), chunk_size):
            chunk = wanted[start : start + chunk_size]
            rows = connection.execute(
                "SELECT neuron_id, centroid FROM neurons WHERE neuron_id IN "
                f"({','.join('?' for _ in chunk)}) AND centroid IS NOT NULL",
                chunk,
            ).fetchall()
            for neuron_id, raw in rows:
                values = network.decode_centroid(raw)
                if not values:
                    continue
                vector = np.asarray(values, dtype=np.float32)
                norm = float(np.linalg.norm(vector))
                if norm > 0:
                    vectors[str(neuron_id)] = vector / norm
    return vectors


def bridge_components(
    db_path: str | None = None,
    *,
    max_main: int | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> list[dict[str, Any]]:
    resolved_max = _settings(context).bridge_max_main if max_main is None else max_main
    scope = network.resolve_network_scope(network_scope, context=context)
    clause, clause_params = network._network_filter(scope)
    network_sql = f" AND {clause}" if clause else ""
    with store.connect(db_path) as connection:
        edges = connection.execute(
            f"SELECT from_neuron, to_neuron FROM synapses "
            f"WHERE status='active' AND cross_scope=0{network_sql}",
            clause_params,
        ).fetchall()
    components = _components(edges)
    if len(components) < 2:
        return []
    main = components[0]
    degree: dict[str, int] = defaultdict(int)
    for left, right in edges:
        degree[left] += 1
        degree[right] += 1
    main_nodes = sorted(main, key=lambda node: -degree[node])[:resolved_max]
    small_nodes = [node for component in components[1:] for node in component]
    vectors = _vectors_for(main_nodes + small_nodes, db_path, context)
    by_dims: dict[int, tuple[list[str], np.ndarray]] = {}
    for target in main_nodes:
        vector = vectors.get(target)
        if vector is None or len(vector) in by_dims:
            continue
        members = [
            node
            for node in main_nodes
            if vectors.get(node) is not None and vectors[node].shape == vector.shape
        ]
        matrix = np.stack([vectors[node] for node in members]).astype(np.float32)
        by_dims[len(vector)] = (members, matrix)
    bridges: list[dict[str, Any]] = []
    for component in components[1:]:
        best = (0.0, "", "")
        for node in component:
            vector = vectors.get(node)
            if vector is None:
                continue
            entry = by_dims.get(len(vector))
            if entry is None:
                continue
            members, matrix = entry
            scores = matrix @ vector
            index = int(np.argmax(scores))
            score = float(scores[index])
            if score > best[0]:
                best = (score, node, members[index])
        if not best[1]:
            continue
        bridges.append(
            {
                "left_group": best[1],
                "right_group": best[2],
                "relation": BRIDGE_KIND,
                "strength": round(best[0], 3),
                "final_weight": round(best[0], 3),
            }
        )
    return bridges


def write_bridges(
    bridges: list[dict[str, Any]],
    *,
    db_path: str | None = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    now = datetime.now().isoformat()
    written = 0
    scope = network.resolve_network_scope(network_scope)
    with store.connect(db_path) as connection:
        for item in bridges:
            left, right = sorted((item["left_group"], item["right_group"]))
            weight = float(item.get("final_weight") or 0.0)
            scope_id = network._neuron_scope(connection, left)
            network_id = network._neuron_network(connection, left) or scope.network_id
            cursor = connection.execute(
                "INSERT INTO synapses (from_neuron, to_neuron, weight, "
                "base_weight, relation, kind, status, created_at, updated_at, "
                "scope_id, network_id, cross_scope) "
                "VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, 0) "
                "ON CONFLICT(from_neuron, to_neuron) DO UPDATE SET "
                "status='active', weight=MAX(synapses.weight, excluded.weight), "
                "base_weight=MAX(synapses.base_weight, excluded.base_weight), "
                "updated_at=excluded.updated_at, "
                "network_id=CASE WHEN synapses.network_id='' "
                "THEN excluded.network_id ELSE synapses.network_id END "
                "WHERE synapses.status!='active'",
                (
                    left,
                    right,
                    weight,
                    weight,
                    BRIDGE_KIND,
                    BRIDGE_KIND,
                    now,
                    now,
                    scope_id,
                    network_id,
                ),
            )
            written += cursor.rowcount
    return written


def enforce_degree_cap(
    *,
    db_path: str | None = None,
    cap: int | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    from agent_gateway.core.scope import current_scope_filter, legacy_unscoped_visible

    resolved_cap = _settings(context).max_synapse_degree if cap is None else cap
    scope_filter = current_scope_filter()
    network_clause, network_params = network._network_filter(
        network_scope or network.resolve_network_scope(context=context)
    )
    scope_sql = f" AND {network_clause}" if network_clause else ""
    scope_params: list[Any] = list(network_params)
    if scope_filter is not None:
        allowed = list(scope_filter.readable_scope_ids)
        if not allowed:
            return 0
        marks = ",".join("?" for _ in allowed)
        if legacy_unscoped_visible():
            scope_sql += f" AND (scope_id IN ({marks}) OR scope_id='')"
        else:
            scope_sql += f" AND scope_id IN ({marks})"
        scope_params.extend(allowed)
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT synapse_id, from_neuron, to_neuron FROM synapses "
            f"WHERE status='active'{scope_sql} ORDER BY weight DESC, synapse_id",
            scope_params,
        ).fetchall()
        kept: dict[str, int] = defaultdict(int)
        archive: list[int] = []
        for synapse_id, left, right in rows:
            if kept[str(left)] >= resolved_cap or kept[str(right)] >= resolved_cap:
                archive.append(int(synapse_id))
                continue
            kept[str(left)] += 1
            kept[str(right)] += 1
        if archive and not dry_run:
            connection.executemany(
                "UPDATE synapses SET status='archived' WHERE synapse_id=?",
                [(synapse_id,) for synapse_id in archive],
            )
    return len(archive)
