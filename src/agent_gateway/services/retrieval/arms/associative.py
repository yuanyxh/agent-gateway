"""Associative recall: soft seeds spread through neuron synapses."""

from __future__ import annotations

from typing import Any, Callable

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_lifecycle import (
    STATUS_ACTIVE,
    visible_to,
)
from agent_gateway.core.scope import (
    current_principal,
    current_scope_filter,
    metadata_visible,
    scope_filter_for_context,
)
from agent_gateway.core import embedder as server_embed, runtime_state as server_state
from agent_gateway.core.settings import (
    EPISODE_FIELD,
    MemoryTuning,
    StorageLayout,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import attractor, buffer, graph_index, network
from agent_gateway.services.retrieval import tuning
from agent_gateway.services.retrieval.arms.recall import (
    cosine,
    dense_vector,
    memory_status,
    row_dimensions,
)
from agent_gateway.services.retrieval.types import Query, RetrievedItem

logger = setup_logging("server")

_DEFAULT_TIER_PENALTY = {"active": 1.0, "warm": 0.85, "archive": 0.60, "trash": 0.0}


def _ctx(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _tuning(context: TenantContext | None) -> MemoryTuning:
    return MemoryTuning.from_config(_ctx(context))


def _layout(context: TenantContext | None) -> StorageLayout:
    return StorageLayout.from_config(_ctx(context))


def _hot_memory() -> Any:
    getter: Callable[[], Any] = server_state.get_hot_memory
    return getter()


def hop_decay(context: TenantContext | None = None) -> float:
    return tuning.float_value("associative.hopDecay", 0.75, context=context)


def neighbor_heat_factor(context: TenantContext | None = None) -> float:
    return tuning.float_value("associative.neighborHeatFactor", 0.75, context=context)


def tier_penalty(context: TenantContext | None = None) -> dict[str, float]:
    return tuning.map_value(
        "associative.tierPenalty", _DEFAULT_TIER_PENALTY, context=context
    )


def soft_seeds(
    query: Query,
    *,
    hot: Any,
    exclude: set[str],
    floor: float | None = None,
    limit: int = 5,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> list[dict[str, Any]]:
    if hot is None:
        return []
    if floor is None:
        floor = tuning.float_value("associative.softSeedFloor", 0.40, context=context)
    try:
        raw = hot.search(
            query.text,
            filters={"user_id": _ctx(context).user_id, "NOT": [{"archived": True}]},
            top_k=max(limit * 3, limit),
            threshold=0.0,
            explain=True,
        )
    except Exception as e:  # noqa: BLE001 - soft seeds are optional
        logger.warning(f"Associative soft seed search failed: {e}")
        return []
    rows = raw if isinstance(raw, list) else raw.get("results", [])
    out: list[dict[str, Any]] = []
    scope_filter = current_scope_filter() or scope_filter_for_context(_ctx(context))
    for row in rows:
        if isinstance(row, str):
            continue
        memory_id = str(row.get("id") or "")
        if not memory_id or memory_id in exclude:
            continue
        meta = row.get("metadata") or {}
        if not metadata_visible(meta, scope_filter):
            continue
        semantic = (row.get("score_details") or {}).get("semantic_score")
        try:
            score = float(semantic if semantic is not None else row.get("score"))
        except (TypeError, ValueError):
            continue
        if score < floor:
            continue
        neuron_id = network.neuron_of(memory_id, db_path=db_path)
        if not neuron_id:
            continue
        out.append(
            {
                "memory_id": memory_id,
                "neuron_id": neuron_id,
                "activation": min(1.0, score),
            }
        )
        if len(out) >= limit:
            break
    return out


def spread(
    seeds: list[dict[str, Any]],
    *,
    db_path: str | None = None,
    depth: int | None = None,
    beam: int | None = None,
    floor: float | None = None,
    visited_cap: int | None = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    depth = depth or config.memory_neuron_max_depth(context)
    beam = beam or config.memory_neuron_beam(context)
    floor = config.memory_neuron_activation_floor(context) if floor is None else floor
    if visited_cap is None:
        visited_cap = tuning.int_value(
            "associative.maxVisitedNeurons", 50, context=context
        )
    edges_per_neuron = tuning.int_value(
        "associative.edgesPerNeuron", 8, context=context
    )
    decay = hop_decay(context) * neighbor_heat_factor(context)
    activation: dict[str, float] = {}
    paths: dict[str, list[dict[str, Any]]] = {}
    for seed in seeds:
        neuron_id = seed.get("neuron_id") or ""
        if not neuron_id:
            continue
        value = float(seed.get("activation") or 0.0)
        if value > activation.get(neuron_id, 0.0):
            activation[neuron_id] = value
            paths[neuron_id] = [
                {"memory": seed.get("memory_id") or "", "neuron": neuron_id}
            ]
    visited = set(activation)
    truncated = False
    try:
        index = graph_index.current(db_path)
    except Exception:  # noqa: BLE001 - the SQL path stays as the fallback
        index = None
    for _ in range(max(0, depth)):
        frontier = sorted(activation.items(), key=lambda item: -item[1])[:beam]
        following: dict[str, float] = {}
        if index is None:
            links_by_neuron = network.synapses_of_many(
                [neuron_id for neuron_id, _ in frontier],
                limit=edges_per_neuron,
                db_path=db_path,
            )
        else:
            links_by_neuron = {
                neuron_id: index.neighbors(neuron_id, limit=edges_per_neuron)
                for neuron_id, _ in frontier
            }
        for current, value in frontier:
            for link in links_by_neuron.get(current, []):
                other = link["other"]
                nxt = value * float(link["weight"]) * decay
                if nxt < floor:
                    continue
                if nxt <= max(activation.get(other, 0.0), following.get(other, 0.0)):
                    continue
                if other not in visited and len(visited) >= visited_cap:
                    truncated = True
                    continue
                following[other] = nxt
                paths[other] = paths[current] + [
                    {
                        "synapse_id": link["synapse_id"],
                        "from": current,
                        "to": other,
                        "weight": float(link["weight"]),
                    }
                ]
                visited.add(other)
        activation.update(following)
    ordered = sorted(activation.items(), key=lambda item: -item[1])
    return {
        "activated": [
            {
                "neuron_id": neuron_id,
                "activation": value,
                "path": paths.get(neuron_id, []),
            }
            for neuron_id, value in ordered
        ],
        "visited": len(visited),
        "truncated": truncated,
    }


def _points(hot: Any, node_ids: list[str]) -> dict[str, dict[str, Any]]:
    if hot is None or not node_ids:
        return {}
    client = hot.vector_store.client
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(node_ids), 100):
        batch = node_ids[start : start + 100]
        try:
            points = client.retrieve(
                collection_name=hot.vector_store.collection_name,
                ids=batch,
                with_payload=True,
                with_vectors=True,
            )
        except Exception as e:  # noqa: BLE001 - degrade to no associated items
            logger.warning(f"Associative member lookup failed: {e}")
            return out
        for point in points:
            payload = point.payload or {}
            out[str(point.id)] = {
                "vector": dense_vector(getattr(point, "vector", None)),
                "payload": payload,
            }
    return out


def score_members(
    activated: list[dict[str, Any]],
    query_vec: Any,
    *,
    min_score: float,
    reader_agent: str = "unknown",
    hot: Any,
    include_archived: bool = False,
    exclude: set[str] | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> list[RetrievedItem]:
    if query_vec is None or not activated:
        return []
    default_heat = _tuning(context).default_heat_score
    by_neuron = network.members_of_many(
        [item["neuron_id"] for item in activated],
        limit=tuning.int_value("associative.membersPerVisit", 5, context=context),
        db_path=db_path,
    )
    member_ids: list[str] = []
    members: dict[str, dict[str, Any]] = {}
    for rows in by_neuron.values():
        for member in rows:
            member_ids.append(member["node_id"])
            members[member["node_id"]] = member
    points = _points(hot, member_ids)
    activations = network.activations(member_ids, db_path=db_path)
    out: dict[str, RetrievedItem] = {}
    penalties = tier_penalty(context)
    scope_filter = current_scope_filter() or scope_filter_for_context(_ctx(context))
    for item in activated:
        for member in by_neuron.get(item["neuron_id"], []):
            member_id = member["node_id"]
            if exclude and member_id in exclude:
                continue
            entry = points.get(member_id)
            if not entry or not entry["vector"]:
                continue
            payload = entry["payload"]
            if payload.get("archived") or memory_status(payload) != STATUS_ACTIVE:
                continue
            if not metadata_visible(payload, scope_filter):
                continue
            if not visible_to(
                payload,
                reader_agent,
                reader=current_principal(),
                scope_filter=scope_filter,
            ):
                continue
            activation = activations.get(member_id) or {}
            tier = str(activation.get("tier") or "active")
            if tier == "trash":
                continue
            if tier == "archive" and not include_archived:
                continue
            similarity = cosine(query_vec, entry["vector"])
            weight = float(members[member_id].get("member_weight") or 1.0)
            factor = 0.5 + 0.5 * min(1.0, float(item["activation"]) * 2.0)
            final = min(
                similarity * factor * weight * penalties.get(tier, 0.0),
                similarity,
            )
            if final < min_score:
                continue
            previous = out.get(member_id)
            if previous is not None and previous.score >= final:
                continue
            out[member_id] = RetrievedItem(
                id=member_id,
                kind="memory",
                score=float(final),
                score_kind="dense",
                content=str(payload.get("data") or ""),
                layer="hot",
                match_kind="associated",
                extra={
                    **row_dimensions(payload, str(payload.get("data") or "")),
                    "heat_score": payload.get("heat_score", default_heat),
                    "episode_id": str(payload.get(EPISODE_FIELD) or ""),
                    "neuron_id": item["neuron_id"],
                    "activation": round(float(item["activation"]), 4),
                    "hops": max(0, len(item["path"]) - 1),
                    "path": item["path"],
                    "expanded": True,
                    "edge": "associative",
                },
            )
    return list(out.values())


def _refine(
    result: dict[str, Any],
    *,
    db_path: str | None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    """Run the attractor from the strongest spread results, keeping spread paths."""
    items = result.get("activated") or []
    if not items:
        return result
    paths = {item["neuron_id"]: item.get("path") or [] for item in items}
    seeds = {
        item["neuron_id"]: float(item["activation"])
        for item in items[: config.memory_neuron_beam(context)]
    }
    refined = attractor.activate(seeds, db_path=db_path, context=context)
    if not refined["activated"]:
        return result
    merged = [
        {
            "neuron_id": item["neuron_id"],
            "activation": item["activation"],
            "path": paths.get(item["neuron_id"], []),
        }
        for item in refined["activated"]
    ]
    return {**result, "activated": merged, "attractor": refined}


def associative_expand(
    query: Query,
    items: list[RetrievedItem],
    filters: dict[str, Any] | None = None,
    *,
    hot: Any = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> list[RetrievedItem]:
    if not config.memory_neuron_enabled(context):
        return []
    layout = _layout(context)
    query_vec = server_embed.embed_query(query.text, layout)
    if query_vec is None:
        return []
    hot = hot if hot is not None else _hot_memory()
    if hot is None:
        return []
    from agent_gateway.services.retrieval.gate.thresholds import floors_for

    min_score = floors_for(layout.embedder_spec.tag, context=context)["expanded"]
    reader_agent = str((filters or {}).get("reader_agent_id") or "unknown")
    known = {item.id for item in items}
    seeds: list[dict[str, Any]] = []
    for item in items[:3]:  # overfit-allow: 联想种子固定取前 3 个召回项，非内容截断
        neuron_id = network.neuron_of(item.id, db_path=db_path)
        if neuron_id:
            seeds.append(
                {
                    "memory_id": item.id,
                    "neuron_id": neuron_id,
                    "activation": min(1.0, float(item.score)),
                }
            )
    seeds.extend(
        soft_seeds(
            query,
            hot=hot,
            exclude=known | {s["memory_id"] for s in seeds},
            db_path=db_path,
            context=context,
        )
    )
    freeze = config.memory_neuron_eval_freeze(context)
    if config.memory_brain_buffer(context) and not freeze:
        residual = buffer.read(db_path=db_path, context=context)
        known_neurons = {seed["neuron_id"] for seed in seeds}
        for seed in seeds:
            seed["activation"] = max(
                float(seed["activation"]), residual.get(seed["neuron_id"], 0.0)
            )
        for neuron_id, value in residual.items():
            if neuron_id not in known_neurons:
                seeds.append(
                    {"memory_id": "", "neuron_id": neuron_id, "activation": value}
                )
    if not seeds:
        return []
    result = spread(seeds, db_path=db_path, context=context)
    if config.memory_brain_attractor(context):
        result = _refine(result, db_path=db_path, context=context)
    if config.memory_brain_buffer(context) and not freeze:
        buffer.writeback(result["activated"][:20], db_path=db_path, context=context)
    return score_members(
        result["activated"],
        query_vec,
        min_score=min_score,
        reader_agent=reader_agent,
        hot=hot,
        include_archived=bool((filters or {}).get("include_archived")),
        exclude=known,
        db_path=db_path,
        context=context,
    )
