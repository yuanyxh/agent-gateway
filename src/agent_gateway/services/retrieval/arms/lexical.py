"""Full-scan lexical memory arm with IDF-weighted term matching."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from pathlib import Path
from collections.abc import Sequence
from typing import Any

from agent_gateway.core.memory_lifecycle import visible_to
from agent_gateway.core.principal import ScopeFilter
from agent_gateway.core.scope import (
    current_principal,
    current_scope_filter,
    legacy_unscoped_visible,
    metadata_visible,
    scope_filter_for_context,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import store
from agent_gateway.services.retrieval import tuning
from agent_gateway.services.retrieval.text.analyzer import (
    split_expanded_terms,
    split_terms,
)
from agent_gateway.services.retrieval.types import ArmResult, Query, RetrievedItem

from .recall import row_dimensions

_DOC_CACHE: dict[
    tuple[
        str,
        str,
        str,
        tuple[str, ...],
        tuple[str, ...],
        tuple[str, ...],
        bool,
        tuple[str, str],
    ],
    tuple[tuple[int, int, int, int], list[tuple[str, str, str, str, str, str]]],
] = {}
_DOC_CACHE_LOCK = threading.Lock()


def _stat_pair(path: str) -> tuple[int, int]:
    try:
        stat = os.stat(path)
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (0, 0)


def _db_signature(path: str) -> tuple[int, int, int, int]:
    main_mtime, main_size = _stat_pair(path)
    wal_mtime, wal_size = _stat_pair(path + "-wal")
    return (main_mtime, main_size, wal_mtime, wal_size)


class LexicalMemoryArm:
    """Scan active memory nodes for literal query terms outside the vector window."""

    name = "lexical_memory"
    fallback_only = False

    def __init__(
        self,
        *,
        db_path: str | None = None,
        include_archived: bool = False,
        include_superseded: bool = False,
        layers: tuple[str, ...] = ("hot", "cold"),
        context: TenantContext | None = None,
        scope_filter: ScopeFilter | None = None,
    ):
        self.db_path = db_path
        self._include_archived = include_archived
        self._include_superseded = include_superseded
        self._layers = tuple(layers)
        self._context = context
        self._scope_filter = scope_filter

    def _statuses(self) -> tuple[str, ...]:
        statuses = ["active"]
        if self._include_archived:
            statuses.append("archived")
        if self._include_superseded:
            statuses.append("superseded")
        return tuple(statuses)

    @staticmethod
    def _clean_raw_term(term: str) -> str:
        term = term.strip().lower()
        if not term or len(term) > 32:
            return ""
        if any(char in term for char in "，。！？；：,.;:!?"):
            return ""
        if term.isascii() and len(term) < 2:
            return ""
        return term

    def _needles(self, query: Query) -> list[tuple[str, float, bool]]:
        source = query.root_text or query.text
        raw_terms = list(query.terms) if query.terms else source.split()
        weights: dict[str, tuple[float, bool]] = {}

        def add(term: str, weight: float, expansion: bool) -> None:
            term = term.strip().lower()
            if not term:
                return
            if term.isascii() and len(term) < 2:
                return
            existing = weights.get(term)
            if (
                existing is None
                or (existing[1] and not expansion)
                or (existing[1] == expansion and weight > existing[0])
            ):
                weights[term] = (weight, expansion)

        for token in raw_terms:
            cleaned = self._clean_raw_term(str(token))
            if cleaned:
                add(cleaned, 2.0, False)
        for term in split_terms(source):
            add(term, 1.0, False)
        for term in split_expanded_terms(source):
            add(term, 0.5, True)
        return [
            (term, weight, expansion) for term, (weight, expansion) in weights.items()
        ]

    @staticmethod
    def _serialize_row(row: Sequence[Any]) -> tuple[str, str, str, str, str, str]:
        node_id, layer, status, title, metadata = row[:5]
        title = str(title or "")
        metadata = str(metadata or "")
        haystack = f"{title} {metadata}".lower()
        return (str(node_id), str(layer), str(status), title, metadata, haystack)

    def _load_docs(
        self,
        db_path: str,
        statuses: tuple[str, ...],
        scope_filter: ScopeFilter,
        context: TenantContext | None,
    ) -> tuple[list[tuple[str, str, str, str, str, str]], str | None]:
        layers = tuple(self._layers)
        ctx = context if context is not None else TenantContext.default_local()
        readable = tuple(sorted(scope_filter.readable_scope_ids))
        legacy = legacy_unscoped_visible()
        principal = current_principal()
        reader_scope = (
            principal.user_id if principal is not None else "",
            principal.mode if principal is not None else "",
        )
        key = (
            db_path,
            ctx.tenant_id,
            ctx.root,
            readable,
            statuses,
            layers,
            legacy,
            reader_scope,
        )
        signature = _db_signature(db_path)
        with _DOC_CACHE_LOCK:
            cached = _DOC_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1], None
        marks = ",".join("?" * len(statuses))
        layer_marks = ",".join("?" * len(layers)) if layers else "''"
        scope_marks = ",".join("?" * len(readable))
        legacy_tail = (
            " OR (owner_scope_id = '' AND visibility_scope_id = '')" if legacy else ""
        )
        scope_clause = (
            f"(owner_scope_id IN ({scope_marks}) OR "
            f"visibility_scope_id IN ({scope_marks}){legacy_tail})"
        )
        try:
            with store.connect(db_path) as connection:
                rows = connection.execute(
                    "SELECT node_id, layer, status, title, metadata, "
                    "owner_scope_id, visibility_scope_id "
                    f"FROM memory_nodes WHERE status IN ({marks}) "
                    f"AND layer IN ({layer_marks}) AND {scope_clause}",
                    (*statuses, *layers, *readable, *readable),
                ).fetchall()
        except Exception as e:  # noqa: BLE001 - lexical arm must not kill recall
            return [], str(e)
        docs = [self._serialize_row(row) for row in rows]
        bucket = (db_path, ctx.tenant_id, ctx.root, readable)
        with _DOC_CACHE_LOCK:
            same_scope = [
                item
                for item in _DOC_CACHE
                if (item[0], item[1], item[2], item[3]) == bucket
            ]
            while len(same_scope) >= 128:
                _DOC_CACHE.pop(same_scope.pop(0), None)
            _DOC_CACHE[key] = (signature, docs)
        return docs, None

    @staticmethod
    def _matches(needle: str, search: Any | None, haystack: str) -> bool:
        if needle not in haystack:
            return False
        return bool(search(haystack)) if search else True

    def retrieve(
        self,
        query: Query,
        limit: int,
        filters: dict[str, Any] | None = None,
    ) -> ArmResult:
        started = time.perf_counter()
        context = self._context
        if not tuning.bool_value("lexical.enabled", True, context=context):
            return ArmResult(name=self.name, items=[], stats={"disabled": 1})
        needles = self._needles(query)
        if not needles:
            return ArmResult(name=self.name, items=[], stats={"no_terms": 1})
        db_path = self.db_path or str(store.graph_db_path())
        if not Path(db_path).is_file():
            return ArmResult(name=self.name, items=[], stats={"unavailable": 1})
        reader_agent = str((filters or {}).get("reader_agent_id") or "unknown")
        statuses = self._statuses()
        scope_filter = (
            self._scope_filter
            or current_scope_filter()
            or scope_filter_for_context(
                context if context is not None else TenantContext.default_local()
            )
        )
        docs, error = self._load_docs(db_path, statuses, scope_filter, context)
        if error is not None:
            return ArmResult(
                name=self.name,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                error=error,
                stats={"unavailable": 1},
            )
        if not docs:
            return ArmResult(
                name=self.name,
                items=[],
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                stats={"scanned": 0},
            )
        compiled: list[tuple[str, float, bool, Any | None]] = []
        for term, weight, expansion in needles:
            search = None
            if term.isascii():
                search = re.compile(
                    rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
                ).search
            compiled.append((term, weight, expansion, search))
        count = len(docs)
        df = [0] * len(compiled)
        doc_matches: list[list[int]] = []
        for doc in docs:
            haystack = doc[5]
            matched: list[int] = []
            for index, (term, _, _, search) in enumerate(compiled):
                if self._matches(term, search, haystack):
                    matched.append(index)
                    df[index] += 1
            doc_matches.append(matched)
        idf = [math.log((count + 1) / (df[i] + 1)) + 1 for i in range(len(df))]
        raw_total = sum(
            idf[i] * compiled[i][1]
            for i in range(len(compiled))
            if df[i] > 0 and not compiled[i][2]
        )
        all_total = sum(
            idf[i] * compiled[i][1] for i in range(len(compiled)) if df[i] > 0
        )
        cutoff = max(
            tuning.int_value("lexical.minDistinctiveDf", 30, context=context),
            int(
                count
                * tuning.float_value(
                    "lexical.maxDistinctiveDfRatio", 0.05, context=context
                )
            ),
        )
        distinctive = {index for index, value in enumerate(df) if 0 < value <= cutoff}
        ranked: list[tuple[float, str, float, int]] = []
        for doc_index, matched in enumerate(doc_matches):
            if not matched or not any(i in distinctive for i in matched):
                continue
            matched_idf = sum(idf[i] * compiled[i][1] for i in matched)
            matched_raw = sum(
                idf[i] * compiled[i][1] for i in matched if not compiled[i][2]
            )
            ratio_raw = matched_raw / raw_total if raw_total else 0.0
            ratio_all = matched_idf / all_total if all_total else 0.0
            ratio = max(ratio_raw, ratio_all)
            max_score = tuning.float_value("lexical.maxScore", 0.60, context=context)
            base_score = tuning.float_value("lexical.baseScore", 0.40, context=context)
            score_span = tuning.float_value("lexical.scoreSpan", 0.20, context=context)
            score = min(max_score, base_score + score_span * ratio)
            ranked.append((matched_idf, docs[doc_index][0], score, doc_index))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        items: list[RetrievedItem] = []
        hidden = 0
        for _, _, score, doc_index in ranked:
            node_id, layer, status, title, raw_meta, _ = docs[doc_index]
            meta: dict[str, Any] = {}
            if raw_meta:
                try:
                    parsed = json.loads(raw_meta)
                    if isinstance(parsed, dict):
                        meta = parsed
                except (TypeError, ValueError):
                    meta = {}
            if not metadata_visible(meta, scope_filter) or not visible_to(
                meta,
                reader_agent,
                reader=current_principal(),
                scope_filter=scope_filter,
            ):
                hidden += 1
                continue
            fact = str(meta.get("fact") or "")
            content = fact or title
            extra: dict[str, Any] = {}
            meta_context = str(meta.get("context") or "")
            if meta_context:
                extra["context"] = meta_context
            metadata: dict[str, Any] = {
                key: meta[key] for key in ("tags", "confidence") if key in meta
            }
            metadata["status"] = status
            extra["metadata"] = metadata
            episode = str(meta.get("episode_id") or "").strip()
            if episode:
                extra["episode_id"] = episode
            extra["lexical_match"] = True
            extra.update(row_dimensions(meta, content))
            items.append(
                RetrievedItem(
                    id=node_id,
                    kind="memory",
                    score=round(float(score), 4),
                    score_kind="lexical",
                    content=content,
                    layer=layer,
                    match_kind="lexical",
                    extra=extra,
                )
            )
            if len(items) >= limit:
                break
        return ArmResult(
            name=self.name,
            items=items,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            stats={
                "scanned": len(docs),
                "matched": len(ranked),
                "hidden": hidden,
                "kept": len(items),
            },
        )
