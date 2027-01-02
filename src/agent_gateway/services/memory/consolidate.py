"""Daily and weekly consolidation over the shared memory graph.

Daily: relevance scoring, relation sampling, clustering, compression.
Weekly: contradiction detection and controlled forgetting.

Each stage is a plain function so a test can run the job with a fixed `now`;
the scheduler below only decides when to call them. Sampling sizes are work
budgets, not ranking weights; the only similarity cut used here is the
embedder's calibrated expanded floor.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable, Iterator
from time import monotonic
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.core import config, prompt_loader
from agent_gateway.core import storage
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.settings import MemoryTuning, StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import (
    anchor_rejudge,
    graph,
    network_build,
    retention,
    schedule_status,
    strength,
    store,
)
from agent_gateway.services.retrieval.gate.thresholds import floors_for

logger = setup_logging("server")


@dataclass(frozen=True)
class ConsolidateTuning:
    relation_pair_sample: int
    contradiction_judge_budget: int
    contradiction_concurrency: int
    load_batch: int
    node_scan_limit: int
    cluster_size_cap: int
    compress_min_members: int
    summary_level_max: int

    @classmethod
    def from_config(cls, context: TenantContext) -> ConsolidateTuning:
        return cls(
            relation_pair_sample=int(
                config.yaml_value(
                    "memory.consolidate.relationPairSample", 200, context=context
                )
            ),
            contradiction_judge_budget=int(
                config.yaml_value(
                    "memory.consolidate.contradictionJudgeBudget", 20, context=context
                )
            ),
            contradiction_concurrency=int(
                config.yaml_value(
                    "memory.consolidate.contradictionConcurrency", 3, context=context
                )
            ),
            load_batch=int(
                config.yaml_value("memory.consolidate.loadBatch", 200, context=context)
            ),
            node_scan_limit=int(
                config.yaml_value(
                    "memory.consolidate.nodeScanLimit", 5000, context=context
                )
            ),
            cluster_size_cap=int(
                config.yaml_value(
                    "memory.consolidate.clusterSizeCap", 5, context=context
                )
            ),
            compress_min_members=int(
                config.yaml_value(
                    "memory.consolidate.compressMinMembers", 2, context=context
                )
            ),
            summary_level_max=int(
                config.yaml_value(
                    "memory.consolidate.summaryLevelMax",
                    SUMMARY_LEVEL_MAX,
                    context=context,
                )
            ),
        )


def _ctx(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _tuning(context: TenantContext | None) -> ConsolidateTuning:
    return ConsolidateTuning.from_config(_ctx(context))


def _memory_tuning(context: TenantContext | None) -> MemoryTuning:
    return MemoryTuning.from_config(_ctx(context))


@contextmanager
def _scope_guard(
    scope: Any = None,
    scope_filter: Any = None,
    context: TenantContext | None = None,
) -> Iterator[None]:
    from agent_gateway.core.principal import ScopeFilter, ScopeRef
    from agent_gateway.core.scope import bind_scope, bind_scope_filter

    if scope_filter is not None:
        with bind_scope_filter(scope_filter):
            if isinstance(scope, ScopeRef):
                with bind_scope(scope):
                    yield
            else:
                yield
        return
    if isinstance(scope, ScopeRef):
        filt = ScopeFilter(
            tenant_id=scope.tenant_id,
            readable_scope_ids=(scope.scope_id,),
            active_scope_id=scope.scope_id,
            mode="authorized",
        )
        with bind_scope(scope), bind_scope_filter(filt):
            yield
        return
    if context is not None:
        yield
        return
    yield


CONSOLIDATION_TAG = "consolidated"
GENERATED_BY = "consolidation"
SUMMARY_LEVEL_FIELD = "level"
SUMMARY_LEVEL_MAX = 3


def _dense(raw: Any) -> Any:
    if isinstance(raw, dict):
        raw = raw.get("") or raw.get("dense")
    return raw or None


def _cosine(a: Any, b: Any) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return float(dot / (na * nb)) if na > 1e-10 and nb > 1e-10 else 0.0


def _similarity_floor(context: TenantContext | None = None) -> float:
    layout = StorageLayout.from_config(_ctx(context))
    return floors_for(layout.embedder_spec.tag, context=context)["expanded"]


def _hot_rows(
    node_ids: list[str], context: TenantContext | None = None
) -> dict[str, dict[str, Any]]:
    """Vectors and payloads for hot nodes, loaded in batches."""
    from agent_gateway.core import runtime_state

    runtime: Any = runtime_state
    hot = runtime.get_hot_memory()
    if hot is None or not node_ids:
        return {}
    batch_size = max(1, _tuning(context).load_batch)
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(node_ids), batch_size):
        batch = node_ids[start : start + batch_size]
        try:
            points = hot.vector_store.client.retrieve(
                collection_name=hot.vector_store.collection_name,
                ids=batch,
                with_payload=True,
                with_vectors=True,
            )
        except Exception as e:  # noqa: BLE001 - one batch must not kill the run
            logger.warning(f"[consolidate] vector load failed: {e}")
            continue
        for point in points:
            vector = _dense(getattr(point, "vector", None))
            if not vector:
                continue
            out[str(point.id)] = {"vector": vector, "payload": point.payload or {}}
    return out


def active_hot(
    db_path: str | None = None, context: TenantContext | None = None
) -> list[dict[str, Any]]:
    limit = _tuning(context).node_scan_limit
    return store.list_nodes(layer="hot", status="active", limit=limit, db_path=db_path)


def score_relevance(
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
) -> int:
    """Store the quality score on each node so later passes can read it cheaply."""
    now = now or datetime.now()
    nodes = active_hot(db_path, context)
    rows = _hot_rows([node["node_id"] for node in nodes], context)
    updates = []
    for node in nodes:
        entry = rows.get(node["node_id"])
        if entry is None:
            continue
        score = retention.quality_score(entry["payload"], now, context)
        updates.append(
            (node["node_id"], {"relevance": score, "scored_at": now.isoformat()})
        )
    if not updates:
        return 0
    store.batch_update_metadata(updates, db_path=db_path)
    return len(updates)


def _components(
    pairs: list[tuple[str, str, float]],
    cap: int,
    min_members: int = 2,
) -> list[list[str]]:
    parent: dict[str, str] = {}

    def find(item: str) -> str:
        parent.setdefault(item, item)
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    for left, right, _ in pairs:
        parent[find(left)] = find(right)
    groups: dict[str, list[str]] = {}
    for item in parent:
        groups.setdefault(find(item), []).append(item)
    return [
        members for members in groups.values() if min_members <= len(members) <= cap
    ]


def _payload_scope(payload: dict[str, Any]) -> str:
    meta = payload.get("metadata") or {}
    if isinstance(meta, dict):
        for key in ("scope_id", "owner_scope_id"):
            value = str(meta.get(key) or "").strip()
            if value:
                return value
    return ""


def _default_personal_scope(context: TenantContext | None) -> str:
    from agent_gateway.core.principal import personal_scope_id

    ctx = _ctx(context)
    return personal_scope_id(ctx.tenant_id, ctx.user_id)


def _node_scope(
    node_id: str,
    rows: dict[str, dict[str, Any]],
    db_path: str | None,
    context: TenantContext | None,
    known: dict[str, str] | None = None,
) -> str:
    entry = rows.get(node_id)
    if entry is not None:
        scope = _payload_scope(entry.get("payload") or {})
        if scope:
            return scope
    if known and known.get(node_id):
        return known[node_id]
    node = store.get_node(node_id, db_path=db_path)
    if node:
        scope = str(
            node.get("owner_scope_id") or node.get("visibility_scope_id") or ""
        ).strip()
        if scope:
            return scope
    return _default_personal_scope(context)


def _cluster_scope(
    members: list[str],
    rows: dict[str, dict[str, Any]],
    db_path: str | None,
    context: TenantContext | None,
) -> str:
    for member in members:
        scope = _payload_scope((rows.get(member) or {}).get("payload") or {})
        if scope:
            return scope
    for member in members:
        return _node_scope(member, rows, db_path, context)
    return _default_personal_scope(context)


def sample_relations(
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    sample_size: int | None = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    """Random pair sampling; the seed is the day so a rerun walks the same pairs."""
    now = now or datetime.now()
    tuning = _tuning(context)
    resolved_sample = (
        tuning.relation_pair_sample if sample_size is None else sample_size
    )
    # Only nodes visible to the active scope/target take part in sampling.
    nodes = active_hot(db_path, context)
    rows = _hot_rows([node["node_id"] for node in nodes], context)
    # Consolidation output is excluded: the candidate set must stay the same across
    # reruns, or each new summary reshuffles the sample and invents new clusters.
    node_ids = [
        node_id
        for node_id, entry in rows.items()
        if not entry["payload"].get("generated_by")
    ]
    if len(node_ids) < 2:
        return {"pairs": [], "edges": 0, "clusters": [], "rows": rows}
    known_scopes = {
        node_id: str(
            node.get("owner_scope_id") or node.get("visibility_scope_id") or ""
        ).strip()
        for node_id, node in ((n["node_id"], n) for n in nodes)
    }
    scopes = {
        node_id: _node_scope(node_id, rows, db_path, context, known=known_scopes)
        for node_id in node_ids
    }
    floor = _similarity_floor(context)
    rng = random.Random(now.date().toordinal())
    budget = min(resolved_sample, len(node_ids) * (len(node_ids) - 1) // 2)
    seen: set[tuple[str, str]] = set()
    pairs: list[tuple[str, str, float]] = []
    for _ in range(max(budget * 5, budget)):
        if len(pairs) >= budget:
            break
        left, right = rng.sample(node_ids, 2)
        if scopes[left] != scopes[right]:
            continue
        key = (left, right) if left < right else (right, left)
        if key in seen:
            continue
        seen.add(key)
        score = _cosine(rows[left]["vector"], rows[right]["vector"])
        if score >= floor:
            pairs.append((key[0], key[1], score))
    edges: list[graph.EdgeRecord] = [
        (left, right, "relates", score, {"method": "random_pair"})
        for left, right, score in pairs
    ]
    written = graph.add_edges(edges, db_path=db_path)
    return {
        "pairs": pairs,
        "edges": written,
        "clusters": _components(
            pairs, tuning.cluster_size_cap, tuning.compress_min_members
        ),
        "rows": rows,
    }


def _cluster_facts(
    members: list[str], rows: dict[str, dict[str, Any]]
) -> tuple[list[str], bool]:
    facts, generated = [], False
    for node_id in members:
        payload = rows[node_id]["payload"]
        if payload.get("generated_by") == GENERATED_BY:
            generated = True
        text = str(payload.get("data") or payload.get("memory") or "").strip()
        if text:
            facts.append(text)
    return facts, generated


def _uncovered_members(members: list[str], db_path: str | None) -> list[str]:
    """Members not yet linked to a consolidation summary.

    A cluster that partly overlaps an earlier summary keeps only its new
    members, so different member combinations cannot re-summarize the same facts.
    """
    from agent_gateway.core.scope import current_scope_filter, node_visible

    scope_filter = current_scope_filter()
    uncovered = []
    for member in members:
        covered = False
        for edge in graph.neighbors(
            member, types=("derived_from",), direction="up", db_path=db_path
        ):
            parent = store.get_node(edge["from_id"], db_path=db_path)
            if (
                parent
                and (scope_filter is None or node_visible(parent, scope_filter))
                and (parent.get("metadata") or {}).get("generated_by") == GENERATED_BY
            ):
                covered = True
                break
        if not covered:
            uncovered.append(member)
    return uncovered


async def compress_clusters(
    clusters: list[list[str]],
    rows: dict[str, dict[str, Any]],
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    scope: Any = None,
    scope_filter: Any = None,
    target_scope: Any = None,
) -> int:
    result = await compress_clusters_batched(
        clusters,
        rows,
        now=now,
        db_path=db_path,
        context=context,
        scope=scope,
        scope_filter=scope_filter,
        target_scope=target_scope,
        batch_size=0,
        deadline=None,
        cluster_timeout_s=None,
    )
    return int(result["written"])


async def compress_clusters_batched(
    clusters: list[list[str]],
    rows: dict[str, dict[str, Any]],
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    scope: Any = None,
    scope_filter: Any = None,
    target_scope: Any = None,
    cursor: int = 0,
    batch_size: int | None = None,
    deadline: float | None = None,
    cluster_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Compress clusters with cooperative batch deadlines and a resume cursor."""
    from agent_gateway.services.maintenance.registry import (
        CLUSTER_COMPRESS_BATCH_SIZE,
        CLUSTER_COMPRESS_CLUSTER_TIMEOUT_S,
    )

    if batch_size is None:
        batch_size = CLUSTER_COMPRESS_BATCH_SIZE
    if cluster_timeout_s is None and deadline is not None:
        cluster_timeout_s = CLUSTER_COMPRESS_CLUSTER_TIMEOUT_S
    with _scope_guard(target_scope or scope, scope_filter, context):
        return await _compress_clusters_batched_impl(
            clusters,
            rows,
            now=now,
            db_path=db_path,
            context=context,
            cursor=cursor,
            batch_size=batch_size,
            deadline=deadline,
            cluster_timeout_s=cluster_timeout_s,
        )


async def _compress_clusters_batched_impl(
    clusters: list[list[str]],
    rows: dict[str, dict[str, Any]],
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    cursor: int = 0,
    batch_size: int = 0,
    deadline: float | None = None,
    cluster_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Summarize each cluster into one memory linked back to its members."""
    start = max(0, int(cursor))
    result: dict[str, Any] = {
        "written": 0,
        "clusters": 0,
        "truncated": False,
        "next_cursor": str(start),
        "budget_exceeded": False,
    }
    if not clusters or not llm_client.is_configured():
        return result
    from agent_gateway.core.principal import ScopeRef
    from agent_gateway.services.memory.hot import _write_memory

    now = now or datetime.now()
    ctx = _ctx(context)
    min_members = _tuning(context).compress_min_members
    skipped = {"generated": 0, "too_few": 0, "already": 0, "write": 0, "empty": 0}
    limit = int(batch_size) if batch_size and batch_size > 0 else len(clusters)
    end = min(len(clusters), start + limit)
    for offset, members in enumerate(clusters[start:end], start=start):
        remaining = deadline - monotonic() if deadline is not None else None
        if remaining is not None and remaining <= 0:
            result.update(
                truncated=result["written"] > 0,
                next_cursor=str(offset),
                budget_exceeded=True,
            )
            logger.warning(
                "[consolidate] compress budget exceeded at cursor %d", offset
            )
            break
        cluster_start = monotonic()
        facts, generated = _cluster_facts(members, rows)
        if generated:
            skipped["generated"] += 1
            continue
        scope_id = await asyncio.to_thread(
            _cluster_scope, members, rows, db_path, context
        )
        cluster_scope = ScopeRef(ctx.tenant_id, scope_id)

        def _uncovered() -> list[str]:
            with _scope_guard(cluster_scope, None, ctx):
                return _uncovered_members(members, db_path)

        members = await asyncio.to_thread(_uncovered)
        facts, _ = _cluster_facts(members, rows)
        if len(facts) < min_members:
            skipped["already"] += 1
            continue
        prompt = prompt_loader.prompt(
            "consolidate", facts_text="\n".join(f"- {fact}" for fact in facts)
        )
        started = monotonic()
        remaining = deadline - monotonic() if deadline is not None else None
        timeout = (
            min(cluster_timeout_s, remaining)
            if cluster_timeout_s is not None and remaining is not None
            else (cluster_timeout_s if cluster_timeout_s is not None else remaining)
        )
        if timeout is not None and timeout <= 0:
            remaining_now = deadline - monotonic() if deadline is not None else None
            zero_progress = (
                result["written"] == 0
                and remaining_now is not None
                and remaining_now <= 0
            )
            result.update(
                truncated=not zero_progress,
                budget_exceeded=True,
                next_cursor=str(offset),
            )
            logger.warning(
                "[consolidate] no budget left for achat at cursor %d", offset
            )
            break
        call = llm_client.achat(
            prompt,
            temperature=0.1,
            disable_thinking=True,
            retry=llm_client.BACKGROUND_RETRY,
            label="Consolidation summarize failed",
        )
        try:
            raw = (
                await asyncio.wait_for(call, timeout=timeout)
                if timeout is not None
                else await call
            )
        except asyncio.TimeoutError:
            remaining = deadline - monotonic() if deadline is not None else None
            zero_progress = (
                result["written"] == 0 and remaining is not None and remaining <= 0
            )
            result.update(
                truncated=not zero_progress,
                budget_exceeded=True,
                next_cursor=str(offset),
            )
            logger.warning(
                "[consolidate] achat timed out at cursor %d (limit %.1fs)",
                offset,
                timeout or 0.0,
            )
            break
        elapsed = monotonic() - started
        parsed = llm_client.parse_json(raw) or {}
        summary = str(parsed.get("summary") or "").strip()
        if not summary:
            logger.warning(
                f"[consolidate] cluster of {len(members)} returned no summary after {elapsed:.1f}s"
            )
            skipped["empty"] += 1
            continue

        def _write() -> str | None:
            with _scope_guard(cluster_scope, None, ctx):
                write_result = _write_memory(
                    {
                        "content": summary,
                        "context": str(parsed.get("context") or ""),
                        "generated_by": GENERATED_BY,
                        "tags": [CONSOLIDATION_TAG],
                    },
                    now.isoformat(),
                    db_path=db_path,
                    context=context,
                )
                memory_id = write_result.get("memory_id")
                if not isinstance(memory_id, str) or not memory_id:
                    logger.warning("[consolidate] cluster write returned no memory_id")
                    return None
                graph.add_edges(
                    [(memory_id, member, "derived_from") for member in members],
                    db_path=db_path,
                )
                return memory_id

        memory_id = await asyncio.to_thread(_write)
        if memory_id is None:
            skipped["write"] += 1
            continue
        result["written"] += 1
        result["clusters"] += 1
        result["next_cursor"] = str(offset + 1)
        cluster_elapsed = monotonic() - cluster_start
        if cluster_timeout_s is not None and cluster_elapsed > cluster_timeout_s:
            result.update(
                truncated=True,
                next_cursor=str(offset + 1),
                budget_exceeded=True,
            )
            logger.warning(
                "[consolidate] cluster at cursor %d took %.1fs (limit %.1fs); stopping batch",
                offset,
                cluster_elapsed,
                cluster_timeout_s,
            )
            break
    if end < len(clusters) and not result["budget_exceeded"]:
        result.update(truncated=True, next_cursor=str(end))
    logger.info(
        f"[consolidate] compress: clusters={len(clusters)} written={result['written']} skipped={skipped}"
    )
    return result


def _summary_nodes(
    db_path: str | None, context: TenantContext | None = None
) -> list[dict[str, Any]]:
    limit = _tuning(context).node_scan_limit
    nodes = store.list_nodes(layer="hot", status="active", limit=limit, db_path=db_path)
    return [
        node
        for node in nodes
        if (node.get("metadata") or {}).get("generated_by") == GENERATED_BY
    ]


def _summary_level(node: dict[str, Any]) -> int:
    try:
        return int((node.get("metadata") or {}).get(SUMMARY_LEVEL_FIELD) or 0)
    except (TypeError, ValueError):
        return 0


def _over_budget(items: list[dict[str, Any]], cap: int | None) -> list[dict[str, Any]]:
    """Items to fold. Cap 1 folds everything into one; otherwise the newest cap-1 stay."""
    if not cap or len(items) <= cap:
        return []
    return list(items) if cap == 1 else items[cap - 1 :]


def _merge_groups(
    summaries: list[dict[str, Any]],
    context: TenantContext | None = None,
) -> list[list[dict[str, Any]]]:
    """One fold group per over-budget bucket; the global budget folds on its own."""
    ctx = _ctx(context)
    level_max = _tuning(ctx).summary_level_max

    def foldable(victims: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [n for n in victims if _summary_level(n) < level_max]

    groups: list[list[dict[str, Any]]] = []
    taken: set[str] = set()
    per_episode = config.memory_max_summaries_per_episode(ctx)

    def node_scope(node: dict[str, Any]) -> str:
        meta = node.get("metadata") or {}
        return str(
            node.get("owner_scope_id")
            or meta.get("scope_id")
            or meta.get("owner_scope_id")
            or ""
        )

    if per_episode:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for node in summaries:
            meta = node.get("metadata") or {}
            episode = str(meta.get("episode_id") or "")
            buckets.setdefault(f"{node_scope(node)}\x00{episode}", []).append(node)
        for items in buckets.values():
            victims = foldable(_over_budget(items, per_episode))
            if len(victims) < 2:
                continue
            groups.append(victims)
            taken.update(node["node_id"] for node in victims)
    rest = [node for node in summaries if node["node_id"] not in taken]
    scoped: dict[str, list[dict[str, Any]]] = {}
    for node in rest:
        scoped.setdefault(node_scope(node), []).append(node)
    for items in scoped.values():
        victims = foldable(_over_budget(items, config.memory_max_summaries(ctx)))
        if len(victims) >= 2:
            groups.append(victims)
    return groups


def _node_importance(node: dict[str, Any]) -> int:
    """Default 5 matches the write path, so a fold never lowers importance."""
    try:
        return int((node.get("metadata") or {}).get("importance") or 5)
    except (TypeError, ValueError):
        return 5


def _node_importance_source(node: dict[str, Any]) -> str:
    from agent_gateway.services.memory import projection as memory_projection

    meta = dict(node.get("metadata") or {})
    return memory_projection.importance_source(meta)


async def merge_summaries(
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
    scope: Any = None,
    scope_filter: Any = None,
) -> int:
    with _scope_guard(scope, scope_filter, context):
        return await _merge_summaries_impl(
            db_path=db_path,
            now=now,
            context=context,
        )


async def _merge_summaries_impl(
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
) -> int:
    """Fold over-budget summaries into higher-level ones, one per bucket."""
    ctx = _ctx(context)
    if not (
        config.memory_max_summaries(ctx) or config.memory_max_summaries_per_episode(ctx)
    ):
        return 0
    if not llm_client.is_configured():
        return 0
    protect_at = config.memory_protect_importance(ctx)
    merged = 0
    from agent_gateway.core.principal import ScopeRef

    for group in _merge_groups(_summary_nodes(db_path, ctx), ctx):
        kept = [node for node in group if not _is_protected(node, protect_at)]
        if len(kept) < 2:
            continue
        group_scope = ScopeRef(
            ctx.tenant_id,
            _node_scope(str(kept[0]["node_id"]), {}, db_path, ctx),
        )
        with _scope_guard(group_scope, None, ctx):
            merged += await _merge_group(kept, db_path=db_path, now=now, context=ctx)
    return merged


async def _merge_group(
    nodes: list[dict[str, Any]],
    *,
    db_path: str | None,
    now: datetime | None,
    context: TenantContext | None = None,
) -> int:
    from agent_gateway.services.memory import hot as server_memory

    if len(nodes) < 2:
        return 0
    level_max = _tuning(context).summary_level_max
    rows = _hot_rows([node["node_id"] for node in nodes], context)
    covered = [
        (node, str(rows[node["node_id"]]["payload"].get("data") or "").strip())
        for node in nodes
        if node["node_id"] in rows
    ]
    covered = [(node, text) for node, text in covered if text]
    if len(covered) < 2:
        logger.info(
            f"[consolidate] merge skipped: {len(covered)} of {len(nodes)} summaries readable"
        )
        return 0
    level = min(max(_summary_level(node) for node, _ in covered) + 1, level_max)
    episodes = {
        str((node.get("metadata") or {}).get("episode_id") or "").strip()
        for node, _ in covered
    }
    prompt = prompt_loader.prompt(
        "consolidate", facts_text="\n".join(f"- {text}" for _, text in covered)
    )
    raw = await llm_client.achat(
        prompt,
        temperature=0.1,
        disable_thinking=True,
        retry=llm_client.BACKGROUND_RETRY,
        label="Summary merge failed",
    )
    parsed = llm_client.parse_json(raw) or {}
    summary = str(parsed.get("summary") or "").strip()
    if not summary:
        logger.warning(
            f"[consolidate] merge returned no summary for {len(covered)} inputs"
        )
        return 0
    result = server_memory._write_memory(
        {
            "content": summary,
            "context": str(parsed.get("context") or ""),
            "generated_by": GENERATED_BY,
            "tags": [CONSOLIDATION_TAG],
            "importance": max(_node_importance(node) for node, _ in covered),
            "importance_source": (
                "scored"
                if any(_node_importance_source(node) == "scored" for node, _ in covered)
                else "default"
            ),
            "episode_id": episodes.pop() if len(episodes) == 1 else "",
            SUMMARY_LEVEL_FIELD: level,
        },
        (now or datetime.now()).isoformat(),
        db_path=db_path,
        context=context,
    )
    memory_id = result.get("memory_id")
    if not memory_id:
        logger.warning("[consolidate] merge write returned no memory_id")
        return 0
    if result.get("deduped"):
        # The text collapsed onto an existing node, which stays active and keeps its
        # body; only the siblings are retired.
        logger.info(f"[consolidate] merge collapsed onto {memory_id}")
    victims = [node["node_id"] for node, _ in covered if node["node_id"] != memory_id]
    try:
        graph.add_edges(
            [(memory_id, node_id, "derived_from") for node_id in victims],
            db_path=db_path,
        )
    except Exception as e:  # noqa: BLE001 - the summary is already written
        logger.warning(f"[consolidate] derived_from edges failed: {e}")
    try:
        archived = server_memory.set_memory_status(
            victims,
            "archived",
            db_path=db_path,
            cold_stale_all_sources=True,
            context=context,
        )
    except Exception as e:  # noqa: BLE001 - keep the next run recoverable
        logger.warning(f"[consolidate] merge archive failed for {len(victims)}: {e}")
        return 0
    if archived.get("failed"):
        logger.warning(
            f"[consolidate] merge archived {archived.get('updated')} of {len(victims)}"
        )
    logger.info(
        f"[consolidate] merged {len(victims)} summaries into {memory_id} level={level}"
    )
    return 1


async def run_daily(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    sample_size: int | None = None,
    since: str = "",
    context: TenantContext | None = None,
    scope: Any = None,
    scope_filter: Any = None,
) -> dict[str, Any]:
    with _scope_guard(scope, scope_filter, context):
        return await _run_daily_impl(
            now=now,
            db_path=db_path,
            sample_size=sample_size,
            since=since,
            context=context,
        )


async def _run_daily_impl(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    sample_size: int | None = None,
    since: str = "",
    context: TenantContext | None = None,
) -> dict[str, Any]:
    from agent_gateway.services.maintenance.runner import run_maintenance

    params = {
        "now": now or datetime.now(),
        "db_path": db_path,
        "sample_size": sample_size,
        "since": since,
    }
    report = await asyncio.to_thread(
        run_maintenance, "daily", params=params, context=context
    )
    if report.truncated:
        raise RuntimeError(
            f"daily maintenance truncated at cursor {report.next_cursor}"
        )
    if report.error_items:
        failed = ", ".join(
            f"{item['phase']}: {item['reason_code']}" for item in report.error_items
        )
        raise RuntimeError(f"daily maintenance phases failed: {failed}")
    phases = {item["phase"]: item.get("result") or {} for item in report.phases}
    sampled = phases.get("relation_sample") or {}
    compressed = phases.get("cluster_compress") or {}
    synapse = phases.get("synapse_build") or {}
    synapses = {
        key: value
        for key, value in synapse.items()
        if key not in ("migrated", "skipped") and value is not None
    }
    for name in ("bridge_write", "orphan_sweep"):
        extra = phases.get(name) or {}
        synapses.update(
            {key: value for key, value in extra.items() if key != "skipped"}
        )
    return {
        "scored": phases.get("relevance_score") or 0,
        "pairs": len(sampled.get("pairs") or []),
        "edges": sampled.get("edges"),
        "clusters": len(sampled.get("clusters") or []),
        "compressed": compressed.get("compressed"),
        "merged": compressed.get("merged"),
        "network": {
            **(synapse.get("migrated") or {}),
            **(
                {"decay": (phases.get("decay") or {})["result"]}
                if (phases.get("decay") or {}).get("result") is not None
                else {}
            ),
        },
        "synapses": synapses,
        "replay": phases.get("replay") or {},
    }


async def _sweep_orphans(
    *, db_path: str | None, pair_mode: str, context: TenantContext | None = None
) -> dict[str, Any]:
    """Backfill edges for isolated neurons with a small review budget."""
    ctx = _ctx(context)
    limit = config.memory_neuron_orphan_sweep(ctx)
    if limit <= 0:
        return {"skipped": "disabled"}
    llm_pairs = config.memory_neuron_orphan_llm_pairs(ctx)
    if llm_pairs <= 0:
        return {"skipped": "llm_budget_disabled"}
    if not llm_client.is_configured():
        return {"skipped": "llm_unavailable"}
    orphans = await asyncio.to_thread(
        network_build.orphan_neurons,
        db_path,
        limit,
        member_max=1,
        order="oldest",
    )
    if not orphans:
        return {"orphans": 0, "member_max": 1, "llm_pairs": llm_pairs}
    built = await network_build.build_synapse_candidates(
        db_path=db_path,
        seed_neurons=orphans,
        seed_only=True,
        llm_limit=llm_pairs,
        concurrency=config.memory_neuron_review_concurrency(ctx),
        pair_mode=pair_mode,
        sparse_floor=config.memory_brain_sparse_floor(ctx),
        context=ctx,
    )
    written = await asyncio.to_thread(
        network_build.write_synapses,
        built["decisions"],
        db_path=db_path,
        context=ctx,
    )
    return {
        "orphans": len(orphans),
        "single_orphans": len(orphans),
        "member_max": 1,
        "llm_pairs": llm_pairs,
        "pairs": len(built["pairs"]),
        "written": written,
        "calls": built["calls"],
        "llm_skipped": built.get("llm_skipped", False),
    }


async def detect_contradictions(
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    sample_size: int | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
    scope: Any = None,
    scope_filter: Any = None,
) -> dict[str, Any]:
    with _scope_guard(scope, scope_filter, context):
        return await _detect_contradictions_impl(
            db_path=db_path,
            now=now,
            sample_size=sample_size,
            dry_run=dry_run,
            context=context,
        )


async def _detect_contradictions_impl(
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    sample_size: int | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    """Band pre-screen, then the existing LLM judge."""
    from agent_gateway.services.memory import hot as server_memory

    if not llm_client.is_configured():
        logger.info(
            "[consolidate] weekly contradiction pass skipped: llm not configured"
        )
        return {"pairs": 0, "disputes": 0}
    ctx = _ctx(context)
    tuning = _tuning(ctx)
    memory_tuning = _memory_tuning(ctx)
    resolved_sample = (
        tuning.contradiction_judge_budget if sample_size is None else sample_size
    )
    nodes = active_hot(db_path, ctx)
    rows = _hot_rows([node["node_id"] for node in nodes], ctx)
    protect_at = memory_tuning.memory_protect_importance
    node_ids = [
        node_id
        for node_id, entry in rows.items()
        if not entry["payload"].get("generated_by")
        and not _is_protected(entry["payload"], protect_at)
    ]
    candidates = await _candidate_pairs(
        node_ids,
        rows,
        memory_tuning.contradiction_similarity_min,
        memory_tuning.contradiction_similarity_max,
        resolved_sample,
    )
    confirmed, skipped = 0, 0
    review: list[dict[str, Any]] = []
    pending: list[tuple[str, str]] = []
    for _, left, right in candidates:
        if graph.has_edge(left, right, "disputes", db_path=db_path):
            skipped += 1
            continue
        pending.append((left, right))

    semaphore = asyncio.Semaphore(tuning.contradiction_concurrency)

    def _payload_fact(payload: dict[str, Any]) -> str:
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            fact = str(meta.get("fact") or "").strip()
            if fact:
                return fact
        fact = str(payload.get("fact") or "").strip()
        if fact:
            return fact
        data = str(payload.get("data") or "")
        if "\nContext: " in data:
            return data.rsplit("\nContext: ", 1)[0]
        return data

    async def judge(left: str, right: str) -> dict[str, Any] | None:
        async with semaphore:
            relations = await server_memory._check_consistency(
                _payload_fact(rows[left]["payload"]),
                [
                    {
                        "node_id": right,
                        "content": _payload_fact(rows[right]["payload"]),
                    }
                ],
                ctx,
            )
        for item in relations:
            if str(item.get("id") or "") == right:
                return item
        return None

    judged = await asyncio.gather(
        *(judge(left, right) for left, right in pending), return_exceptions=True
    )
    for (left, right), result in zip(pending, judged):
        if isinstance(result, BaseException):
            logger.warning(f"[consolidate] contradiction judge failed: {result}")
            continue
        if not result or result.get("relation") not in (
            "contradiction",
            "supersedes",
        ):
            continue
        confidence = server_memory._relation_confidence(result.get("confidence"))
        if confidence < memory_tuning.consistency_min_confidence:
            continue
        relation = str(result.get("relation") or "")
        if dry_run:
            review.append(
                {
                    "left": left,
                    "right": right,
                    "relation": relation,
                    "reason": str(result.get("reason") or ""),
                }
            )
            continue
        if relation == "supersedes":
            server_memory._supersede_target_ids(
                [right],
                left,
                datetime.now().isoformat(),
                db_path=db_path,
                context=ctx,
            )
            logger.info(f"[consolidate] superseded {right} by {left}")
            continue
        first, second = sorted((left, right))
        graph.add_edge(
            first,
            second,
            "disputes",
            metadata={"reason": str(result.get("reason") or "")},
            db_path=db_path,
        )
        server_memory._supersede_older(left, right, db_path=db_path, context=ctx)
        await asyncio.to_thread(strength.apply_ltd, left, db_path=db_path, context=ctx)
        await asyncio.to_thread(strength.apply_ltd, right, db_path=db_path, context=ctx)
        confirmed += 1
    logger.info(
        f"[consolidate] contradictions: nodes={len(node_ids)} "
        f"candidates={len(candidates)} confirmed={confirmed} skipped={skipped} "
        f"dry_run={dry_run}"
    )
    payload: dict[str, Any] = {
        "pairs": len(candidates),
        "disputes": confirmed,
        "ltd": confirmed * 2,
    }
    if dry_run:
        payload["dry_run"] = True
        payload["review"] = review
    return payload


def _is_protected(payload: dict[str, Any], protect_at: int | None) -> bool:
    meta = payload.get("metadata") or {}
    if payload.get("protected") or meta.get("protected"):
        return True
    if protect_at is None:
        return False
    try:
        importance = int(payload.get("importance") or meta.get("importance") or 0)
    except (TypeError, ValueError):
        return False
    return importance >= protect_at


async def _candidate_pairs(
    node_ids: list[str],
    rows: dict[str, dict[str, Any]],
    low: float,
    high: float,
    limit: int,
) -> list[tuple[float, str, str]]:
    """Neighbour lookups when the vector store can do them, matrix as fallback."""
    nearby: list[tuple[float, str, str]] | None = await asyncio.to_thread(
        _nearby_band_pairs, node_ids, rows, low, high, limit
    )
    if nearby is not None:
        return nearby
    pairs: list[tuple[float, str, str]] = await asyncio.to_thread(
        _band_pairs, node_ids, rows, low, high, limit
    )
    return pairs


def _nearby_band_pairs(
    node_ids: list[str],
    rows: dict[str, dict[str, Any]],
    low: float,
    high: float,
    limit: int,
    top_k: int = 10,
) -> list[tuple[float, str, str]] | None:
    """Per-node top-k neighbours inside the band; O(n * k) instead of O(n^2)."""
    from qdrant_client import models

    from agent_gateway.core import runtime_state

    runtime: Any = runtime_state
    hot = runtime.get_hot_memory()
    if hot is None or len(node_ids) < 2:
        return None
    allowed = set(node_ids)
    try:
        store = hot.vector_store
        pairs: dict[tuple[str, str], float] = {}
        for start in range(0, len(node_ids), 100):
            batch = node_ids[start : start + 100]
            hits = store.client.query_batch_points(
                collection_name=store.collection_name,
                requests=[
                    models.QueryRequest(
                        query=rows[node]["vector"], limit=top_k, with_payload=False
                    )
                    for node in batch
                ],
            )
            for source, result in zip(batch, hits):
                for point in getattr(result, "points", result):
                    target = str(point.id)
                    if target == source or target not in allowed:
                        continue
                    score = float(point.score)
                    if not low <= score <= high:
                        continue
                    key = (source, target) if source < target else (target, source)
                    pairs[key] = max(pairs.get(key, 0.0), score)
        ordered = sorted(
            ((score, left, right) for (left, right), score in pairs.items()),
            key=lambda item: -item[0],
        )
        return ordered[:limit]
    except Exception as e:  # noqa: BLE001 - fall back to the exact matrix
        logger.warning(f"[consolidate] neighbour lookup unavailable: {e}")
        return None


def _band_pairs(
    node_ids: list[str],
    rows: dict[str, dict[str, Any]],
    low: float,
    high: float,
    limit: int,
) -> list[tuple[float, str, str]]:
    """Pairs whose similarity sits inside the contradiction band, closest first."""
    if len(node_ids) < 2:
        return []
    import numpy as np

    matrix = np.asarray([rows[node]["vector"] for node in node_ids], dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    normed = matrix / np.clip(norms, 1e-10, None)
    sims = normed @ normed.T
    pairs: list[tuple[float, str, str]] = []
    for i in range(len(node_ids)):
        for j in range(i + 1, len(node_ids)):
            score = float(sims[i, j])
            if low <= score <= high:
                pairs.append((score, node_ids[i], node_ids[j]))
    pairs.sort(key=lambda item: -item[0])
    return pairs[:limit]


def forget_expired(
    db_path: str | None = None,
    now: datetime | None = None,
    context: TenantContext | None = None,
) -> int:
    """Run the archive pass; it archives by quality window and never deletes."""
    from agent_gateway.services.memory.archive import run_archive_sync_impl
    from agent_gateway.core import runtime_state

    runtime: Any = runtime_state
    try:
        archived_hot, _, _ = run_archive_sync_impl(
            runtime.get_hot_memory(),
            runtime.get_qdrant(),
            now,
            context=context,
        )
        return archived_hot
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[consolidate] forgetting failed: {e}")
        return 0


async def run_weekly(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    sample_size: int | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
    scope: Any = None,
    scope_filter: Any = None,
) -> dict[str, Any]:
    with _scope_guard(scope, scope_filter, context):
        return await _run_weekly_impl(
            now=now,
            db_path=db_path,
            sample_size=sample_size,
            dry_run=dry_run,
            context=context,
        )


async def _run_weekly_impl(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    sample_size: int | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    from agent_gateway.services.maintenance.runner import run_maintenance

    params = {
        "now": now or datetime.now(),
        "db_path": db_path,
        "sample_size": sample_size,
    }
    report = await asyncio.to_thread(
        run_maintenance, "weekly", params=params, dry_run=dry_run, context=context
    )
    if report.truncated:
        raise RuntimeError(
            f"weekly maintenance truncated at cursor {report.next_cursor}"
        )
    if report.error_items:
        failed = ", ".join(
            f"{item['phase']}: {item['reason_code']}" for item in report.error_items
        )
        raise RuntimeError(f"weekly maintenance phases failed: {failed}")
    phases = {item["phase"]: item.get("result") or {} for item in report.phases}
    cleanup = phases.get("orphan_cleanup") or {}
    network_result: dict[str, Any] = {}
    if config.memory_neuron_enabled(
        _ctx(context)
    ) and config.memory_neuron_maintenance_enabled(_ctx(context)):
        network_result = {
            "tiers": (phases.get("score_normalize") or {}).get("result"),
            "unbound": (phases.get("weak_prune") or {}).get("result"),
            "purged": cleanup.get("purged"),
            "capped": cleanup.get("capped"),
        }
    return {
        "disputes": (phases.get("contradiction_seal") or {}).get("result"),
        "archived": cleanup.get("archived", 0),
        "network": network_result,
        "unreferenced_entities": cleanup.get("unreferenced_entities", 0),
    }


def _state_path() -> Path:
    return store.graph_db_path().parent / storage.CONSOLIDATION_STATE_FILE


def read_state() -> dict[str, Any]:
    try:
        state: dict[str, Any] = json.loads(_state_path().read_text(encoding="utf-8"))
        return state
    except (OSError, ValueError):
        return {}


def write_state(state: dict[str, Any]) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logger.warning(f"[consolidate] state write failed: {e}")


async def consolidation_scheduler(
    ensure_hot_memory: Callable[[], Awaitable[Any]],
    *,
    daily_seconds: int = 24 * 3600,
    weekly_seconds: int = 7 * 24 * 3600,
    interval_seconds: int = 3600,
    start_delay: int = 900,
    context: TenantContext | None = None,
) -> None:
    """Wall-clock driver: daily work every day, weekly work every week."""
    schedule_status.configure(
        "consolidation",
        enabled=True,
        interval_seconds=interval_seconds,
        next_run_in_seconds=start_delay,
    )
    logger.info(
        f"[consolidate] scheduler armed: start_delay={start_delay}s "
        f"daily={daily_seconds}s weekly={weekly_seconds}s interval={interval_seconds}s"
    )
    await asyncio.sleep(start_delay)
    while True:
        try:
            await ensure_hot_memory()
            try:
                rejudged = await anchor_rejudge.run_auto_rejudge()
            except Exception as exc:  # noqa: BLE001 - tick failure must not stop loop
                logger.warning(f"[consolidate] anchor rejudge tick failed: {exc}")
            else:
                if rejudged.get("examined"):
                    logger.info(f"[consolidate] anchor rejudge: {rejudged}")
            state = read_state()
            now_ts = time.time()
            if now_ts - float(state.get("daily", 0) or 0) >= daily_seconds:
                started = time.monotonic()
                trace_id = schedule_status.start("consolidation")
                previous = float(state.get("daily", 0) or 0)
                since = (
                    datetime.fromtimestamp(previous).astimezone().isoformat()
                    if previous
                    else ""
                )
                try:
                    result = await run_daily(since=since, context=context)
                except Exception as exc:
                    schedule_status.finish(
                        "consolidation", "error", error=str(exc), trace_id=trace_id
                    )
                    raise
                state["daily"] = now_ts
                write_state(state)
                schedule_status.finish(
                    "consolidation",
                    "ok",
                    result={"job": "daily", "result": result},
                    trace_id=trace_id,
                )
                logger.info(
                    f"[consolidate] daily done in {time.monotonic() - started:.1f}s: {result}"
                )
            if now_ts - float(state.get("weekly", 0) or 0) >= weekly_seconds:
                started = time.monotonic()
                trace_id = schedule_status.start("consolidation")
                try:
                    result = await run_weekly(context=context)
                except Exception as exc:
                    schedule_status.finish(
                        "consolidation", "error", error=str(exc), trace_id=trace_id
                    )
                    raise
                state["weekly"] = now_ts
                write_state(state)
                schedule_status.finish(
                    "consolidation",
                    "ok",
                    result={"job": "weekly", "result": result},
                    trace_id=trace_id,
                )
                logger.info(
                    f"[consolidate] weekly done in {time.monotonic() - started:.1f}s: {result}"
                )
        except Exception as e:  # noqa: BLE001 - the loop must survive one bad run
            logger.warning(f"[consolidate] run failed: {e}", exc_info=True)
        schedule_status.configure("consolidation", next_run_in_seconds=interval_seconds)
        await asyncio.sleep(interval_seconds)
