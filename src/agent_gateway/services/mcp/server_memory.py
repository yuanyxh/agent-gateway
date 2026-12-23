"""Memory tool handlers; operational memory logic lives in services.memory.hot.

Contains the mem0 hot-layer lifecycle, the cold-layer search, heat/contradiction
bookkeeping, and the memory tool handlers. server.py keeps the entry point,
project/websearch tools, and the HTTP endpoints; the few functions it still
calls are exported without the leading underscore.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from agent_gateway.core import config
from mcp.types import TextContent

from agent_gateway.core.conventions import ERROR_ANCHOR_NOT_FOUND
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_lifecycle import (
    visible_to,
)
from agent_gateway.services.memory.dimensions import (
    GROUPING_DIMENSIONS,
    LANGUAGE_TYPES,
    MEMORY_ROLES,
    MEMORY_TASK_TYPES,
    dimension_text,
    enum_value,
)
from agent_gateway.core.settings import (
    COLD_COLLECTION,
    COLD_STALE_FIELD,
    DEFAULT_USER_ID,
    ERR_HOT_LAYER_NOT_READY,
    ERR_MEMORY_IDS_EMPTY,
    ERR_VALUE_INVALID,
    HOT_INIT_RUNTIME_COOLDOWN,
    PROCESSED_MAX_BIT,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_SUPERSEDED,
    err_bit_out_of_range,
)
from agent_gateway.core.embedder import (
    EMBEDDER_SPEC,
)
from agent_gateway.core.runtime_state import (
    get_hot_memory,
    get_qdrant,
)
from agent_gateway.services.mcp.server_tool_schema import (
    DEFAULT_CATCH_UP_LIMIT,
    DEFAULT_CATCH_UP_MAX_CHARS,
    DEFAULT_RECALL_LIMIT,
    DEFAULT_RECALL_MAX_CHARS,
)
from agent_gateway.services.mcp.server_utils import ToolHandler, dumps, int_arg
from agent_gateway.services.memory import anchors as memory_anchors
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.memory import strength as memory_strength
from agent_gateway.services.retrieval.arms.lexical import LexicalMemoryArm
from agent_gateway.services.retrieval.arms.recall import (
    ColdMemoryArm,
    HotMemoryArm,
    NotesArm,
    expand_episodes,
)
from agent_gateway.services.retrieval.arms.recall import (  # noqa: F401
    dense_vector as _dense_vector,
    dot as _dot,
    project_hot_result as _project_hot_result,
)
from agent_gateway.core.config import (
    memory_neuron_eval_freeze,
    rank_signal_weights,
)
from agent_gateway.services.retrieval.arms.semantic import SemanticArm
from agent_gateway.services.retrieval.fusion.score import SignalWeightedFusion
from agent_gateway.services.retrieval.gate.relevance import LayerPresenceGate
from agent_gateway.services.retrieval.gate.thresholds import floors_for
from agent_gateway.services.retrieval.pipeline import Pipeline, Stage
from agent_gateway.services.retrieval.rerank import get_reranker
from agent_gateway.services.retrieval.text.analyzer import detect_language
from agent_gateway.services.retrieval.types import Query

from agent_gateway.services.memory.hot import (  # noqa: F401
    _patch_mem0_fastembed,
    _MERGE_TASKS as _hot_MERGE_TASKS,
    MEM0_CONFIG,
    _hot_runtime_failures,
    _hot_last_init_attempt,
    _hot_retry_delay,
    _init_hot_memory,
    _ensure_hot_lock,
    ensure_hot_memory as ensure_hot_memory,
    _note_needles,
    _new_episode_id,
    _episode_size,
    _inherit_episode_id,
    _cold_episode_id as _cold_episode_id,
    _importance,
    _level,
    _dimensions_of,
    _build_metadata,
    _memory_status,
    _active_similar,
    _update_metadata,
    _touch_hot_access,
    _mark_superseded,
    _mark_cold_stale,
    _embed_text,
    _content_warning,
    _write_memory,
    _entity_resolution_maps,
    _persist_semantics,
    _extract_semantics,
    _cold_node_id,
    _check_contradiction,
    _mark_hot_disputed,
    set_processed_bit as set_processed_bit,
    set_memory_status as set_memory_status,
    _memory_created_at,
    _supersede_older,
    _MAX_CONTRADICTION_TASKS,
    _contradiction_band,
    _contradiction_check_hot,
    _contradiction_queue,
    _contradiction_workers,
    _contradiction_worker,
    spawn_contradiction_check as spawn_contradiction_check,
    contradiction_check_cold as contradiction_check_cold,
)

logger = setup_logging("server")
_MERGE_TASKS = _hot_MERGE_TASKS

HANDLERS: dict[str, ToolHandler] = {}


def _register(name: str) -> Callable[[ToolHandler], ToolHandler]:
    def decorator(func: ToolHandler) -> ToolHandler:
        HANDLERS[name] = func
        return func

    return decorator


def _hot_not_ready_response() -> list[TextContent]:
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "error": ERR_HOT_LAYER_NOT_READY,
                    "retry_after_seconds": HOT_INIT_RUNTIME_COOLDOWN,
                }
            ),
        )
    ]


@_register("remember")
async def _handle_remember(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    now_iso = datetime.now().isoformat()
    result = _write_memory(arguments, now_iso)
    if result.get("memory_id") and not result.get("deduped"):
        spawn_contradiction_check(
            _contradiction_check_hot(
                _embed_text(arguments),
                result["memory_id"],
                str(arguments.get("content") or ""),
            )
        )
    return [TextContent(type="text", text=dumps(result))]


@_register("remember_batch")
async def _handle_remember_batch(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    memories = arguments.get("memories", [])
    if not memories:
        return [
            TextContent(type="text", text=dumps({"error": "memories array is empty"}))
        ]
    results = []
    now_iso = datetime.now().isoformat()
    batch_defaults = {
        key: str(arguments.get(key) or "").strip()
        for key in (
            "episode_id",
            "project",
            "subsystem",
            "task",
            "task_type",
            "ticket",
            "language",
            "interaction",
            "session_id",
            "role",
        )
    }
    batch_defaults = {key: value for key, value in batch_defaults.items() if value}
    for mem in memories:
        item = mem
        for key, value in batch_defaults.items():
            if not str(mem.get(key) or "").strip():
                item = {**item, key: value}
        try:
            item_result = _write_memory(item, now_iso)
        except Exception as e:
            item_result = {"success": False, "error": str(e)}
        results.append(item_result)
        if item_result.get("memory_id") and not item_result.get("deduped"):
            spawn_contradiction_check(
                _contradiction_check_hot(
                    _embed_text(item),
                    item_result["memory_id"],
                    str(item.get("content") or ""),
                )
            )
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "results": results,
                    "total": len(results),
                    "succeeded": sum(1 for r in results if r.get("success")),
                    "failed": sum(1 for r in results if not r.get("success")),
                }
            ),
        )
    ]


def _recall_keywords(arguments: dict[str, Any]) -> list[str]:
    """Keyword terms from the request; a bare string is accepted as one term."""
    raw = arguments.get("keywords")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        # Older callers sent the whole query as `query`; keep them working.
        legacy = str(arguments.get("query") or "").strip()
        return [legacy] if legacy else []
    return [str(term).strip() for term in raw if str(term).strip()]


def _recall_dimensions(
    arguments: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """Explicit dimension values, normalized the same way a write normalizes them."""
    filters = {
        "project": dimension_text(arguments.get("project")),
        "ticket": dimension_text(arguments.get("ticket")),
        "language": enum_value(arguments.get("language"), LANGUAGE_TYPES),
    }
    boost = {
        "subsystem": dimension_text(arguments.get("subsystem")),
        "task": dimension_text(arguments.get("task")),
        "task_type": enum_value(arguments.get("task_type"), MEMORY_TASK_TYPES),
        "narrative_role": enum_value(arguments.get("role"), MEMORY_ROLES),
        "session_id": dimension_text(arguments.get("session_id")),
    }
    return (
        {key: value for key, value in filters.items() if value},
        {key: value for key, value in boost.items() if value},
    )


@_register("recall")
async def _handle_recall(arguments: dict[str, Any]) -> list[TextContent]:
    keywords = _recall_keywords(arguments)
    semantic = str(arguments.get("query") or "").strip()
    text = " ".join(keywords) or semantic
    if not text:
        return [
            TextContent(
                type="text",
                text=dumps({"error": "keywords must contain at least one term"}),
            )
        ]
    limit = int_arg(arguments, "limit", DEFAULT_RECALL_LIMIT)
    max_chars = int_arg(arguments, "max_chars", DEFAULT_RECALL_MAX_CHARS)
    if max_chars < 0:
        max_chars = DEFAULT_RECALL_MAX_CHARS
    include_archived = arguments.get("include_archived", False)
    include_superseded = bool(arguments.get("include_superseded", False))
    layers = arguments.get("layers")
    if isinstance(layers, str):
        layers = [layers]
    layers = set(layers) if layers else {"hot", "cold"}
    hot_enabled = "hot" in layers
    cold_enabled = "cold" in layers
    # Lazy hot-layer init: skipping this step makes the first recall after a restart
    # silently drop the entire hot layer (`if get_hot_memory()` is false so it is skipped and
    # hot_count is 0). Init failure does not terminate — the cold layer and notes do not
    # depend on the hot layer, so recall should degrade rather than fail.
    await ensure_hot_memory()
    dimension_filters, dimension_boost = _recall_dimensions(arguments)
    request = Query(
        text=text,
        language=detect_language(text),
        root_text=text,
        semantic_text=semantic,
        terms=tuple(keywords),
        filters=dimension_filters,
        boost=dimension_boost,
        expose=GROUPING_DIMENSIONS,
    )

    def _run() -> dict[str, Any]:
        # Build and run on one worker: the first get_reranker() loads ONNX.
        pipeline = _build_recall_pipeline(
            hot_enabled=hot_enabled,
            cold_enabled=cold_enabled,
            include_archived=include_archived,
            include_superseded=include_superseded,
        )
        return pipeline.run_query(
            request,
            limit,
            {
                "reader_agent_id": str(arguments.get("agent_id") or "unknown"),
                "include_archived": include_archived,
            },
            "recall",
        )

    anchors_payload: list[dict[str, Any]] = []
    anchors_truncated = False
    anchor_meta: dict[str, Any] = {}
    anchors_budget_skipped = False

    def _run_anchors() -> tuple[list[dict[str, Any]], bool, dict[str, Any], bool]:
        payload: list[dict[str, Any]] = []
        truncated = False
        meta: dict[str, Any] = {}
        skipped = False
        try:
            memory_anchors.ensure_default_anchors(DEFAULT_USER_ID)
            anchor_limit = config.memory_anchors_recall_max_chars()
            anchor_budget = (
                min(anchor_limit, max_chars // 4) if max_chars > 0 else anchor_limit
            )
            if anchor_budget >= 64:
                anchor_text = " ".join(part for part in (text, semantic) if part)
                payload, _ = memory_anchors.recall_anchors(
                    anchor_text,
                    user_id=DEFAULT_USER_ID,
                    limit=config.memory_anchors_recall_max_anchors(),
                    max_related=config.memory_anchors_recall_max_related(),
                    max_chars=anchor_budget,
                    fuzzy=config.memory_anchors_fuzzy_match(),
                    fuzzy_floor=config.memory_anchors_fuzzy_floor(),
                    touch=not memory_neuron_eval_freeze(),
                    query_text=anchor_text,
                    meta=meta,
                )
                truncated = (
                    bool(meta.get("all_dropped"))
                    or bool(meta.get("truncated"))
                    or any(bool(item.get("truncated")) for item in payload)
                )
            else:
                skipped = True
                truncated = True
                meta = {
                    "budget_skipped": True,
                    "remaining": None,
                    "reason": "budget_below_minimum",
                }
        except Exception as e:  # noqa: BLE001 - anchors must not break recall
            logger.warning(f"[anchors] recall anchors failed: {e}")
            return [], False, {}, skipped
        return payload, truncated, meta, skipped

    if config.memory_anchors_enabled():
        pipeline_future = asyncio.to_thread(_run)
        anchors_future = asyncio.to_thread(_run_anchors)
        out, anchor_state = await asyncio.gather(pipeline_future, anchors_future)
        anchors_payload, anchors_truncated, anchor_meta, anchors_budget_skipped = (
            anchor_state
        )
    else:
        out = await asyncio.to_thread(_run)
    anchor_chars = len(dumps(anchors_payload)) if anchors_payload else 0
    result_budget = max(1, max_chars - anchor_chars) if max_chars > 0 else max_chars
    top = out["results"]
    related = out["related"]
    candidates = out.get("candidates") or []
    top_before = len(top)
    related_before = len(related)
    candidates_before = len(candidates)
    # The budget is spent on the primary results first, then candidates and
    # related context, so entry points never crowd out confirmed hits.
    top, top_truncated, used = _bound_catch_up_results(top, result_budget)
    results_content_truncated = any(bool(item.get("content_truncated")) for item in top)
    if top_truncated:
        related = []
        candidates = []
    elif result_budget > 0:
        remaining = result_budget - used
        candidates, _, candidate_used = (
            _bound_catch_up_results(candidates, remaining)
            if remaining > 0
            else ([], False, 0)
        )
        remaining -= candidate_used
        related, _, _ = (
            _bound_catch_up_results(related, remaining)
            if remaining > 0
            else ([], False, 0)
        )
    # After truncation: only the rows that survived are ones the caller saw.
    # Promoted below-floor rows are weak hits; counting them as access or
    # co-activation would let a near miss reinforce itself into a confident one.
    confirmed = [row for row in top if not row.get("promoted_candidate")]
    if not memory_neuron_eval_freeze():
        await asyncio.to_thread(_touch_hot_access, confirmed)
        try:
            await asyncio.to_thread(memory_strength.reinforce_after_recall, confirmed)
            await asyncio.to_thread(memory_strength.coactivate_recalled, confirmed)
        except Exception as e:  # noqa: BLE001 - reinforcement must not drop recalled rows
            logger.warning(f"[memory] reinforce after recall failed: {e}")
    status = out["status"]
    filtered = int(out.get("filtered") or 0)
    fallback_count = int(out.get("fallback_count") or 0)
    floor_fallback_count = int(out.get("floor_fallback_count") or 0)
    rerank_fallback_count = int(out.get("rerank_fallback_count") or 0)
    anchor_dropped = anchor_meta.get("dropped") or {}
    drop_counts = {
        "results": max(0, top_before - len(top)),
        "candidates": max(0, candidates_before - len(candidates)),
        "related": max(0, related_before - len(related)),
        "anchors": int(
            sum(int(value or 0) for value in anchor_dropped.values())
            if isinstance(anchor_dropped, dict)
            else anchor_dropped or 0
        ),
    }
    remaining_count = sum(drop_counts.values()) + int(anchor_meta.get("remaining") or 0)
    truncation_reasons: list[str] = []
    anchors_dropped = anchor_meta.get("dropped")
    anchor_drop_any = bool(anchor_meta.get("all_dropped")) or (
        isinstance(anchors_dropped, dict)
        and any(int(value or 0) > 0 for value in anchors_dropped.values())
    )
    if max_chars > 0 and (
        top_truncated
        or results_content_truncated
        or any(drop_counts.values())
        or anchor_drop_any
    ):
        truncation_reasons.append("chars")
    if (
        int(anchor_meta.get("facts_remaining") or 0) > 0
        or int(anchor_meta.get("related_remaining") or 0) > 0
        or bool(anchor_meta.get("candidates_truncated"))
        or bool(anchor_meta.get("related_truncated"))
    ):
        truncation_reasons.append("limit")
    relevance_filtered = int(anchor_meta.get("relevance_filtered") or 0)
    if relevance_filtered > 0:
        truncation_reasons.append("relevance")
    if anchors_budget_skipped:
        truncation_reasons.append("budget")
    truncated = bool(
        top_truncated
        or results_content_truncated
        or anchors_truncated
        or relevance_filtered > 0
        or any(drop_counts.values())
    )
    if truncated and not truncation_reasons:
        truncation_reasons.append("anchors")
    payload = {
        "status": status,
        "results": top,
        "candidates": candidates,
        "related": related,
        "anchors": anchors_payload,
        "anchors_truncated": anchors_truncated,
        "truncated": truncated,
        "truncated_by": (",".join(truncation_reasons) if truncation_reasons else None),
        "dropped": drop_counts,
        "remaining": remaining_count,
        "count": len(top),
        # Rows a dimension filter removed, so an empty result is explainable.
        "filtered": filtered,
        "fallback_count": fallback_count,
        "floor_fallback_count": floor_fallback_count,
        "rerank_fallback_count": rerank_fallback_count,
        "promoted_count": int(out.get("promoted_count") or 0),
        "promoted_lead": bool(out.get("promoted_lead")),
        "rerank_rescued_count": int(out.get("rerank_rescued_count") or 0),
        "rerank_rejected_count": int(out.get("rerank_rejected_count") or 0),
        "errors": out.get("errors") or [],
        # The pipeline already writes this trace; returning it lets callers and
        # adoption analysis join a result back to its arms.
        "trace_id": out.get("trace_id") or "",
    }
    anchor_relevance = anchor_meta.get("relevance")
    payload["anchors_relevance"] = (
        anchor_relevance if isinstance(anchor_relevance, dict) else None
    )
    if anchors_budget_skipped:
        payload["anchors_budget_skipped"] = True
    if payload["truncated"]:
        hints = []
        if "chars" in truncation_reasons:
            hints.append("Increase max_chars or narrow the query")
        if "limit" in truncation_reasons:
            hints.append("Increase anchor fact/related limits or narrow the query")
        if "relevance" in truncation_reasons:
            hints.append(
                "Local relevance selection filtered anchor facts; rephrase the query "
                "or inspect anchors_relevance"
            )
        if "budget" in truncation_reasons:
            hints.append("Increase max_chars so anchors receive a budget")
        if "anchors" in truncation_reasons:
            hints.append("Inspect anchors_truncated and narrow the query")
        if not hints:
            hints.append("Inspect dropped counts and narrow the query")
        payload["truncation_hint"] = "; ".join(hints) + "."
    if status == "candidates_only":
        reasons = {str(row.get("reason") or "") for row in candidates}
        if reasons == {"filter_miss"}:
            payload["hint"] = (
                "Every match failed the dimension filter; candidates are excluded "
                "rows, not answers."
            )
        else:
            payload["hint"] = (
                "No result cleared both the floor and the reranker; candidates are "
                "unconfirmed entry points, not answers."
            )
    elif status == "weak_match":
        payload["hint"] = "Results are lexical or related context, not semantic hits."
    elif status == "empty":
        payload["hint"] = (
            "No memory cleared the relevance floor; try a more specific topic."
        )
    return [TextContent(type="text", text=dumps(payload))]


@_register("anchor_get")
async def _handle_anchor_get(arguments: dict[str, Any]) -> list[TextContent]:
    anchor = str(arguments.get("anchor") or "").strip()
    if not anchor:
        return [
            TextContent(
                type="text",
                text=dumps({"ok": False, "error_code": ERROR_ANCHOR_NOT_FOUND}),
            )
        ]
    await asyncio.to_thread(memory_anchors.ensure_default_anchors, DEFAULT_USER_ID)
    profile = await asyncio.to_thread(
        memory_anchors.anchor_profile,
        anchor,
        user_id=DEFAULT_USER_ID,
        max_related=config.memory_anchors_recall_max_related(),
        include_related_profiles=True,
    )
    if profile is None:
        return [
            TextContent(
                type="text",
                text=dumps({"ok": False, "error_code": ERROR_ANCHOR_NOT_FOUND}),
            )
        ]
    from agent_gateway.services.memory import anchor_summary

    entity_id = str(profile["entity_id"])
    refresh_requested = False
    if bool(arguments.get("refresh", False)):
        try:
            refresh_requested = (
                await asyncio.to_thread(
                    anchor_summary.schedule_refresh,
                    [entity_id],
                    trigger="refresh_param",
                    force=True,
                )
                > 0
            )
        except Exception as exc:  # noqa: BLE001 - summary refresh is best-effort
            logger.warning(f"[anchor_summary] refresh request failed: {exc}")
    try:
        view = await asyncio.to_thread(
            anchor_summary.summary_view,
            entity_id,
            facts=profile.get("facts") or [],
        )
    except Exception as exc:  # noqa: BLE001 - summary must not break anchor_get
        logger.warning(f"[anchor_summary] summary read failed: {exc}")
        view = None
    profile["summary"] = view
    if (
        not refresh_requested
        and not (view and view.get("generating"))
        and (view is None or view.get("stale"))
    ):
        try:
            await asyncio.to_thread(
                anchor_summary.schedule_refresh, [entity_id], trigger="access"
            )
        except Exception as exc:  # noqa: BLE001 - summary refresh is best-effort
            logger.warning(f"[anchor_summary] access trigger failed: {exc}")
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "ok": True,
                    "anchor": profile,
                    "summary_refresh_requested": refresh_requested,
                }
            ),
        )
    ]


@_register("anchor_list")
async def _handle_anchor_list(arguments: dict[str, Any]) -> list[TextContent]:
    query = str(arguments.get("query") or "")
    limit = max(1, min(int_arg(arguments, "limit", 20), 100))
    include_implicit = bool(arguments.get("include_implicit", False))
    await asyncio.to_thread(memory_anchors.ensure_default_anchors, DEFAULT_USER_ID)
    rows = await asyncio.to_thread(
        memory_anchors.list_anchors,
        query,
        limit=limit,
        include_implicit=include_implicit,
    )
    return [
        TextContent(
            type="text",
            text=dumps({"anchors": rows, "count": len(rows)}),
        )
    ]


def _recall_rerank_enabled() -> bool:
    """On by default after the 2026-11-09 known-item comparison.

    100 samples, limit 10: hit@1 0.90 -> 0.97, mrr 0.932 -> 0.975,
    chars/query 1621.5 -> 1238.7, p95 458 -> 2552 ms (budget 3000).
    `RECALL_RERANK=0` disables it without a code change.
    """
    value = os.environ.get("RECALL_RERANK", "1").strip().lower()
    return value not in ("", "0", "false", "off")


def _build_recall_pipeline(
    *,
    hot_enabled: bool = True,
    cold_enabled: bool = True,
    include_archived: bool = False,
    include_superseded: bool = False,
) -> Pipeline:
    # Floors are measured for the active embedder; a constant calibrated on one
    # model silently discards another model's hits.
    floors = floors_for(EMBEDDER_SPEC.tag)
    arms: list[Any] = []
    # Hot and cold are one tier: both score against the same embedding, so their
    # hits are comparable and must compete on score. Splitting them let a short
    # hot result starve a better cold hit (measured: cold held the 0.764 match
    # while hot's 0.56 filled the limit).
    memory_arms: list[Any] = []
    if hot_enabled:
        memory_arms.append(
            HotMemoryArm(
                min_score=floors["hot"],
                include_archived=include_archived,
                include_superseded=include_superseded,
            )
        )
    if cold_enabled:
        memory_arms.append(
            ColdMemoryArm(
                min_score=floors["cold"],
                include_archived=include_archived,
            )
        )
    layers = tuple(
        name
        for name, enabled in (("hot", hot_enabled), ("cold", cold_enabled))
        if enabled
    )
    if layers:
        memory_arms.append(
            LexicalMemoryArm(
                include_archived=include_archived,
                include_superseded=include_superseded,
                layers=layers,
            )
        )
    arms.extend(memory_arms)
    stages: list[Stage] = []
    if memory_arms:
        stages.append(Stage(name="memory", arms=memory_arms))
    if config.memory_brain_semantic():
        semantic_arm = SemanticArm()
        arms.append(semantic_arm)
        stages.append(Stage(name="semantic", arms=[semantic_arm]))
    notes_arm = NotesArm(
        min_coverage=floors["notes_coverage"],
        min_semantic=floors["notes_semantic"],
    )
    arms.append(notes_arm)
    # Notes stay a last resort: entered only when the memory tier found nothing.
    stages.append(Stage(name="notes", arms=[notes_arm], only_if_empty=True))
    return Pipeline(
        name="recall",
        arms=arms,
        fusion=SignalWeightedFusion(**rank_signal_weights()),
        gate=LayerPresenceGate(),
        reranker=get_reranker() if _recall_rerank_enabled() else None,
        expander=expand_episodes,
        stages=stages,
        layered=True,
    )


def _bound_catch_up_results(
    results: list[dict[str, Any]], max_chars: int
) -> tuple[list[dict[str, Any]], bool, int]:
    """Keep the newest results within a character budget.

    The first item is always returned; if it alone exceeds the budget, only its
    content is truncated so pagination can still advance. Returns the kept rows,
    whether anything was dropped, and the characters actually used.
    """
    if max_chars <= 0:
        return results, False, 0
    kept: list[dict[str, Any]] = []
    used = 0
    for item in results:
        encoded = dumps(item)
        if used + len(encoded) <= max_chars:
            kept.append(item)
            used += len(encoded)
            continue
        if not kept:
            trimmed = dict(item)
            content = trimmed.get("content")
            if isinstance(content, str):
                keep = len(content)
                while keep > 0:
                    trimmed["content"] = content[:keep]
                    trimmed["content_truncated"] = True
                    if len(dumps(trimmed)) <= max_chars:
                        break
                    keep //= 2
                if len(dumps(trimmed)) > max_chars:
                    trimmed["content"] = ""
            kept.append(trimmed)
            used = len(dumps(trimmed))
        return kept, True, used
    return kept, False, used


@_register("catch_up")
async def _handle_catch_up(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    since_days = arguments.get("since_days", 3)
    include_superseded = bool(arguments.get("include_superseded", False))
    agent_id = str(arguments.get("agent_id") or "unknown")
    limit = max(1, min(int_arg(arguments, "limit", DEFAULT_CATCH_UP_LIMIT), 500))
    offset = max(0, int_arg(arguments, "offset", 0))
    max_chars = int_arg(arguments, "max_chars", DEFAULT_CATCH_UP_MAX_CHARS)
    if max_chars < 0:
        max_chars = DEFAULT_CATCH_UP_MAX_CHARS
    try:
        data = get_hot_memory().get_all(
            filters={"user_id": DEFAULT_USER_ID}, top_k=5000
        )
        if isinstance(data, dict):
            data = data.get("results", [])
    except Exception as e:
        logger.warning(f"Hot layer catch_up failed: {e}")
        data = []
    since_ts = (datetime.now() - timedelta(days=since_days)).timestamp()
    data = [
        m
        for m in data
        if datetime.fromisoformat(m.get("created_at", "")).timestamp() >= since_ts
        and visible_to(m.get("metadata"), agent_id)
        and _memory_status(m.get("metadata")) != STATUS_DELETED
        and (
            include_superseded or _memory_status(m.get("metadata")) != STATUS_SUPERSEDED
        )
    ]
    data = sorted(
        data,
        key=lambda x: datetime.fromisoformat(x.get("created_at", "")).timestamp(),
        reverse=True,
    )
    total = len(data)
    window = data[offset : offset + limit]
    results, char_truncated, _ = _bound_catch_up_results(
        [_project_hot_result(m) for m in window], max_chars
    )
    payload = {
        "results": results,
        "count": total,
        "returned": len(results),
        "offset": offset,
        "limit": limit,
        "truncated": char_truncated or offset + len(results) < total,
    }
    if char_truncated:
        payload["truncated_by"] = "chars"
    elif offset + len(results) < total:
        payload["truncated_by"] = "limit"
    if offset + len(results) < total:
        payload["has_more"] = True
        payload["next_offset"] = offset + len(results)
    return [TextContent(type="text", text=dumps(payload))]


@_register("forget")
async def _handle_forget(arguments: dict[str, Any]) -> list[TextContent]:
    memory_id = str(arguments.get("memory_id") or "")
    point_id = str(arguments.get("point_id") or "")
    layer = str(arguments.get("layer") or "hot")
    result: dict[str, Any] = {"success": True, "layer": layer, "errors": []}
    if layer not in ("hot", "cold", "all"):
        result["success"] = False
        result["errors"].append("layer must be hot, cold or all")
        return [TextContent(type="text", text=dumps(result))]
    if layer in ("hot", "all"):
        if not memory_id:
            result["errors"].append("memory_id is required for hot forget")
            result["hot"] = {"success": False, "error": "memory_id is required"}
            result["success"] = False
        elif not await ensure_hot_memory():
            result["errors"].append(ERR_HOT_LAYER_NOT_READY)
            result["hot"] = {"success": False, "error": ERR_HOT_LAYER_NOT_READY}
            result["success"] = False
        else:
            try:
                status_result = await asyncio.to_thread(
                    set_memory_status, [memory_id], STATUS_DELETED
                )
                hot_ok = int(status_result.get("updated") or 0) > 0
                result["hot"] = {"success": hot_ok, **status_result}
                if not hot_ok:
                    result["errors"].append(f"hot forget failed: {memory_id}")
                    result["success"] = False
            except Exception as e:  # noqa: BLE001 - report the real failure
                logger.warning(f"Hot forget failed for {memory_id}: {e}")
                result["hot"] = {"success": False, "error": str(e)}
                result["errors"].append(f"hot forget failed: {e}")
                result["success"] = False
    if layer in ("cold", "all"):
        if not point_id:
            result["errors"].append("point_id is required for cold forget")
            result["cold"] = {"success": False, "error": "point_id is required"}
            result["success"] = False
        elif get_qdrant() is None:
            result["errors"].append("cold layer not initialized")
            result["cold"] = {"success": False, "error": "cold layer not initialized"}
            result["success"] = False
        else:
            try:
                get_qdrant().set_payload(
                    collection_name=COLD_COLLECTION,
                    payload={"archived": True, COLD_STALE_FIELD: True},
                    points=[point_id],
                )
                node = await asyncio.to_thread(
                    memory_store.find_node_by_point_id, point_id
                )
                node_updated = False
                if node is not None:
                    node_updated = await asyncio.to_thread(
                        memory_store.set_status, node["node_id"], STATUS_ARCHIVED
                    )
                    try:
                        await asyncio.to_thread(
                            memory_entities.reconcile_superseded_memories,
                            [node["node_id"]],
                            reason=STATUS_ARCHIVED,
                        )
                    except Exception as e:  # noqa: BLE001 - side index is best effort
                        logger.warning(f"Cold forget reconcile failed: {e}")
                        await asyncio.to_thread(
                            memory_entities.record_pending_reconcile,
                            [node["node_id"]],
                            reason=STATUS_ARCHIVED,
                        )
                result["cold"] = {
                    "success": True,
                    "point_id": point_id,
                    "node_id": node["node_id"] if node else "",
                    "node_updated": node_updated,
                }
            except Exception as e:  # noqa: BLE001 - report the real failure
                logger.warning(f"Cold forget failed for {point_id}: {e}")
                result["cold"] = {"success": False, "error": str(e)}
                result["errors"].append(f"cold forget failed: {e}")
                result["success"] = False
    return [TextContent(type="text", text=dumps(result))]


@_register("set_memory_processed")
async def _handle_set_memory_processed(arguments: dict[str, Any]) -> list[TextContent]:
    if not await ensure_hot_memory():
        return _hot_not_ready_response()
    memory_ids = arguments.get("memory_ids", [])
    bit = int(arguments.get("bit", 0))
    value = int(arguments.get("value", 1))
    if not memory_ids:
        return [TextContent(type="text", text=dumps({"error": ERR_MEMORY_IDS_EMPTY}))]
    if not (0 <= bit <= PROCESSED_MAX_BIT):
        return [
            TextContent(
                type="text",
                text=dumps({"error": err_bit_out_of_range()}),
            )
        ]
    if value not in (0, 1):
        return [
            TextContent(
                type="text",
                text=dumps({"error": ERR_VALUE_INVALID}),
            )
        ]
    results: list[dict[str, Any]] = []
    for mid in memory_ids:
        try:
            ok = await asyncio.to_thread(set_processed_bit, mid, bit, value)
            results.append({"memory_id": mid, "success": ok})
        except Exception as e:
            results.append({"memory_id": mid, "success": False, "error": str(e)})
    return [
        TextContent(
            type="text",
            text=dumps(
                {
                    "results": results,
                    "updated": sum(1 for r in results if r.get("success")),
                    "failed": sum(1 for r in results if not r.get("success")),
                }
            ),
        )
    ]
