"""Single retrieval pipeline: plan, retrieve, fuse, gate, expand, trace."""

from __future__ import annotations

import contextvars
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from agent_gateway.core.config_defaults import RETRIEVAL_DEFAULTS
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.scope import bind_scope_filter, current_scope_filter
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.retrieval import trace as trace_mod
from agent_gateway.services.retrieval import tuning
from agent_gateway.services.retrieval.fusion.score import RRFFusion
from agent_gateway.services.retrieval.text.analyzer import detect_language, split_terms
from agent_gateway.services.retrieval.types import (
    ArmResult,
    Query,
    RetrievedItem,
)

logger = setup_logging("server")

#: Passes and arms are independent reads; separate pools keep nested waits safe.
_PASS_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="retrieval-pass")
_ARM_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="retrieval-arm")


def _submit(
    pool: ThreadPoolExecutor,
    func: Callable[..., Any],
    *args: Any,
) -> Future[Any]:
    copied = contextvars.copy_context()
    return pool.submit(copied.run, func, *args)


Expander = Callable[
    [Query, list[RetrievedItem], dict[str, Any] | None], list[RetrievedItem]
]
Reranker = Callable[[Query, list[RetrievedItem]], list[RetrievedItem]]

#: Candidate order is provenance first: a near miss is a stronger entry point
#: than a row the caller's own filter excluded.
CANDIDATE_PRIORITY = {"below_floor": 0, "filter_miss": 1}


def _rerank_rescue_stopwords(
    context: TenantContext | None = None,
) -> frozenset[str]:
    return frozenset(
        tuning.list_value(
            "pipeline.rerankRescue.stopwords", _DEFAULT_STOPWORDS, context=context
        )
    )


_DEFAULT_STOPWORDS = list(RETRIEVAL_DEFAULTS["pipeline.rerankRescue.stopwords"])


def _term_coverage(content: str, needles: list[str]) -> float:
    """ASCII terms match whole words; CJK terms match as substrings."""
    if not needles:
        return 0.0
    lowered = content.lower()
    hits = 0
    for needle in needles:
        if needle.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", lowered):
                hits += 1
        elif needle in lowered:
            hits += 1
    return hits / len(needles)


@dataclass
class Stage:
    """One tier of a plan.

    Tiers run in order until the caller's `limit` is filled, so the depth walked
    per call is the request itself rather than a tuned constant. `only_if_empty`
    keeps a tier as a last resort: it is skipped as soon as anything was found
    above, regardless of how short of `limit` that was.
    """

    name: str
    arms: list[Any] = field(default_factory=list)
    only_if_empty: bool = False

    def __bool__(self) -> bool:
        return bool(self.arms)


def _normalize_text(value: str) -> str:
    """Collapse whitespace and case so a duplicate pass is not embedded twice."""
    return " ".join(value.split()).lower()


class Pipeline:
    """Composable retrieval profile: stages in, ranked items out."""

    def __init__(
        self,
        name: str,
        arms: list[Any],
        fusion: Any,
        gate: Any,
        expander: Expander | None = None,
        stages: list[Stage] | None = None,
        reranker: Reranker | None = None,
        semantic_fusion: Any = None,
        layered: bool = False,
        context: TenantContext | None = None,
        scope_filter: Any = None,
    ):
        self.name = name
        self._context = context
        self.scope_filter = scope_filter
        self.arms = arms
        self.fusion = fusion
        self.gate = gate
        self.expander = expander
        self.reranker = reranker
        #: Recall splits confirmed hits from entry candidates; other profiles
        #: keep the legacy padding contract their callers already consume.
        self.layered = layered
        self.stages = stages if stages is not None else self._compile(arms)
        #: Merges the keyword pass with the semantic pass; only used when the
        #: caller supplied both query forms.
        self.semantic_fusion = semantic_fusion or RRFFusion()

    def _compile(self, arms: list[Any]) -> list[Stage]:
        """Split arms into a primary tier plus a last-resort tier when marked."""
        primary = [a for a in arms if not getattr(a, "fallback_only", False)]
        fallback = [a for a in arms if getattr(a, "fallback_only", False)]
        stages = [Stage(name="primary", arms=primary)]
        if fallback:
            stages.append(Stage(name="fallback", arms=fallback, only_if_empty=True))
        return stages

    def _run_arm(
        self,
        arm: Any,
        query: Query,
        arm_limit: int,
        filters: dict[str, Any] | None,
        scope_filter: Any = None,
    ) -> ArmResult:
        started = time.perf_counter()
        try:
            with bind_scope_filter(scope_filter):
                partial = arm.retrieve(query, arm_limit, filters)
        except Exception as e:  # noqa: BLE001 - one arm must not kill the call
            return ArmResult(
                name=arm.name,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                error=f"{type(e).__name__}: {e}",
            )
        # Truncation happens in fusion: arms keep their own over-fetch window.
        return ArmResult(
            name=arm.name,
            items=sorted(partial.items, key=lambda i: i.score, reverse=True),
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            error=partial.error,
            stats=partial.stats,
            weak_items=partial.weak_items,
        )

    def _retrieve(
        self,
        query: Query,
        limit: int,
        filters: dict[str, Any] | None,
        scope_filter: Any = None,
    ) -> list[ArmResult]:
        """Walk the tiers until `limit` distinct items are held or tiers run out."""
        # Over-fetch covers the per-arm default, but a caller asking for more
        # must reach the arm or fusion can never fill that limit. A constraint
        # narrows after retrieval, so the window widens to keep matches reachable.
        factor = 4 if query.filters else 1
        arm_limit = (
            max(
                tuning.int_value("pipeline.perArmLimit", 10, context=self._context),
                limit,
            )
            * factor
        )
        collected: list[ArmResult] = []
        seen: set[str] = set()
        for stage in self.stages:
            if stage.only_if_empty and seen:
                break
            if len(stage.arms) <= 1:
                results = [
                    self._run_arm(arm, query, arm_limit, filters, scope_filter)
                    for arm in stage.arms
                ]
            else:
                pending = [
                    _submit(
                        _ARM_POOL,
                        self._run_arm,
                        arm,
                        query,
                        arm_limit,
                        filters,
                        scope_filter,
                    )
                    for arm in stage.arms
                ]
                results = [future.result() for future in pending]
            collected.extend(results)
            for result in results:
                seen.update(row.id for row in result.items)
            if len(seen) >= limit:
                break
        return collected

    def _query_variants(self, query: Query) -> list[tuple[str, Query]]:
        """Keyword pass, semantic pass, then one pass per specific term."""
        variants = [("primary", query)]
        semantic = query.semantic_text.strip()
        if semantic and _normalize_text(semantic) != _normalize_text(query.text):
            variants.append(
                (
                    "semantic",
                    Query(
                        text=semantic,
                        language=detect_language(semantic),
                        root_text=query.root_text or query.text,
                        filters=query.filters,
                        boost=query.boost,
                        expose=query.expose,
                    ),
                )
            )
        return variants

    def _term_variants(self, query: Query) -> list[tuple[str, Query]]:
        """One pass per specific term, added only when the base passes are short."""
        seen = {q.text.strip() for _, q in self._query_variants(query)}
        terms = sorted(
            {t.strip() for t in query.terms if len(t.strip()) >= 2},
            key=lambda t: (-len(t), t),
        )
        variants: list[tuple[str, Query]] = []
        for term in terms:
            if term in seen:
                continue
            seen.add(term)
            variants.append(
                (
                    f"term{len(variants) + 1}",
                    Query(
                        text=term,
                        language=detect_language(term),
                        root_text=query.root_text or query.text,
                        filters=query.filters,
                        boost=query.boost,
                        expose=query.expose,
                    ),
                )
            )
            if len(variants) >= tuning.int_value(
                "pipeline.termVariants", 3, context=self._context
            ):
                break
        return variants

    def run(
        self,
        text: str,
        limit: int = 5,
        filters: dict[str, Any] | None = None,
        tool: str = "",
        scope_filter: Any = None,
    ) -> dict[str, Any]:
        """Convenience entry for callers with only a string."""
        query = Query(text=text, language=detect_language(text), root_text=text)
        return self.run_query(query, limit, filters, tool, scope_filter=scope_filter)

    def run_query(
        self,
        query: Query,
        limit: int = 5,
        filters: dict[str, Any] | None = None,
        tool: str = "",
        scope_filter: Any = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        latency: dict[str, float] = {}
        resolved_scope = scope_filter or self.scope_filter or current_scope_filter()
        if not query.language or query.language == "unknown":
            query = Query(
                text=query.text,
                language=detect_language(query.text),
                root_text=query.root_text or query.text,
                semantic_text=query.semantic_text,
                filters=query.filters,
                boost=query.boost,
                expose=query.expose,
            )

        retrieve_started = time.perf_counter()
        passes: list[tuple[str, list[ArmResult]]] = []
        variants = self._query_variants(query)
        if len(variants) <= 1:
            for label, variant in variants:
                passes.append(
                    (label, self._retrieve(variant, limit, filters, resolved_scope))
                )
        else:
            pending = [
                (
                    label,
                    _submit(
                        _PASS_POOL,
                        self._retrieve,
                        variant,
                        limit,
                        filters,
                        resolved_scope,
                    ),
                )
                for label, variant in variants
            ]
            passes = [(label, future.result()) for label, future in pending]
        # Each extra pass costs an embedding round trip, so terms only run when
        # the base passes leave the result short.
        seen_ids = {item.id for _, arms in passes for arm in arms for item in arm.items}
        if len(seen_ids) < limit:
            term_variants = self._term_variants(query)
            if len(term_variants) <= 1:
                for label, variant in term_variants:
                    passes.append(
                        (
                            label,
                            self._retrieve(variant, limit, filters, resolved_scope),
                        )
                    )
            else:
                pending = [
                    (
                        label,
                        _submit(
                            _PASS_POOL,
                            self._retrieve,
                            variant,
                            limit,
                            filters,
                            resolved_scope,
                        ),
                    )
                    for label, variant in term_variants
                ]
                passes.extend((label, future.result()) for label, future in pending)
        latency["retrieve"] = round((time.perf_counter() - retrieve_started) * 1000, 2)

        # Narrowing runs before fusion truncates, or a matching row ranked below
        # the fused cut would be dropped without ever being checked.
        retrieved = sum(len(arm.items) for _, arms in passes for arm in arms)
        narrowed: list[tuple[str, list[ArmResult]]] = []
        fallback: list[RetrievedItem] = []
        weak_pool: list[RetrievedItem] = []
        for label, arms in passes:
            kept: list[ArmResult] = []
            for arm in arms:
                result, rejected = self._filtered_arm(arm, query)
                kept.append(result)
                fallback.extend(rejected)
                weak_pool.extend(self._narrow(query, arm.weak_items))
            narrowed.append((label, kept))
        passes = narrowed
        filtered = retrieved - sum(len(arm.items) for _, arms in passes for arm in arms)

        fuse_started = time.perf_counter()
        if len(passes) == 1:
            items = self.fusion.fuse(passes[0][1], limit * 2)
        else:
            # Ranks from two query forms are not on one scale, so only their
            # order is merged.
            pass_arms = [
                ArmResult(name=label, items=self.fusion.fuse(arms, limit * 2))
                for label, arms in passes
            ]
            items = self.semantic_fusion.fuse(pass_arms, limit * 2)
        latency["fuse"] = round((time.perf_counter() - fuse_started) * 1000, 2)

        items = self._narrow(query, items)
        strict = items[:limit]
        strict_ids = {item.id for item in strict}
        merged = list(strict)
        candidates: list[RetrievedItem] = []
        if self.layered:
            for item in self._weak_candidates(weak_pool, limit * 2, strict_ids):
                candidates.append(
                    replace(
                        item, extra=self._candidate_extra(item.extra, "below_floor")
                    )
                )
            for item in self._fallback_candidates(
                query, fallback, limit * 2, strict_ids
            ):
                candidates.append(
                    replace(
                        item, extra=self._candidate_extra(item.extra, "filter_miss")
                    )
                )
        else:
            if len(strict) < limit:
                merged.extend(
                    self._weak_candidates(weak_pool, limit - len(merged), strict_ids)
                )
            if len(merged) < limit:
                merged.extend(
                    self._fallback_candidates(
                        query, fallback, limit - len(merged), strict_ids
                    )
                )
        reranked = False
        rejected_ids: set[str] = set()
        promoted_ids: set[str] = set()
        rerank_input = list(merged)
        reranked_near_ids: set[str] = set()
        if self.layered and self.reranker is not None:
            # Near misses fill the slots strict rows leave open; the best `limit`
            # of them take the same cross-encoder verdict as a strict row.
            near = [
                item
                for item in candidates
                if item.extra.get("candidate_reason") == "below_floor"
            ]
            for item in near[:limit]:
                rerank_input.append(item)
                reranked_near_ids.add(item.id)
        if self.reranker is not None and rerank_input:
            rerank_started = time.perf_counter()
            try:
                if self._context is not None:
                    with bind_tenant_context(self._context):
                        ranked = self.reranker(query, rerank_input)
                else:
                    ranked = self.reranker(query, rerank_input)
            except Exception as e:  # noqa: BLE001 - reranking must not kill the call
                logger.warning(f"[pipeline:{self.name}] rerank failed: {e!r}")
            else:
                reranked = True
                if self.layered:
                    ranked_ids = {item.id for item in ranked}
                    text = query.root_text or query.text
                    stopwords = _rerank_rescue_stopwords(self._context)
                    needles = [
                        term for term in split_terms(text) if term not in stopwords
                    ]
                    need = (
                        1.0 if len(needles) <= 2 else (len(needles) - 1) / len(needles)
                    )
                    rescue_enabled = tuning.bool_value(
                        "pipeline.rerankRescue.enabled",
                        True,
                        context=self._context,
                    )
                    rescue_max_tokens = tuning.int_value(
                        "pipeline.rerankRescue.maxTokens",
                        3,
                        context=self._context,
                    )
                    rescued: list[RetrievedItem] = []
                    for item in merged:
                        if item.id in ranked_ids:
                            continue
                        if rescue_enabled and (
                            item.extra.get("lexical_match")
                            or (
                                len(text.split()) <= rescue_max_tokens
                                and _term_coverage(item.content, needles) >= need
                            )
                        ):
                            rescued.append(
                                replace(
                                    item,
                                    extra={**item.extra, "rerank_rescued": True},
                                )
                            )
                        else:
                            rejected_ids.add(item.id)
                    head = [
                        *self._prefer(
                            query,
                            [item for item in ranked if item.id in strict_ids],
                        ),
                        *rescued,
                    ]
                    room = max(0, limit - len(head))
                    near_misses = [item for item in ranked if item.id not in strict_ids]
                    promoted = [
                        replace(item, extra=self._promoted_extra(item.extra))
                        for item in near_misses[:room]
                    ]
                    promoted_ids = {item.id for item in promoted}
                    # Rows the reranker declined are not entry points. A near miss
                    # that wins a positive score but no free slot stays a candidate
                    # instead of disappearing from the payload.
                    accepted_ids = {item.id for item in near_misses}
                    candidates = [
                        item
                        for item in candidates
                        if item.id not in promoted_ids
                        and (
                            item.id not in reranked_near_ids or item.id in accepted_ids
                        )
                    ]
                    held = {item.id for item in candidates}
                    candidates.extend(
                        item for item in near_misses[room:] if item.id not in held
                    )
                    merged = [*head, *promoted]
                else:
                    reranked_ids = {item.id for item in ranked}
                    dropped = [item for item in merged if item.id not in reranked_ids]
                    merged = [
                        *[item for item in ranked if item.id in strict_ids],
                        *[item for item in ranked if item.id not in strict_ids],
                    ]
                    trusted_dropped = [
                        item
                        for item in dropped
                        if item.id in strict_ids or item.extra.get("filter_fallback")
                    ]
                    if len(merged) < limit and trusted_dropped:
                        merged.extend(
                            replace(item, extra={**item.extra, "rerank_fallback": True})
                            for item in trusted_dropped[: limit - len(merged)]
                        )
            latency["rerank"] = round((time.perf_counter() - rerank_started) * 1000, 2)

        if self.layered:
            if not reranked:
                merged = self._prefer(query, merged)
            expander_input = merged[:limit]
            top = merged[:limit]
        else:
            items = [
                *self._prefer(
                    query, [item for item in merged if item.id in strict_ids]
                ),
                *self._prefer(
                    query, [item for item in merged if item.id not in strict_ids]
                ),
            ]
            expander_input = items[:limit]
            top = items[:limit]

        expand_started = time.perf_counter()
        if self.expander:
            with bind_scope_filter(resolved_scope):
                related = self.expander(query, expander_input, filters)
        else:
            related = []
        latency["expand"] = round((time.perf_counter() - expand_started) * 1000, 2)
        related = self._narrow(query, related)

        gate_started = time.perf_counter()
        verdict = self.gate.judge(query, top, related)
        latency["gate"] = round((time.perf_counter() - gate_started) * 1000, 2)
        order_started = time.perf_counter()
        if self.layered:
            top_ids = {item.id for item in top}
            seen: set[str] = set()
            ordered: list[RetrievedItem] = []
            for item in sorted(
                candidates,
                key=lambda i: (
                    CANDIDATE_PRIORITY.get(
                        str(i.extra.get("candidate_reason") or ""), 3
                    ),
                    -float(i.score),
                ),
            ):
                if item.id in top_ids or item.id in seen:
                    continue
                seen.add(item.id)
                ordered.append(item)
            candidates = ordered[: limit * 2]
            if top:
                rescued_any = any(item.extra.get("rerank_rescued") for item in top)
                promoted_any = any(item.extra.get("promoted_candidate") for item in top)
                status = (
                    "ok"
                    if verdict.status == "ok" and not rescued_any and not promoted_any
                    else "weak_match"
                )
            elif related:
                status = "weak_match"
            elif candidates:
                status = "candidates_only"
            else:
                status = "empty"
            # Layered fallback rows live in candidates, so results never carry
            # these flags; promoted_count explains a weak match instead.
            fallback_count = 0
            floor_fallback_count = 0
            rerank_fallback_count = 0
        else:
            fallback_count = sum(1 for item in top if item.extra.get("filter_fallback"))
            floor_fallback_count = sum(
                1 for item in top if item.extra.get("floor_fallback")
            )
            rerank_fallback_count = sum(
                1 for item in top if item.extra.get("rerank_fallback")
            )
            padded = fallback_count + floor_fallback_count + rerank_fallback_count
            if top and padded >= len(top) and verdict.status == "ok":
                if rerank_fallback_count:
                    reason = "rerank_fallback_only"
                elif floor_fallback_count:
                    reason = "floor_fallback_only"
                else:
                    reason = "filter_fallback_only"
                verdict = replace(verdict, status="weak_match", reason=reason)
            status = verdict.status

        related = related[:limit]
        errors = [
            {"pass": label, "arm": arm.name, "error": arm.error}
            for label, arms in passes
            for arm in arms
            if arm.error
        ]
        latency["order"] = round((time.perf_counter() - order_started) * 1000, 2)
        latency["total"] = round((time.perf_counter() - started) * 1000, 2)

        trace_payload = self._trace_payload(
            query,
            passes,
            verdict,
            top,
            related,
            latency,
            tool,
            filtered,
            fallback_count,
            floor_fallback_count,
            rerank_fallback_count,
        )
        if resolved_scope is not None:
            trace_payload["scope_id"] = getattr(resolved_scope, "active_scope_id", "")
            trace_payload["scope_mode"] = getattr(resolved_scope, "mode", "")
        if self.layered:
            trace_payload["status"] = status
            trace_payload["candidate_count"] = len(candidates)
            trace_payload["candidate_ids"] = [item.id for item in candidates]
            trace_payload["rerank_rescued_count"] = sum(
                1 for item in top if item.extra.get("rerank_rescued")
            )
            trace_payload["rerank_rejected_count"] = len(rejected_ids)
            trace_payload["rerank_rejected_ids"] = sorted(rejected_ids)
            # promoted_count is a row count. promoted_lead separates "a slot was
            # filled" from "the first hit is a fill-in", which the per-call ratio
            # cannot tell apart.
            trace_payload["promoted_count"] = len(promoted_ids)
            trace_payload["promoted_ids"] = sorted(promoted_ids)
            trace_payload["promoted_lead"] = bool(top) and top[0].id in promoted_ids
        trace_mod.record(trace_payload)

        payload: dict[str, Any] = {
            "status": status,
            "results": [item.to_result(query.expose) for item in top],
            "related": [item.to_result(query.expose) for item in related],
            "count": len(top),
            "related_count": len(related),
            # Rows a caller's constraint removed; a miss and a filtered-out
            # match look identical otherwise.
            "filtered": filtered,
            "fallback_count": fallback_count,
            "floor_fallback_count": floor_fallback_count,
            "rerank_fallback_count": rerank_fallback_count,
            # Arm failures are otherwise indistinguishable from a real miss.
            "errors": errors,
            "trace_id": trace_payload["trace_id"],
        }
        if resolved_scope is not None:
            payload["scope_id"] = getattr(resolved_scope, "active_scope_id", "")
            payload["scope_mode"] = getattr(resolved_scope, "mode", "")
        if self.layered:
            payload["candidates"] = [
                {
                    **item.to_result(query.expose),
                    "reason": str(item.extra.get("candidate_reason") or ""),
                }
                for item in candidates
            ]
            payload["promoted_count"] = sum(
                1 for item in top if item.extra.get("promoted_candidate")
            )
            payload["promoted_lead"] = bool(top) and bool(
                top[0].extra.get("promoted_candidate")
            )
            payload["rerank_rescued_count"] = sum(
                1 for item in top if item.extra.get("rerank_rescued")
            )
            payload["rerank_rejected_count"] = len(rejected_ids)
        return payload

    @staticmethod
    def _candidate_extra(extra: dict[str, Any], reason: str) -> dict[str, Any]:
        """Mark a candidate with one reason; legacy padding flags do not travel."""
        cleaned = {
            key: value
            for key, value in extra.items()
            if key not in ("floor_fallback", "filter_fallback", "rerank_fallback")
        }
        cleaned["candidate_reason"] = reason
        return cleaned

    @staticmethod
    def _promoted_extra(extra: dict[str, Any]) -> dict[str, Any]:
        """A promoted near miss drops its candidate flags and records its origin."""
        origin = str(extra.get("candidate_reason") or "")
        kept = {
            key: value
            for key, value in extra.items()
            if key not in ("candidate_reason", "floor_fallback")
        }
        kept["promoted_candidate"] = origin
        return kept

    @staticmethod
    def _allowed(value: Any) -> set[str]:
        if isinstance(value, (set, frozenset, list, tuple)):
            return {str(item) for item in value if str(item)}
        text = str(value or "")
        return {text} if text else set()

    def _filtered_arm(
        self, result: ArmResult, query: Query
    ) -> tuple[ArmResult, list[RetrievedItem]]:
        """Split one arm into kept rows and rows the constraint excluded."""
        items = self._narrow(query, result.items)
        if len(items) == len(result.items):
            return result, []
        kept_ids = {item.id for item in items}
        return (
            ArmResult(
                name=result.name,
                items=items,
                elapsed_ms=result.elapsed_ms,
                error=result.error,
                stats=result.stats,
                weak_items=result.weak_items,
            ),
            [item for item in result.items if item.id not in kept_ids],
        )

    @staticmethod
    def _weak_candidates(
        pool: list[RetrievedItem], remaining: int, exclude: set[str]
    ) -> list[RetrievedItem]:
        """Floor misses that passed every other filter, offered to fill a gap."""
        if remaining <= 0 or not pool:
            return []
        best: dict[str, RetrievedItem] = {}
        for item in pool:
            if item.id in exclude:
                continue
            current = best.get(item.id)
            if current is None or item.score > current.score:
                best[item.id] = item
        ordered = sorted(best.values(), key=lambda i: float(i.score), reverse=True)
        return [
            replace(item, extra={**item.extra, "floor_fallback": True})
            for item in ordered[:remaining]
        ]

    def _fallback_candidates(
        self,
        query: Query,
        fallback: list[RetrievedItem],
        remaining: int,
        exclude: set[str],
    ) -> list[RetrievedItem]:
        """Rows a constraint excluded, offered to fill a short strict result."""
        if remaining <= 0 or not fallback:
            return []
        pool: dict[str, RetrievedItem] = {}
        for item in fallback:
            if item.id in exclude:
                continue
            current = pool.get(item.id)
            if current is None or item.score > current.score:
                pool[item.id] = item
        rank_key = getattr(self.fusion, "rank_key", None)
        if rank_key is None:
            ordered = sorted(pool.values(), key=lambda i: float(i.score), reverse=True)
        else:
            ordered = sorted(pool.values(), key=rank_key, reverse=True)
        out: list[RetrievedItem] = []
        for item in ordered[:remaining]:
            misses = [
                key
                for key, values in query.filters.items()
                if str(item.extra.get(key) or "") not in self._allowed(values)
            ]
            out.append(replace(item, extra={**item.extra, "filter_fallback": misses}))
        return out

    def _narrow(self, query: Query, items: list[RetrievedItem]) -> list[RetrievedItem]:
        """Drop rows a caller's exact-value constraint rules out."""
        if not query.filters:
            return items
        wanted = {key: self._allowed(value) for key, value in query.filters.items()}
        return [
            item
            for item in items
            if all(
                str(item.extra.get(key) or "") in values
                for key, values in wanted.items()
            )
        ]

    def _prefer(self, query: Query, items: list[RetrievedItem]) -> list[RetrievedItem]:
        """Reorder rows a caller's preferred values point at; scores stay intact."""
        if not query.boost or not tuning.bool_value(
            "pipeline.boost.enabled", True, context=self._context
        ):
            return items
        wanted = {key: self._allowed(value) for key, value in query.boost.items()}
        step = tuning.float_value("pipeline.boost.step", 0.10, context=self._context)
        max_fields = tuning.int_value(
            "pipeline.boost.maxFields", 3, context=self._context
        )
        # Re-sorting must keep the order fusion established, so reuse its rank
        # key; a plain score sort would discard recency/access/quality weights.
        rank_key = getattr(self.fusion, "rank_key", None)

        def lift(item: RetrievedItem) -> float:
            hits = sum(
                1
                for key, values in wanted.items()
                if str(item.extra.get(key) or "") in values
            )
            base = rank_key(item) if rank_key else float(item.score)
            return float(base) * (1 + step * min(hits, max_fields))

        return sorted(items, key=lambda item: -lift(item))

    def _trace_payload(
        self,
        query: Query,
        passes: list[tuple[str, list[ArmResult]]],
        verdict: Any,
        top: list[RetrievedItem],
        related: list[RetrievedItem],
        latency: dict[str, float],
        tool: str,
        filtered: int = 0,
        fallback_count: int = 0,
        floor_fallback_count: int = 0,
        rerank_fallback_count: int = 0,
    ) -> dict[str, Any]:
        lead = top[0] if top else None
        return {
            "trace_id": trace_mod.current_or_new(),
            "tool": tool or self.name,
            "profile": self.name,
            "query": query.text,
            "semantic_query": query.semantic_text,
            "query_lang": query.language,
            "passes": [
                {
                    "name": label,
                    "arms": [
                        {
                            "name": arm.name,
                            "elapsed_ms": arm.elapsed_ms,
                            "error": arm.error,
                            "stats": arm.stats,
                            "hits": [
                                {
                                    "id": i.id,
                                    "score": float(i.score),
                                    "score_kind": i.score_kind,
                                }
                                for i in arm.items
                            ],
                        }
                        for arm in arms
                    ],
                }
                for label, arms in passes
            ],
            # What the caller actually received, with locators. Adoption analysis
            # needs these fingerprints to check later references; hits include
            # candidates that were fused away or cut by the limit.
            "returned": [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "layer": item.layer,
                    "score": float(item.score),
                    "score_kind": item.score_kind,
                    "locator": item.locator,
                    "filter_fallback": item.extra.get("filter_fallback") or [],
                }
                for item in top
            ],
            # The lead hit is what the caller is most likely to adopt; keeping it
            # separate makes "was the top result the right one" answerable later
            # without re-deriving the order.
            "lead": (
                {
                    "id": lead.id,
                    "layer": lead.layer,
                    "score": float(lead.score),
                    "score_kind": lead.score_kind,
                }
                if lead is not None
                else None
            ),
            "fusion": self.semantic_fusion.name
            if len(passes) > 1
            else self.fusion.name,
            "reranked": self.reranker is not None,
            "gate": {"verdict": verdict.status, "reason": verdict.reason},
            "status": verdict.status,
            "count": len(top),
            "related_count": len(related),
            "related": [
                {
                    "id": item.id,
                    "layer": item.layer,
                    "score": float(item.score),
                    "locator": item.locator,
                }
                for item in related
            ],
            # Rows a caller's constraint removed and how many came back.
            "filtered": filtered,
            "fallback_count": fallback_count,
            "floor_fallback_count": floor_fallback_count,
            "rerank_fallback_count": rerank_fallback_count,
            "latency_ms": latency,
        }
