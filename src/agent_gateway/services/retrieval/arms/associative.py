"""Associative recall: soft seeds spread through neuron synapses."""

from __future__ import annotations

import time
from typing import Any, Callable, TypeVar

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


_T = TypeVar("_T")


def _timed_expand(
    name: str,
    timings: dict[str, float],
    func: Callable[..., _T],
    *args: Any,
    **kwargs: Any,
) -> _T:
    started = time.perf_counter()
    try:
        return func(*args, **kwargs)
    finally:
        timings[name] = round(
            timings.get(name, 0.0) + (time.perf_counter() - started) * 1000, 2
        )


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
    candidates: list[tuple[str, float]] = []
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
        candidates.append((memory_id, min(1.0, score)))
        if len(candidates) >= limit:
            break
    neurons = network.neuron_of_many(
        [memory_id for memory_id, _ in candidates], db_path=db_path
    )
    return [
        {
            "memory_id": memory_id,
            "neuron_id": neurons[memory_id],
            "activation": activation,
        }
        for memory_id, activation in candidates
        if memory_id in neurons
    ]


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


def _points(
    hot: Any,
    node_ids: list[str],
    *,
    reader_agent: str = "unknown",
    scope_filter: Any = None,
    context: TenantContext | None = None,
) -> dict[str, dict[str, Any]]:
    """Two-phase retrieve: filter payloads first, then fetch vectors for survivors."""
    if hot is None or not node_ids:
        return {}
    client = hot.vector_store.client
    out: dict[str, dict[str, Any]] = {}
    collection = hot.vector_store.collection_name
    payloads: dict[str, dict[str, Any]] = {}
    try:
        for start in range(0, len(node_ids), 100):
            batch = node_ids[start : start + 100]
            points = client.retrieve(
                collection_name=collection,
                ids=batch,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                payloads[str(point.id)] = point.payload or {}
    except Exception as e:  # noqa: BLE001 - degrade to no associated items
        logger.warning(f"Associative member lookup failed: {e}")
        return out
    survivors: list[str] = []
    for node_id in dict.fromkeys(node_ids):
        payload = payloads.get(node_id)
        if payload is None:
            continue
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
        survivors.append(node_id)
    survivors = survivors[:200]
    if not survivors:
        return out
    batch_size = min(100, max(1, (len(survivors) + 1) // 2))
    for start in range(0, len(survivors), batch_size):
        batch = survivors[start : start + batch_size]
        try:
            points = client.retrieve(
                collection_name=collection,
                ids=batch,
                with_payload=False,
                with_vectors=True,
            )
        except Exception as e:  # noqa: BLE001 - degrade to retrieved vectors only
            logger.warning(f"Associative vector lookup failed: {e}")
            break
        for point in points:
            vector = dense_vector(getattr(point, "vector", None))
            if vector:
                out[str(point.id)] = {
                    "vector": vector,
                    "payload": payloads[str(point.id)],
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
    timings: dict[str, float] | None = None,
) -> list[RetrievedItem]:
    detail = timings if timings is not None else {}
    if query_vec is None or not activated:
        return []
    max_activated = max(
        1,
        tuning.int_value("associative.maxActivatedNeurons", 30, context=context),
    )
    if len(activated) > max_activated:
        detail["truncated"] = 1.0
        activated = activated[:max_activated]
    scope_filter = current_scope_filter() or scope_filter_for_context(_ctx(context))

    def _members_query() -> tuple[
        dict[str, list[dict[str, Any]]], list[str], dict[str, dict[str, Any]]
    ]:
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
        return by_neuron, member_ids, members

    by_neuron, member_ids, members = _timed_expand(
        "members_query", detail, _members_query
    )
    points = _timed_expand(
        "qdrant_retrieve",
        detail,
        _points,
        hot,
        member_ids,
        reader_agent=reader_agent,
        scope_filter=scope_filter,
        context=context,
    )
    activations = _timed_expand(
        "activations", detail, network.activations, member_ids, db_path=db_path
    )

    def _score() -> list[RetrievedItem]:
        default_heat = _tuning(context).default_heat_score
        out: dict[str, RetrievedItem] = {}
        penalties = tier_penalty(context)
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

    return _timed_expand("score", detail, _score)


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


def _prepare_expand(
    query: Query,
    items: list[RetrievedItem],
    filters: dict[str, Any] | None,
    hot: Any,
    db_path: str | None,
    context: TenantContext | None,
) -> tuple[Any, Any, float, str, set[str]] | None:
    if not config.memory_neuron_enabled(context):
        return None
    layout = _layout(context)
    query_vec = server_embed.embed_query(query.text, layout)
    if query_vec is None:
        return None
    hot = hot if hot is not None else _hot_memory()
    if hot is None:
        return None
    from agent_gateway.services.retrieval.gate.thresholds import floors_for

    min_score = floors_for(layout.embedder_spec.tag, context=context)["expanded"]
    reader_agent = str((filters or {}).get("reader_agent_id") or "unknown")
    return query_vec, hot, min_score, reader_agent, {item.id for item in items}


def _hard_seeds(
    items: list[RetrievedItem], db_path: str | None
) -> list[dict[str, Any]]:
    selected = items[:3]  # overfit-allow: 联想种子固定取前 3 个召回项，非内容截断
    neurons = network.neuron_of_many([item.id for item in selected], db_path=db_path)
    return [
        {
            "memory_id": item.id,
            "neuron_id": neurons[item.id],
            "activation": min(1.0, float(item.score)),
        }
        for item in selected
        if item.id in neurons
    ]


def _apply_buffer_residual(
    seeds: list[dict[str, Any]], db_path: str | None, context: TenantContext | None
) -> list[dict[str, Any]]:
    residual = buffer.read(db_path=db_path, context=context)
    known_neurons = {seed["neuron_id"] for seed in seeds}
    for seed in seeds:
        seed["activation"] = max(
            float(seed["activation"]), residual.get(seed["neuron_id"], 0.0)
        )
    for neuron_id, value in residual.items():
        if neuron_id not in known_neurons:
            seeds.append({"memory_id": "", "neuron_id": neuron_id, "activation": value})
    return seeds


def associative_expand(
    query: Query,
    items: list[RetrievedItem],
    filters: dict[str, Any] | None = None,
    *,
    hot: Any = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    timings: dict[str, float] | None = None,
) -> list[RetrievedItem]:
    detail = timings if timings is not None else {}
    prepared = _timed_expand(
        "embed", detail, _prepare_expand, query, items, filters, hot, db_path, context
    )
    if prepared is None:
        return []
    query_vec, hot, min_score, reader_agent, known = prepared
    seeds = _timed_expand("hard_seeds", detail, _hard_seeds, items, db_path)
    seeds.extend(
        _timed_expand(
            "soft_seeds",
            detail,
            soft_seeds,
            query,
            hot=hot,
            exclude=known | {s["memory_id"] for s in seeds},
            db_path=db_path,
            context=context,
        )
    )
    freeze = config.memory_neuron_eval_freeze(context)
    if config.memory_brain_buffer(context) and not freeze:
        _timed_expand(
            "buffer_read", detail, _apply_buffer_residual, seeds, db_path, context
        )
    if not seeds:
        return []
    result = _timed_expand(
        "spread", detail, spread, seeds, db_path=db_path, context=context
    )
    if config.memory_brain_attractor(context):
        result = _timed_expand(
            "attractor", detail, _refine, result, db_path=db_path, context=context
        )
    if config.memory_brain_buffer(context) and not freeze:
        _timed_expand(
            "buffer_writeback",
            detail,
            buffer.writeback,
            result["activated"][:20],
            db_path=db_path,
            context=context,
        )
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
        timings=detail,
    )
