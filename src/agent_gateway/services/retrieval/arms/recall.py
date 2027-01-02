"""Recall arms: hot memory, cold summaries, and notes keyword fallback."""

from __future__ import annotations

import contextvars
import os
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import numpy as np
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_lifecycle import (
    OWNER_AGENT_FIELD,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_FIELD,
    STATUS_SUPERSEDED,
    VISIBILITY_FIELD,
    visible_to,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import (
    bind_scope_filter,
    bound_scope_id,
    current_principal,
    current_scope_filter,
    legacy_unscoped_visible,
    metadata_visible,
    node_visible,
    scope_filter_for_context,
)
from agent_gateway.core.storage_ports import Capability, PORT_CAPABILITIES
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Diagnostics,
    DomainBoundaryError,
    MemoryRecord,
    RetrievalRequest,
    RetrievalResult,
)
from agent_gateway.core.types import BoundaryError
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.wiki_tools import wiki_search
from agent_gateway.services.memory.dimensions import GROUPING_DIMENSIONS, language_of
from agent_gateway.core.settings import (
    COLD_STALE_FIELD,
    EPISODE_FIELD,
    MemoryTuning,
    NotesSettings,
    StorageLayout,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core import embedder as server_embed, runtime_state as server_state
from agent_gateway.core import trace_context
from agent_gateway.services.memory import graph as memory_graph
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.retrieval import tuning
from agent_gateway.services.retrieval.gate.thresholds import floors_for
from agent_gateway.services.retrieval.text.analyzer import split_terms
from agent_gateway.services.retrieval.text.matching import (
    notes_coverage,
    notes_snippet,
)
from agent_gateway.services.retrieval.types import ArmResult, Query, RetrievedItem

logger = setup_logging("server")


def _ctx(context: TenantContext | None) -> TenantContext:
    return context if context is not None else TenantContext.default_local()


def _tuning(context: TenantContext | None) -> MemoryTuning:
    return MemoryTuning.from_config(_ctx(context))


def _layout(context: TenantContext | None) -> StorageLayout:
    return StorageLayout.from_config(_ctx(context))


def _notes(context: TenantContext | None) -> NotesSettings:
    return NotesSettings.from_config(_ctx(context))


def _user_id(context: TenantContext | None) -> str:
    return _ctx(context).user_id


def _hot_memory() -> Any:
    getter: Callable[[], Any] = server_state.get_hot_memory
    return getter()


def _qdrant_client() -> Any:
    getter: Callable[[], Any] = server_state.get_qdrant
    return getter()


def _scope_filter(
    context: TenantContext | None, explicit: ScopeFilter | None = None
) -> ScopeFilter:
    return explicit or current_scope_filter() or scope_filter_for_context(_ctx(context))


def _payload_scope_visible(
    payload: dict[str, Any], scope_filter: ScopeFilter, context: TenantContext | None
) -> bool:
    nested = payload.get("metadata")
    source = (
        {**nested, **{k: v for k, v in payload.items() if k != "metadata"}}
        if isinstance(nested, dict)
        else payload
    )
    scope_id = str(
        source.get("scope_id")
        or source.get("owner_scope_id")
        or source.get("visibility_scope_id")
        or ""
    )
    if scope_id:
        return metadata_visible(source, scope_filter)
    owner_user = str(source.get("user_id") or source.get("owner_user_id") or "")
    if owner_user:
        return owner_user == _ctx(context).user_id
    return legacy_unscoped_visible()


def _canonical_cold_ids(
    point_ids: list[str],
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
) -> dict[str, str]:
    """Map Qdrant point ids to canonical cold node ids, falling back to the input."""
    if not point_ids:
        return {}
    try:
        resolved = memory_store.find_nodes_by_point_ids(
            point_ids,
            db_path=os.path.join(_ctx(context).root, "memory_graph.sqlite"),
            scope_filter=_scope_filter(context, scope_filter),
        )
    except Exception as e:  # noqa: BLE001 - id resolution must not drop hits
        logger.warning(f"Cold id resolution failed: {e}")
        return {}
    return {
        point_id: str(node.get("node_id") or point_id)
        for point_id, node in resolved.items()
    }


#: Decision fields only; timestamps, heat and access counters live in the trace.
_HOT_RESULT_KEYS = ("id", "layer", "content", "score")
_HOT_META_KEYS = ("confidence", STATUS_FIELD)


#: A floor miss this close to the floor is kept as a marked weak candidate
#: instead of disappearing; the pipeline only uses it to fill a short result.
def floor_fallback_enabled(context: TenantContext | None = None) -> bool:
    raw = os.environ.get("RECALL_FLOOR_FALLBACK")
    if raw is not None:
        return raw != "0"
    return tuning.bool_value("recall.floorFallback.enabled", True, context=context)


def floor_fallback_ratio(context: TenantContext | None = None) -> float:
    raw = os.environ.get("RECALL_FLOOR_FALLBACK_RATIO")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return tuning.float_value("recall.floorFallbackRatio", 0.9, context=context)


def memory_status(meta: dict[str, Any] | None) -> str:
    """Lifecycle status; legacy entries without the field count as active."""
    return str((meta or {}).get(STATUS_FIELD) or STATUS_ACTIVE)


def row_dimensions(source: dict[str, Any], content: str = "") -> dict[str, str]:
    """Dimension values from a payload or node; language is derived when absent.

    Legacy rows predate the field, so language — the one dimension the write
    path may compute — is filled here as well instead of leaving the row
    unfilterable.
    """
    # mem0 promotes some metadata keys (role, user_id, ...) to the row root and
    # removes them from `metadata`, so both levels must be read.
    meta = source.get("metadata")
    layers = (meta, source) if isinstance(meta, dict) else (source,)
    out: dict[str, str] = {}
    for values in layers:
        for key in GROUPING_DIMENSIONS:
            value = str(values.get(key) or "")
            if value:
                out[key] = value
    if not out.get("language"):
        language = language_of(None, content)
        if language:
            out["language"] = language
    return out


def project_hot_result(row: dict[str, Any]) -> dict[str, Any]:
    """Hot-layer row -> model-facing shape, trimmed to the whitelist.

    New writes store the fact and its context separately; the response shows the
    fact as content plus context on its own, never the embedded ``fact + Context``
    text that was stored as the vector input.
    """
    out: dict[str, Any] = {k: row[k] for k in _HOT_RESULT_KEYS if k in row}
    if "content" not in out:
        out["content"] = row.get("memory", "")
    meta = row.get("metadata")
    if isinstance(meta, dict):
        fact = str(meta.get("fact") or "")
        if fact:
            out["content"] = fact
        context = str(meta.get("context") or "")
        if context:
            out["context"] = context
        kept = {k: meta[k] for k in _HOT_META_KEYS if k in meta}
        if kept:
            out["metadata"] = kept
        episode = str(meta.get(EPISODE_FIELD) or "").strip()
        if episode:
            out["episode_id"] = episode
    out.update(row_dimensions(row, str(out.get("content") or "")))
    return out


def dense_vector(raw: Any) -> list[float] | None:
    """Qdrant keeps the dense vector under ''; the BM25 one is a sparse dict."""
    if isinstance(raw, dict):
        raw = raw.get("") or raw.get("dense")
    vector: list[float] | None = raw or None
    return vector


def dot(a: Iterable[float], b: Iterable[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def cosine(a: Iterable[float], b: Iterable[float]) -> float:
    denominator = (dot(a, a) ** 0.5) * (dot(b, b) ** 0.5)
    return float(dot(a, b) / denominator) if denominator > 1e-10 else 0.0


def heat_key(
    item: RetrievedItem,
    heat_max: float | None = None,
    context: TenantContext | None = None,
) -> float:
    resolved_max = _tuning(context).heat_max if heat_max is None else heat_max
    base = tuning.float_value("recall.heatBase", 0.8, context=context)
    weight = tuning.float_value("recall.heatWeight", 0.2, context=context)
    return float(item.score) * (
        base + weight * min(float(item.extra.get("heat_score", 0.5)), resolved_max)
    )


class HotMemoryArm:
    """mem0 hot layer, with lifecycle filtering done in Python."""

    name = "dense_hot"

    def __init__(
        self,
        min_score: float,
        include_archived: bool = False,
        include_superseded: bool = False,
        literal_coverage: float | None = None,
        context: TenantContext | None = None,
        scope_filter: ScopeFilter | None = None,
    ):
        self._min_score = min_score
        self._include_archived = include_archived
        self._include_superseded = include_superseded
        self._context = context
        self._scope_filter = scope_filter
        if literal_coverage is None:
            literal_coverage = tuning.float_value(
                "recall.hotLiteralCoverage", 0.5, context=context
            )
        self._literal_coverage = literal_coverage

    def retrieve(
        self, query: Query, limit: int, filters: dict[str, Any] | None = None
    ) -> ArmResult:
        hot_memory = _hot_memory()
        if hot_memory is None:
            return ArmResult(name=self.name, stats={"unavailable": 1})
        items: list[RetrievedItem] = []
        weak: list[RetrievedItem] = []
        stats = {"raw": 0, "hidden": 0, "floor_rejected": 0, "literal": 0}
        reader_agent = str((filters or {}).get("reader_agent_id") or "unknown")
        needles = split_terms(query.root_text or query.text)
        scope_filter = _scope_filter(self._context, self._scope_filter)
        try:
            # No score gate inside mem0: it filters on the semantic score before
            # hybrid scoring, so a memory that literally contains the query terms
            # is dropped there and never reaches this arm. The floor is applied
            # below, where a verbatim hit can override it.
            search_filters: dict[str, Any] = {}
            if scope_filter.mode == "personal":
                search_filters["user_id"] = _user_id(self._context)
            else:
                # mem0 requires an entity key on every search; "*" is its wildcard
                # (the Qdrant filter is skipped) and metadata_visible below limits
                # rows to the readable scopes of this request.
                search_filters["user_id"] = "*"
            if not self._include_archived:
                # Keep archived rows out of the top_k slots instead of fetching
                # them and dropping them afterwards.
                search_filters["NOT"] = [{"archived": True}]
            raw = hot_memory.search(
                query.text,
                filters=search_filters,
                top_k=max(limit * 8, limit + 20),
                threshold=0.0,
                explain=True,
            )
            rows = raw if isinstance(raw, list) else raw.get("results", [])
            stats["raw"] = len(rows)
            fallback_enabled = floor_fallback_enabled(self._context)
            fallback_ratio = floor_fallback_ratio(self._context)
            for row in rows:
                if isinstance(row, str):
                    continue
                meta = row.get("metadata") or {}
                if not visible_to(meta, reader_agent):
                    stats["hidden"] += 1
                    continue
                if not metadata_visible(meta, scope_filter):
                    stats["hidden"] += 1
                    continue
                # Archive writes land on the top-level payload as well as metadata,
                # so both scopes are honoured here.
                if not self._include_archived and (
                    meta.get("archived") or row.get("archived")
                ):
                    stats["hidden"] += 1
                    continue
                status = str(
                    meta.get(STATUS_FIELD) or row.get("status") or STATUS_ACTIVE
                )
                if status == STATUS_DELETED:
                    stats["hidden"] += 1
                    continue
                if status == STATUS_ARCHIVED and not self._include_archived:
                    stats["hidden"] += 1
                    continue
                if status == STATUS_SUPERSEDED and not self._include_superseded:
                    stats["hidden"] += 1
                    continue
                try:
                    score = float(row.get("score"))
                except (TypeError, ValueError):
                    stats["hidden"] += 1
                    continue
                # mem0's final score is a hybrid (semantic + BM25) / 2, so it is not
                # comparable to a cosine floor: when only one candidate survives the
                # semantic gate, the BM25 divisor still halves it (0.75 -> 0.37).
                # The gate reads the semantic score, which is what the floor was
                # calibrated on.
                semantic = (row.get("score_details") or {}).get("semantic_score")
                if semantic is not None:
                    score = float(semantic)
                match_kind = "direct"
                if score < self._min_score:
                    text = str(row.get("memory") or row.get("content") or "")
                    if (
                        not needles
                        or notes_coverage(text, needles) < self._literal_coverage
                    ):
                        stats["floor_rejected"] += 1
                        if (
                            fallback_enabled
                            and score >= self._min_score * fallback_ratio
                        ):
                            weak.append(self._project(row, meta, score, "weak"))
                        continue
                    stats["literal"] += 1
                    match_kind = "literal"
                items.append(self._project(row, meta, score, match_kind))
        except Exception as e:  # noqa: BLE001 - degrade to the cold layer
            logger.warning(f"Hot search failed: {e}")
            return ArmResult(name=self.name, error=str(e), stats=stats)
        if items:
            # Quality scores live on the graph node, not in the mem0 payload. A graph
            # failure must not discard results this arm already has: the pipeline
            # treats any exception here as a failed arm with no items at all.
            try:
                nodes = memory_store.get_nodes([item.id for item in items])
            except Exception as e:  # noqa: BLE001 - signals are optional
                logger.warning(f"Hot relevance lookup failed: {e}")
                nodes = {}
            for item in items:
                node = nodes.get(item.id)
                if node:
                    item.extra["relevance"] = (node.get("metadata") or {}).get(
                        "relevance"
                    )
        return ArmResult(
            name=self.name,
            items=items,
            stats={**stats, "kept": len(items), "weak": len(weak)},
            weak_items=weak[: limit * 2],
        )

    def _project(
        self,
        row: dict[str, Any],
        meta: dict[str, Any],
        score: float,
        match_kind: str = "direct",
    ) -> RetrievedItem:
        projected = project_hot_result(
            {**row, "score": score, "layer": "hot", "match_kind": match_kind}
        )
        extra = {
            key: value
            for key, value in projected.items()
            if key not in ("id", "layer", "content", "score", "match_kind")
        }
        # Ranking signals live in metadata but stay out of the response whitelist.
        extra.update(
            {
                "heat_score": meta.get(
                    "heat_score", _tuning(self._context).default_heat_score
                ),
                "access_count": meta.get("access_count", 0),
                "last_accessed_at": meta.get("last_accessed_at", ""),
                "relevance": meta.get("relevance"),
            }
        )
        return RetrievedItem(
            id=str(projected.get("id", "")),
            kind="memory",
            score=float(projected.get("score", 0.0)),
            score_kind="dense",
            content=projected.get("content", ""),
            layer="hot",
            match_kind=match_kind,
            extra=extra,
        )


class ColdMemoryArm:
    """Qdrant cold summaries with scoring floor and heat update."""

    name = "dense_cold"

    def __init__(
        self,
        min_score: float,
        include_archived: bool = False,
        include_superseded: bool = False,
        context: TenantContext | None = None,
        scope_filter: ScopeFilter | None = None,
    ):
        self._min_score = min_score
        self._include_archived = include_archived
        self._include_superseded = include_superseded
        self._context = context
        self._scope_filter = scope_filter

    def retrieve(
        self, query: Query, limit: int, filters: dict[str, Any] | None = None
    ) -> ArmResult:
        client = _qdrant_client()
        if client is None:
            return ArmResult(name=self.name, stats={"unavailable": 1})
        layout = _layout(self._context)
        default_heat = _tuning(self._context).default_heat_score
        query_vec = server_embed.embed_query(query.text, layout)
        if query_vec is None:
            return ArmResult(name=self.name, stats={"unavailable": 1})
        items: list[RetrievedItem] = []
        weak: list[RetrievedItem] = []
        stats = {"raw": 0, "floor_rejected": 0}
        scope_filter = _scope_filter(self._context, self._scope_filter)
        try:
            must_not: list[Any] = [
                FieldCondition(key=COLD_STALE_FIELD, match=MatchValue(value=True))
            ]
            if not self._include_archived:
                must_not.append(
                    FieldCondition(key="archived", match=MatchValue(value=True))
                )
            if not self._include_superseded:
                must_not.append(
                    FieldCondition(key="status", match=MatchValue(value="superseded"))
                )
            must: list[Any] = [
                FieldCondition(
                    key="scope_id",
                    match=MatchAny(any=list(scope_filter.readable_scope_ids)),
                )
            ]
            resp = client.query_points(
                collection_name=layout.cold_collection,
                query=query_vec.tolist(),
                limit=max(limit * 4, limit + 10),
                query_filter=Filter(must=must, must_not=must_not),
                score_threshold=None,
            )
            stats["raw"] = len(resp.points)
            id_map = _canonical_cold_ids(
                [str(hit.id) for hit in resp.points],
                self._context,
                scope_filter,
            )
            fallback_enabled = floor_fallback_enabled(self._context)
            fallback_ratio = floor_fallback_ratio(self._context)
            for hit in resp.points:
                if hit.score is None:
                    continue
                payload = hit.payload or {}
                if not _payload_scope_visible(payload, scope_filter, self._context):
                    stats.setdefault("hidden", 0)
                    stats["hidden"] += 1
                    continue
                nested_meta = payload.get("metadata")
                cold_status = str(
                    payload.get("status")
                    or (
                        nested_meta.get("status")
                        if isinstance(nested_meta, dict)
                        else ""
                    )
                    or ""
                )
                if cold_status == "superseded" and not self._include_superseded:
                    stats.setdefault("hidden", 0)
                    stats["hidden"] += 1
                    continue
                point_id = str(hit.id)
                item = RetrievedItem(
                    id=id_map.get(point_id, point_id),
                    kind="memory",
                    score=float(hit.score),
                    score_kind="dense",
                    content=payload.get("content", ""),
                    layer="cold",
                    extra={
                        **row_dimensions(payload, str(payload.get("content") or "")),
                        "source_file": payload.get("source_file", ""),
                        "created_at": payload.get("created_at", ""),
                        "type": payload.get("type", ""),
                        "heat_score": payload.get("heat_score", default_heat),
                        "access_count": payload.get("access_count", 0),
                        "last_accessed_at": payload.get("last_accessed_at", ""),
                        "relevance": payload.get("relevance"),
                        "episode_id": payload.get(EPISODE_FIELD, ""),
                    },
                )
                if hit.score < self._min_score:
                    stats["floor_rejected"] += 1
                    if (
                        fallback_enabled
                        and hit.score >= self._min_score * fallback_ratio
                    ):
                        weak.append(item)
                    continue
                items.append(item)
                update_cold_heat(point_id, self._context)
        except Exception as e:  # noqa: BLE001 - keep notes results usable
            logger.warning(f"Qdrant cold search failed: {e}")
            return ArmResult(name=self.name, items=items, error=str(e), stats=stats)
        return ArmResult(
            name=self.name,
            items=items,
            stats={**stats, "kept": len(items), "weak": len(weak)},
            weak_items=weak[: limit * 2],
        )


class NotesArm:
    """Notes keyword coverage, then a semantic re-check on the matched snippet.

    Coverage alone cannot distinguish topical matches from incidental mentions;
    re-embedding the snippet against the query provides a second signal. The
    semantic floor comes from the caller or `retrieval.recall` configuration.
    Wiki pages are read through the DocumentStore port and ranked via wiki_search.
    """

    name = "lexical_notes"
    #: Skipped entirely while a semantic arm has hits; see Pipeline._retrieve.
    fallback_only = True

    def __init__(
        self,
        min_coverage: float,
        min_semantic: float = 0.0,
        semantic_candidates: int | None = None,
        context: TenantContext | None = None,
    ):
        self._min_coverage = min_coverage
        self._min_semantic = min_semantic
        self._context = context
        if semantic_candidates is None:
            semantic_candidates = tuning.int_value(
                "recall.notesSemanticCandidates", 6, context=context
            )
        self._semantic_candidates = semantic_candidates

    def _semantic_filter(
        self, text: str, items: list[RetrievedItem]
    ) -> list[RetrievedItem]:
        layout = _layout(self._context)
        query_vec = server_embed.embed_query(text, layout)
        if query_vec is None:
            return items
        vectors = server_embed.embed_texts([item.content for item in items], layout)
        if len(vectors) != len(items):
            return items
        kept = [
            item
            for item, vector in zip(items, vectors)
            if cosine(query_vec, vector) >= self._min_semantic
        ]
        return kept

    def _scoped_root(self, context: TenantContext | None) -> Path:
        base = Path(_notes(context).notes_dir).resolve()
        bound = bound_scope_id(context)
        if bound and base.name != bound:
            candidate = (base / "scopes" / bound).resolve()
            if candidate != base and base in candidate.parents:
                return candidate
        return base

    def _wiki_binding_ok(self, root: Path, context: TenantContext | None) -> bool:
        getter: Any = getattr(wiki_layout, "notes_dir")
        configured = Path(str(getter(context))).resolve()
        return configured == root or configured / "wiki" == root / "wiki"

    def _scope_for(self, context: TenantContext | None) -> ScopeRef:
        ctx = _ctx(context)
        return ScopeRef(
            tenant_id=ctx.tenant_id,
            scope_id=bound_scope_id(context) or tenant_public_scope_id(ctx.tenant_id),
        )

    def _profile(
        self, scope: ScopeRef, context: TenantContext | None, trace_id: str
    ) -> tuple[str, Path, Path]:
        ctx = _ctx(context)
        if scope.tenant_id != ctx.tenant_id:
            raise DomainBoundaryError(
                "storage.scope",
                "scope_invalid: tenant mismatch",
                reason_code="scope_invalid",
                trace_id=trace_id,
                request_id="req-notes",
            )
        bound = bound_scope_id(context)
        if bound and scope.scope_id != bound:
            raise DomainBoundaryError(
                "storage.scope",
                "scope_invalid: scope mismatch",
                reason_code="scope_invalid",
                trace_id=trace_id,
                request_id="req-notes",
            )
        root = self._scoped_root(context)
        wiki_root = root / "wiki"
        if self._wiki_binding_ok(root, context) and wiki_root.is_dir():
            PORT_CAPABILITIES["DocumentStore"].require(
                Capability.FULLTEXT, trace_id, "req-notes"
            )
            return "wiki", root, wiki_root
        return "notes", root, wiki_root

    def _plain_files(self, root: Path, notes: Any) -> list[tuple[Path, str, str]]:
        found: list[tuple[Path, str, str]] = []
        if not root.is_dir():
            return found
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            parts = rel.parts
            if any(
                part in notes.exclude_dirs or part.startswith(".")
                for part in parts[:-1]
            ):
                continue
            if len(parts) > 1 and parts[0] == "scopes":
                continue
            if not path.name.lower().endswith(notes.extensions):
                continue
            if ".corrupt-" in path.name:
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if root != resolved and root not in resolved.parents:
                continue
            try:
                text = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if text.startswith("---\n"):
                continue
            found.append((resolved, rel.as_posix(), text))
        return found

    def _plain_items(
        self,
        text: str,
        needles: list[str],
        root: Path,
        default_heat: float,
        stats: dict[str, int],
    ) -> list[RetrievedItem]:
        head = needles[0]
        items: list[RetrievedItem] = []
        for _, rel, body in self._plain_files(root, _notes(self._context)):
            stats["scanned"] += 1
            coverage = notes_coverage(body, needles)
            if coverage < self._min_coverage:
                stats["coverage_rejected"] += 1
                continue
            items.append(
                RetrievedItem(
                    id=f"notes:{rel}",
                    kind="note",
                    score=0.5 + 0.1 * coverage,
                    score_kind="lexical",
                    content=notes_snippet(body, head) or rel,
                    layer="notes",
                    locator={"file": rel},
                    extra={
                        "source_file": rel,
                        "type": "notes",
                        "heat_score": default_heat,
                    },
                )
            )
        return items

    def search(
        self,
        request: RetrievalRequest,
        context: TenantContext | None = None,
    ) -> list[RetrievalResult]:
        """Profile-selected retrieval over the tenant/scope wiki and notes root."""
        ctx = context if context is not None else self._context
        trace_id = request.diagnostics.trace_id
        profile, root, _ = self._profile(request.scope, ctx, trace_id)
        if profile == "wiki":
            return wiki_search(
                request.text,
                scope=request.scope,
                context=ctx,
                limit=max(1, len(request.terms) + 2),
                trace_id=trace_id,
            )
        stats: dict[str, int] = {"scanned": 0, "coverage_rejected": 0}
        needles = split_terms(request.text)
        if not needles:
            return []
        items = self._plain_items(
            request.text, needles, root, _tuning(ctx).default_heat_score, stats
        )
        if not items:
            return []
        diag = request.diagnostics
        records = tuple(
            MemoryRecord(
                id=item.id,
                scope=request.scope,
                kind="note",
                layer="notes",
                status="active",
                version=1,
                content=item.content,
                provenance=str(item.extra.get("source_file", "")),
                evidence=(),
                importance=5,
                dimensions={"score": item.score},
                diagnostics=diag,
            )
            for item in items
        )
        return [
            RetrievalResult(
                items=records,
                truncated=False,
                next_cursor="",
                diagnostics=diag,
            )
        ]

    def retrieve(
        self, query: Query, limit: int, filters: dict[str, Any] | None = None
    ) -> ArmResult:
        needles = split_terms(query.root_text or query.text)
        if not needles:
            return ArmResult(name=self.name, stats={"no_terms": 1})
        head = needles[0]
        items: list[RetrievedItem] = []
        stats = {"scanned": 0, "coverage_rejected": 0, "wiki_hits": 0}
        default_heat = _tuning(self._context).default_heat_score
        try:
            root = self._scoped_root(self._context)
            scope = self._scope_for(self._context)
            wiki_root = root / "wiki"
            if self._wiki_binding_ok(root, self._context) and wiki_root.is_dir():
                diag = Diagnostics(trace_id=new_trace_id(), request_id="req-notes")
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
                store = LocalDocumentStore(self._context)
                listed = store.list(
                    scope, limit=max(1, limit), access=access, diagnostics=diag
                )
                listed_total = listed.get("total")
                total_pages = int(listed_total) if isinstance(listed_total, int) else 0
                stats["scanned"] += total_pages
                if total_pages:
                    hits = [
                        hit
                        for hit in wiki_search(
                            query.root_text or query.text,
                            scope=scope,
                            context=self._context,
                            limit=max(1, limit),
                            access=access,
                            mode="authorized",
                        )
                        if hit.items
                    ]
                    stats["wiki_hits"] = len(hits)
                    for hit in hits:
                        record = hit.items[0]
                        coverage = notes_coverage(record.content, needles)
                        if coverage < self._min_coverage:
                            stats["coverage_rejected"] += 1
                            continue
                        rel = str(record.dimensions.get("path") or "")
                        try:
                            target = wiki_layout.require_inside(
                                wiki_root, wiki_root / rel
                            )
                        except BoundaryError:
                            continue
                        rel_from_root = target.relative_to(root).as_posix()
                        raw_score = record.dimensions.get("score")
                        score = (
                            float(raw_score)
                            if isinstance(raw_score, (int, float))
                            else 0.0
                        )
                        content = notes_snippet(record.content, head) or rel_from_root
                        items.append(
                            RetrievedItem(
                                id=f"notes:{rel_from_root}",
                                kind="note",
                                score=0.5 + 0.1 * score,
                                score_kind="lexical",
                                content=content,
                                layer="notes",
                                locator={"file": rel_from_root},
                                extra={
                                    "source_file": rel_from_root,
                                    "type": "notes",
                                    "heat_score": default_heat,
                                },
                            )
                        )
            items.extend(
                self._plain_items(
                    query.root_text or query.text,
                    needles,
                    root,
                    default_heat,
                    stats,
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Notes search failed: {e}")
            return ArmResult(name=self.name, items=items, error=str(e), stats=stats)
        if self._min_semantic > 0 and items:
            items.sort(key=lambda item: -item.score)
            items = items[: self._semantic_candidates]
            kept = self._semantic_filter(query.root_text or query.text, items)
            stats["semantic_rejected"] = len(items) - len(kept)
            items = kept
        return ArmResult(
            name=self.name, items=items, stats={**stats, "kept": len(items)}
        )


def update_cold_heat(point_id: str, context: TenantContext | None = None) -> None:
    client = _qdrant_client()
    if client is None:
        return
    from datetime import datetime

    layout = _layout(context)
    tuning = _tuning(context)
    try:
        existing = client.retrieve(
            collection_name=layout.cold_collection,
            ids=[point_id],
            with_payload=True,
        )
        if not existing:
            return
        payload = existing[0].payload or {}
        client.set_payload(
            collection_name=layout.cold_collection,
            payload={
                "access_count": payload.get("access_count", 0) + 1,
                "last_accessed_at": datetime.now().isoformat(),
                "heat_score": min(
                    tuning.heat_max,
                    payload.get("heat_score", tuning.default_heat_score)
                    + tuning.heat_increment,
                ),
            },
            points=[point_id],
        )
    except Exception:  # noqa: BLE001 - heat is best-effort
        pass


#: Edge types expanded around the primary results. Episode links are handled by
#: the vector-store walk above, so they are not repeated here.
_EDGE_EXPAND_TYPES = ("supersedes", "disputes", "relates", "mentions", "derived_from")
_EDGE_EXPAND_PER_SEED = 5


def _edge_expand_per_seed(context: TenantContext | None = None) -> int:
    return max(
        1,
        tuning.int_value(
            "associative.edgeExpandPerSeed",
            _EDGE_EXPAND_PER_SEED,
            context=context,
        ),
    )


_EXPAND_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="recall-expand")
_EPISODE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="recall-episode")


def _submit_expand(func: Any, *args: Any, **kwargs: Any) -> Any:
    copied = contextvars.copy_context()
    return _EXPAND_POOL.submit(copied.run, func, *args, **kwargs)


def _timed_expand(
    name: str,
    timings: dict[str, Any],
    func: Any,
    *args: Any,
    **kwargs: Any,
) -> Any:
    started = time.perf_counter()
    try:
        return func(*args, **kwargs)
    finally:
        timings[name] = round((time.perf_counter() - started) * 1000, 2)


def _submit_episode(func: Any, *args: Any, **kwargs: Any) -> Any:
    copied = contextvars.copy_context()
    return _EPISODE_POOL.submit(copied.run, func, *args, **kwargs)


def _associative_expand(
    query: Query,
    items: list[RetrievedItem],
    filters: dict[str, Any] | None,
    context: TenantContext | None = None,
    *,
    scope_filter: ScopeFilter | None = None,
    associated_timings: dict[str, float] | None = None,
) -> list[RetrievedItem]:
    try:
        from agent_gateway.services.retrieval.arms.associative import (
            associative_expand,
        )

        resolved = _scope_filter(context, scope_filter)
        with bind_scope_filter(resolved):
            return associative_expand(
                query, items, filters, context=context, timings=associated_timings
            )
    except Exception as e:  # noqa: BLE001 - association is optional context
        logger.warning(f"Associative expansion failed: {e}")
        return []


def expand_episodes(
    query: Query,
    items: list[RetrievedItem],
    filters: dict[str, Any] | None = None,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
    include_superseded: bool = False,
) -> list[RetrievedItem]:
    """Same-episode siblings plus one-hop graph neighbours."""
    if not items:
        return []
    layout = _layout(context)
    memory_tuning = _tuning(context)
    resolved_scope = _scope_filter(context, scope_filter)
    reader_agent = str((filters or {}).get("reader_agent_id") or "unknown")
    associated_detail: dict[str, float] = {}
    timings: dict[str, Any] = {
        "hot": 0.0,
        "cold": 0.0,
        "edges": 0.0,
        "associated": 0.0,
        "associated_detail": associated_detail,
    }
    embed_started = time.perf_counter()
    query_vec = server_embed.embed_query(query.text, layout)
    timings["embed"] = round((time.perf_counter() - embed_started) * 1000, 2)
    min_score = floors_for(layout.embedder_spec.tag, context=context)["expanded"]
    hot_future = (
        _submit_expand(
            _timed_expand,
            "hot",
            timings,
            _expand_hot,
            items,
            query_vec,
            min_score,
            reader_agent,
            context=context,
            scope_filter=resolved_scope,
            include_superseded=include_superseded,
        )
        if server_state.get_hot_memory()
        else None
    )
    cold_future = (
        _submit_expand(
            _timed_expand,
            "cold",
            timings,
            _expand_cold,
            items,
            query_vec,
            min_score,
            context=context,
            scope_filter=resolved_scope,
            include_superseded=include_superseded,
        )
        if server_state.get_qdrant()
        else None
    )
    edges_future = _submit_expand(
        _timed_expand,
        "edges",
        timings,
        _expand_edges,
        items,
        query_vec,
        min_score,
        reader_agent,
        context=context,
        scope_filter=resolved_scope,
        include_superseded=include_superseded,
    )
    associated_future = _submit_expand(
        _timed_expand,
        "associated",
        timings,
        _associative_expand,
        query,
        items,
        filters,
        context,
        scope_filter=resolved_scope,
        associated_timings=associated_detail,
    )
    hot = hot_future.result() if hot_future is not None else []
    cold = cold_future.result() if cold_future is not None else []
    edges = edges_future.result()
    associated = associated_future.result()
    trace_context.set_expand_breakdown(timings)
    combined: list[RetrievedItem] = hot + cold + edges + associated
    base = tuning.float_value("recall.heatBase", 0.8, context=context)
    weight = tuning.float_value("recall.heatWeight", 0.2, context=context)
    combined.sort(
        key=lambda item: (
            float(item.score)
            * (
                base
                + weight
                * min(float(item.extra.get("heat_score", 0.5)), memory_tuning.heat_max)
            )
        ),
        reverse=True,
    )
    return combined


def _expand_edges(
    items: list[RetrievedItem],
    query_vec: Any,
    min_score: float,
    reader_agent: str = "unknown",
    *,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
    include_superseded: bool = False,
) -> list[RetrievedItem]:
    """One-hop neighbours from the edge table, excluding episode (already walked)."""
    if query_vec is None:
        return []
    memory_tuning = _tuning(context)
    resolved_scope = _scope_filter(context, scope_filter)
    seeds = [
        item
        for item in items[: memory_tuning.episode_expand_top_n]
        if item.layer in ("hot", "cold")
    ]
    if not seeds:
        return []
    known = {item.id for item in items}

    def _neighbors(seed: RetrievedItem) -> tuple[RetrievedItem, list[dict[str, Any]]]:
        try:
            edges = memory_graph.neighbors(
                seed.id,
                types=_EDGE_EXPAND_TYPES,
                limit=_edge_expand_per_seed(context),
            )
        except Exception as e:  # noqa: BLE001 - graph is optional context
            logger.warning(f"Edge expansion failed: {e}")
            return seed, []
        return seed, edges

    if len(seeds) <= 1:
        neighbor_results = [_neighbors(seed) for seed in seeds]
    else:
        futures = [_submit_episode(_neighbors, seed) for seed in seeds]
        neighbor_results = [future.result() for future in futures]
    pairs = []
    for seed, edges in neighbor_results:
        for edge in edges:
            other = edge["to_id"] if edge["from_id"] == seed.id else edge["from_id"]
            if other not in known:
                pairs.append((seed, other, edge["type"]))
    if not pairs:
        return []
    nodes = memory_store.get_nodes(
        list({other for _, other, _ in pairs}), scope_filter=resolved_scope
    )
    nodes = {
        nid: node
        for nid, node in nodes.items()
        if node_visible(node, resolved_scope)
        and (
            include_superseded
            or str(node.get("status") or STATUS_ACTIVE) == STATUS_ACTIVE
        )
    }
    hot_points = _hot_points(
        [nid for nid, node in nodes.items() if node["layer"] == "hot"],
        context,
    )
    lookup = {
        nid: entry
        for nid, entry in hot_points.items()
        if visible_to(
            entry,
            reader_agent,
            reader=current_principal(),
            scope_filter=resolved_scope,
        )
        and metadata_visible(entry.get("metadata"), resolved_scope)
        and (include_superseded or memory_status(entry) == STATUS_ACTIVE)
    }
    lookup.update(
        {
            nid: entry
            for nid, entry in _cold_points(
                [node for node in nodes.values() if node["layer"] == "cold"], context
            ).items()
            if _payload_scope_visible(entry, resolved_scope, context)
            and (include_superseded or _payload_status_cold(entry) != "superseded")
        }
    )
    out: list[RetrievedItem] = []
    for seed, other, edge_type in pairs:
        if other in known:
            continue
        entry = lookup.get(other)
        if not entry:
            continue
        score = cosine(query_vec, entry["vector"])
        if score < min_score:
            continue
        known.add(other)
        node = nodes.get(other) or {}
        out.append(
            RetrievedItem(
                id=other,
                kind="memory",
                score=float(
                    min(seed.score * memory_tuning.episode_expand_decay, score)
                ),
                score_kind="dense",
                content=entry["content"],
                layer=node.get("layer", ""),
                match_kind="expanded",
                extra={
                    **row_dimensions(node, str(entry.get("content") or "")),
                    "heat_score": entry["heat_score"],
                    "episode_id": entry["episode_id"],
                    "edge": edge_type,
                    "expanded": True,
                },
            )
        )
    return out


def _hot_points(
    node_ids: list[str], context: TenantContext | None = None
) -> dict[str, dict[str, Any]]:
    hot = _hot_memory()
    if not hot or not node_ids:
        return {}
    default_heat = _tuning(context).default_heat_score
    try:
        points = hot.vector_store.client.retrieve(
            collection_name=hot.vector_store.collection_name,
            ids=node_ids,
            with_payload=True,
            with_vectors=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Hot edge lookup failed: {e}")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for point in points:
        vector = dense_vector(getattr(point, "vector", None))
        if not vector:
            continue
        payload = point.payload or {}
        out[str(point.id)] = {
            "vector": vector,
            "content": str(payload.get("data") or ""),
            "heat_score": payload.get("heat_score", default_heat),
            "episode_id": payload.get(EPISODE_FIELD, ""),
            VISIBILITY_FIELD: payload.get(VISIBILITY_FIELD),
            OWNER_AGENT_FIELD: payload.get(OWNER_AGENT_FIELD),
            "metadata": payload.get("metadata")
            if isinstance(payload.get("metadata"), dict)
            else payload,
            "scope_id": payload.get("scope_id") or "",
        }
    return out


def _cold_points(
    nodes: list[dict[str, Any]], context: TenantContext | None = None
) -> dict[str, dict[str, Any]]:
    qdrant = _qdrant_client()
    if not qdrant or not nodes:
        return {}
    layout = _layout(context)
    default_heat = _tuning(context).default_heat_score
    point_to_node = {}
    for node in nodes:
        point_id = str((node.get("metadata") or {}).get("point_id") or "")
        if point_id:
            point_to_node[point_id] = node["node_id"]
    if not point_to_node:
        return {}
    try:
        points = qdrant.retrieve(
            collection_name=layout.cold_collection,
            ids=list(point_to_node),
            with_payload=True,
            with_vectors=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Cold edge lookup failed: {e}")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for point in points:
        node_id = point_to_node.get(str(point.id))
        if not node_id:
            continue
        vector = dense_vector(getattr(point, "vector", None))
        if not vector:
            continue
        payload = point.payload or {}
        out[node_id] = {
            "vector": vector,
            "content": str(payload.get("content") or ""),
            "heat_score": payload.get("heat_score", default_heat),
            "episode_id": payload.get(EPISODE_FIELD, ""),
            "scope_id": payload.get("scope_id") or "",
            "user_id": payload.get("user_id") or "",
        }
    return out


def _scope_filter_conditions(scope_filter: ScopeFilter) -> list[Any]:
    values = list(scope_filter.readable_scope_ids)
    keys = (
        "scope_id",
        "owner_scope_id",
        "metadata.scope_id",
        "metadata.owner_scope_id",
    )
    return [FieldCondition(key=key, match=MatchAny(any=values)) for key in keys]


def _expand_episode_layer(
    items: list[RetrievedItem],
    query_vec: np.ndarray | None,
    min_score: float,
    *,
    layer: str,
    client: Any,
    collection: str,
    accept: Callable[[dict[str, Any]], bool],
    content_key: str,
    extra_fields: Callable[[dict[str, Any], str], dict[str, Any]],
    warning: str,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
    resolve_ids: Callable[[list[str]], dict[str, str]] | None = None,
) -> list[RetrievedItem]:
    memory_tuning = _tuning(context)
    resolved_scope = _scope_filter(context, scope_filter)
    seeds = [i for i in items if i.layer == layer and i.extra.get("episode_id")][
        : memory_tuning.episode_expand_top_n
    ]
    if not seeds or client is None:
        return []
    known = {i.id for i in items}
    out: list[RetrievedItem] = []
    prefetch_limit = len(known) + memory_tuning.episode_expand_per_group

    def _scroll(seed: RetrievedItem) -> list[Any]:
        episode_id = str(seed.extra.get("episode_id") or "")
        try:
            points, _ = client.scroll(
                collection_name=collection,
                scroll_filter=Filter(
                    must=[
                        FieldCondition(
                            key=EPISODE_FIELD, match=MatchValue(value=episode_id)
                        )
                    ],
                    should=_scope_filter_conditions(resolved_scope),
                ),
                limit=prefetch_limit,
                with_payload=True,
                with_vectors=query_vec is not None,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"{warning}: {e}")
            return []
        return list(points)

    if len(seeds) <= 1:
        scroll_results = [_scroll(seed) for seed in seeds]
    else:
        futures = [_submit_episode(_scroll, seed) for seed in seeds]
        scroll_results = [future.result() for future in futures]
    for seed, points in zip(seeds, scroll_results):
        episode_id = str(seed.extra.get("episode_id") or "")
        id_map = (
            resolve_ids([str(point.id) for point in points])
            if resolve_ids is not None
            else {}
        )
        candidates = []
        seen_candidates: set[str] = set()
        for point in points:
            payload = point.payload or {}
            canonical_id = id_map.get(str(point.id), str(point.id))
            if canonical_id in known or str(point.id) in known:
                continue
            if canonical_id in seen_candidates:
                continue
            if payload.get("archived"):
                continue
            if not _payload_scope_visible(payload, resolved_scope, context):
                continue
            if not accept(payload):
                continue
            vector = dense_vector(getattr(point, "vector", None))
            score = (
                cosine(query_vec, vector)
                if query_vec is not None and vector
                else float(seed.score)
            )
            if score < min_score:
                continue
            seen_candidates.add(canonical_id)
            candidates.append((score, point, payload))
        candidates.sort(key=lambda c: -c[0])
        for candidate_score, point, payload in candidates[
            : memory_tuning.episode_expand_per_group
        ]:
            canonical_id = id_map.get(str(point.id), str(point.id))
            known.add(canonical_id)
            content = payload.get(content_key, "")
            out.append(
                RetrievedItem(
                    id=canonical_id,
                    kind="memory",
                    score=float(
                        min(
                            seed.score * memory_tuning.episode_expand_decay,
                            candidate_score,
                        )
                    ),
                    score_kind="dense",
                    content=content,
                    layer=layer,
                    match_kind="expanded",
                    extra={
                        **row_dimensions(payload, str(content or "")),
                        **extra_fields(payload, episode_id),
                    },
                )
            )
    return out


def _expand_hot(
    items: list[RetrievedItem],
    query_vec: np.ndarray | None,
    min_score: float | None = None,
    reader_agent: str = "unknown",
    *,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
    include_superseded: bool = False,
) -> list[RetrievedItem]:
    if min_score is None:
        min_score = floors_for(_layout(context).embedder_spec.tag, context=context)[
            "expanded"
        ]
    default_heat = _tuning(context).default_heat_score
    hot_memory = _hot_memory()
    client = hot_memory.vector_store.client if hot_memory is not None else None
    collection = (
        hot_memory.vector_store.collection_name if hot_memory is not None else ""
    )
    return _expand_episode_layer(
        items,
        query_vec,
        min_score,
        layer="hot",
        client=client,
        collection=collection,
        accept=lambda payload: (
            visible_to(payload, reader_agent)
            and (include_superseded or memory_status(payload) == STATUS_ACTIVE)
        ),
        content_key="data",
        extra_fields=lambda payload, episode_id: {
            "heat_score": payload.get("heat_score", default_heat),
            "episode_id": episode_id,
            "expanded": True,
        },
        warning="Episode expansion failed",
        context=context,
        scope_filter=scope_filter,
    )


def _payload_status_cold(payload: dict[str, Any]) -> str:
    nested = payload.get("metadata")
    return str(
        payload.get("status")
        or (nested.get("status") if isinstance(nested, dict) else "")
        or ""
    )


def _expand_cold(
    items: list[RetrievedItem],
    query_vec: np.ndarray | None,
    min_score: float | None = None,
    *,
    context: TenantContext | None = None,
    scope_filter: ScopeFilter | None = None,
    include_superseded: bool = False,
) -> list[RetrievedItem]:
    layout = _layout(context)
    if min_score is None:
        min_score = floors_for(layout.embedder_spec.tag, context=context)["expanded"]
    default_heat = _tuning(context).default_heat_score
    return _expand_episode_layer(
        items,
        query_vec,
        min_score,
        layer="cold",
        client=_qdrant_client(),
        collection=layout.cold_collection,
        accept=lambda payload: (
            not payload.get(COLD_STALE_FIELD)
            and (include_superseded or _payload_status_cold(payload) != "superseded")
        ),
        content_key="content",
        extra_fields=lambda payload, episode_id: {
            "source_file": payload.get("source_file", ""),
            "created_at": payload.get("created_at", ""),
            "heat_score": payload.get("heat_score", default_heat),
            "episode_id": episode_id,
            "expanded": True,
        },
        warning="Cold episode expansion failed",
        context=context,
        scope_filter=scope_filter,
        resolve_ids=lambda ids: _canonical_cold_ids(ids, context, scope_filter),
    )
