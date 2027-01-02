"""Wiki-only fallback arm backed by wiki_search."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Diagnostics,
    DomainBoundaryError,
    RetrievalRequest,
    RetrievalResult,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import (
    bound_scope_id,
    current_principal,
    current_scope_filter,
)
from agent_gateway.core.storage_ports import Capability, PORT_CAPABILITIES
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.retrieval.arms.recall import _ctx, _tuning
from agent_gateway.services.retrieval.text.analyzer import split_terms
from agent_gateway.services.retrieval.text.matching import term_coverage
from agent_gateway.services.retrieval.types import ArmResult, Query, RetrievedItem
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.wiki_tools import wiki_search

logger = logging.getLogger(__name__)


class WikiArm:
    """Retrieve ACTIVE attributed claims under `{notes}/wiki` only."""

    name = "wiki"
    fallback_only = True

    def __init__(
        self,
        min_coverage: float = 0.0,
        min_semantic: float = 0.0,
        context: TenantContext | None = None,
    ) -> None:
        self._min_coverage = min_coverage
        self._min_semantic = min_semantic
        self._context = context

    @staticmethod
    def _scoped_root(context: TenantContext | None) -> Path:
        base = Path(config.notes_dir(_ctx(context))).resolve()
        bound = bound_scope_id(context)
        if bound and base.name != bound:
            candidate = (base / "scopes" / bound).resolve()
            if candidate != base and base in candidate.parents:
                return candidate
        return base

    @staticmethod
    def _scope_for(context: TenantContext | None) -> ScopeRef:
        ctx = _ctx(context)
        return ScopeRef(
            tenant_id=ctx.tenant_id,
            scope_id=bound_scope_id(context) or tenant_public_scope_id(ctx.tenant_id),
        )

    def _validate(
        self, scope: ScopeRef, context: TenantContext | None, trace_id: str
    ) -> Path:
        ctx = _ctx(context)
        if scope.tenant_id != ctx.tenant_id:
            raise DomainBoundaryError(
                "storage.scope",
                "scope_invalid: tenant mismatch",
                reason_code="scope_invalid",
                trace_id=trace_id,
                request_id="req-wiki",
            )
        bound = bound_scope_id(context)
        if bound and scope.scope_id != bound:
            raise DomainBoundaryError(
                "storage.scope",
                "scope_invalid: scope mismatch",
                reason_code="scope_invalid",
                trace_id=trace_id,
                request_id="req-wiki",
            )
        root = self._scoped_root(context)
        getter: Any = getattr(wiki_layout, "notes_dir")
        configured = Path(str(getter(context))).resolve()
        if configured != root and configured / "wiki" != root / "wiki":
            raise DomainBoundaryError(
                "storage.scope",
                "scope_invalid: wiki root mismatch",
                reason_code="scope_invalid",
                trace_id=trace_id,
                request_id="req-wiki",
            )
        PORT_CAPABILITIES["DocumentStore"].require(
            Capability.FULLTEXT, trace_id, "req-wiki"
        )
        return root

    def search(
        self,
        request: RetrievalRequest,
        context: TenantContext | None = None,
    ) -> list[RetrievalResult]:
        ctx = context if context is not None else self._context
        trace_id = request.diagnostics.trace_id
        self._validate(request.scope, ctx, trace_id)
        return wiki_search(
            request.text,
            scope=request.scope,
            context=ctx,
            limit=max(1, len(request.terms) + 2),
            trace_id=trace_id,
        )

    def retrieve(
        self, query: Query, limit: int, filters: dict[str, Any] | None = None
    ) -> ArmResult:
        ctx = self._context
        stats = {"scanned": 0, "coverage_rejected": 0, "wiki_hits": 0}
        try:
            root = self._scoped_root(ctx)
            scope = self._scope_for(ctx)
            wiki_root = root / "wiki"
            if not wiki_root.is_dir():
                return ArmResult(name=self.name, items=[], stats=stats)
            diag = Diagnostics(trace_id=new_trace_id(), request_id="req-wiki")
            principal = current_principal()
            scope_filter = current_scope_filter()
            if principal is None or scope_filter is None:
                principal = Principal(
                    tenant_id=scope.tenant_id,
                    user_id=scope.user_id,
                    readable_scope_ids=(scope.scope_id,),
                )
                scope_filter = ScopeFilter(
                    tenant_id=scope.tenant_id,
                    readable_scope_ids=(scope.scope_id,),
                    active_scope_id=scope.scope_id,
                )
            access = AccessPolicy(
                principal=principal,
                scope_filter=scope_filter,
                mode="personal",
                diagnostics=diag,
            )
            hits = [
                hit
                for hit in wiki_search(
                    query.root_text or query.text,
                    scope=scope,
                    context=ctx,
                    limit=max(1, limit),
                    access=access,
                    mode="authorized",
                )
                if hit.items
            ]
            stats["wiki_hits"] = len(hits)
            needles = split_terms(query.root_text or query.text)
            default_heat = _tuning(ctx).default_heat_score
            items: list[RetrievedItem] = []
            for hit in hits:
                record = hit.items[0]
                if (
                    self._min_coverage > 0
                    and term_coverage(record.content, needles) < self._min_coverage
                ):
                    stats["coverage_rejected"] += 1
                    continue
                rel = str(record.dimensions.get("path") or "")
                try:
                    target = wiki_layout.require_inside(wiki_root, wiki_root / rel)
                except Exception:
                    stats["coverage_rejected"] += 1
                    continue
                rel_from_root = target.relative_to(root).as_posix()
                raw_score = record.dimensions.get("score")
                score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
                items.append(
                    RetrievedItem(
                        id=f"notes:{rel_from_root}",
                        kind="note",
                        score=0.5 + 0.1 * score,
                        score_kind="lexical",
                        content=record.content,
                        layer="notes",
                        locator={"file": rel_from_root},
                        extra={
                            "source_file": rel_from_root,
                            "type": "notes",
                            "heat_score": default_heat,
                        },
                    )
                )
        except Exception as exc:  # noqa: BLE001 - one arm must not kill the call
            logger.warning(f"Wiki search failed: {exc}")
            return ArmResult(name=self.name, items=[], error=str(exc), stats=stats)
        return ArmResult(
            name=self.name, items=items, stats={**stats, "kept": len(items)}
        )
