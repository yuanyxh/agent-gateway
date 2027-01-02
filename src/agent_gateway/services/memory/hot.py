"""Hot/cold memory operations for the MCP server.

Contains the mem0 hot-layer lifecycle, the cold-layer search, heat/contradiction
bookkeeping, and the memory tool handlers. server.py keeps the entry point,
project/websearch tools, and the HTTP endpoints; the few functions it still
calls are exported without the leading underscore.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import math
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, cast

from agent_gateway.llm import client as llm_client
from agent_gateway.core import config, prompt_loader
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.observability import Event
from agent_gateway.core.memory_lifecycle import (
    OWNER_AGENT_FIELD,
    VISIBILITY_FIELD,
)
from agent_gateway.core.scope import (
    OWNER_SCOPE_FIELD,
    SCOPE_FIELD,
    VISIBILITY_SCOPE_FIELD,
    current_principal,
    current_scope_filter,
    metadata_visible,
    metadata_writable,
    scope_filter_for_context,
)
from agent_gateway.services.memory.dimensions import (
    INTERACTION_TYPES,
    MEMORY_ROLES,
    MEMORY_TASK_TYPES,
    dimension_text,
    enum_value,
    language_of,
)
from agent_gateway.core.settings import (
    ARCHIVED_AT_FIELD,
    DELETED_AT_FIELD,
    DISPUTED_AT_FIELD,
    EPISODE_FIELD,
    ERR_HOT_LAYER_NOT_READY,
    PROCESSED_FIELD,
    PROCESSED_MAX_BIT,
    PROCESSED_RETIRED_MASK,
    REVISION_FIELD,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_FIELD,
    STATUS_SUPERSEDED,
    SUPERSEDED_AT_FIELD,
    SUPERSEDED_BY_FIELD,
    SUPERSES_FIELD,
    MemoryTuning,
    StorageLayout,
    SummarySettings,
    err_bit_out_of_range,
)
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.core.embedder import PooledEmbedder, embed_query
from agent_gateway.core.runtime_state import (
    get_hot_memory as _runtime_get_hot_memory,
    set_hot_memory,
)
from agent_gateway.services.memory import anchor_facts as memory_anchor_facts
from agent_gateway.services.memory import anchors as memory_anchors
from agent_gateway.services.memory import archive as memory_archive
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import project_infer
from agent_gateway.services.memory import projection as memory_projection
from agent_gateway.services.storage.backend_ports import (
    memory_store_port as memory_store,
)
from agent_gateway.services.memory import write_sync
from agent_gateway.services.retrieval.arms.recall import (  # noqa: F401
    dense_vector as _dense_vector,
    dot as _dot,
    project_hot_result as _project_hot_result,
)
from agent_gateway.services.retrieval.text.analyzer import split_terms
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.backend_ports import (
    BackendEmbedder,
    BackendMemoryStore,
    BackendOutbox,
    BackendVectorIndex,
)

logger = setup_logging("server")
_wait_for = asyncio.wait_for
CONSISTENCY_TOTAL_BUDGET_S = 120.0
CONSISTENCY_BATCH_TIMEOUT_S = 60.0

get_hot_memory: Callable[[], Any] = _runtime_get_hot_memory


def _cold_client() -> Any:
    port = cast(
        BackendVectorIndex,
        create_local_storage(_resolve_context()).get("VectorIndex"),
    )
    return port.backend_client()


def _backend_sparse_embedder(cache_dir: str) -> Any:
    embedder = cast(
        BackendEmbedder,
        create_local_storage(_resolve_context()).get("Embedder"),
    )
    return embedder.sparse_embedder(model_name="Qdrant/bm25", cache_dir=cache_dir)


_MERGE_TASKS: set[asyncio.Task[Any]] = set()


def _patch_mem0_fastembed() -> None:
    """Monkey-patch mem0's FastEmbedEmbedding to enable memory-optimization parameters.

    The original mem0 implementation passes only model_name to TextEmbedding, missing
    optimization parameters like cache_dir/threads/providers. Here we replace the init
    logic directly, skipping the waste of creating the original TextEmbedding and then
    rebuilding it.
    """
    try:
        from mem0.embeddings.fastembed import FastEmbedEmbedding
        from mem0.embeddings.base import EmbeddingBase

        def _optimized_init(self: Any, config: Any = None) -> None:
            # Call EmbeddingBase.__init__ directly to set config, skipping the
            # unoptimized TextEmbedding creation in FastEmbedEmbedding's original init
            EmbeddingBase.__init__(self, config)
            layout = _layout_from_mem0_config(self.config)
            self.config.model = self.config.model or layout.embedder_model
            # Borrow the shared model so mem0 does not hold a second ~1GB copy.
            self.dense_model = PooledEmbedder(layout.embedder_dims, layout)
            if not self.config.embedding_dims:
                self.config.embedding_dims = self.dense_model.embedding_size

        def _optimized_embed(self: Any, text: Any, memory_action: Any = None) -> Any:
            normalized = str(text).replace("\n", " ")
            if memory_action in ("search", "query"):
                layout = getattr(getattr(self, "dense_model", None), "_layout", None)
                cached = (
                    embed_query(normalized, layout)
                    if layout is not None
                    else embed_query(normalized)
                )
                if cached is None:
                    raise RuntimeError("embedder returned no vector")
                return cached.tolist()
            vectors = list(self.dense_model.embed([normalized], action=memory_action))
            if not vectors:
                raise RuntimeError("embedder returned no vector")
            vector = vectors[0]
            return vector.tolist() if hasattr(vector, "tolist") else list(vector)

        FastEmbedEmbedding.embed = _optimized_embed

        FastEmbedEmbedding.__init__ = _optimized_init
        logger.info("Patched mem0 FastEmbedEmbedding with memory-optimized config")
    except ImportError:
        pass
    try:
        from mem0.vector_stores.qdrant import Qdrant as Mem0Qdrant

        if not getattr(Mem0Qdrant.create_col, "_agent_gateway_alias_aware", False):
            original_create_col = Mem0Qdrant.create_col

            def _alias_aware_create_col(self: Any, *args: Any, **kwargs: Any) -> Any:
                client: Any = getattr(self, "client", None)
                name = str(getattr(self, "collection_name", "") or "")
                exists = False
                checker = getattr(client, "collection_exists", None)
                if callable(checker) and name:
                    try:
                        exists = bool(checker(name))
                    except Exception:
                        exists = False
                if not exists:
                    return original_create_col(self, *args, **kwargs)
                try:
                    info = client.get_collection(name)
                    sparse_cfg = getattr(
                        getattr(getattr(info, "config", None), "params", None),
                        "sparse_vectors",
                        None,
                    )
                    self._has_bm25_slot = bool(sparse_cfg and "bm25" in sparse_cfg)
                    if not self._has_bm25_slot:
                        logger.warning(
                            f"Collection '{name}' predates v3 hybrid search (no 'bm25' sparse slot). "
                            "BM25 keyword scoring will be disabled for this collection; semantic search works normally."
                        )
                    self._create_filter_indexes()
                    return None
                except Exception as exc:
                    logger.warning(
                        f"mem0 collection '{name}' exists check failed ({exc}); retrying create"
                    )
                    return original_create_col(self, *args, **kwargs)

            setattr(_alias_aware_create_col, "_agent_gateway_alias_aware", True)
            Mem0Qdrant.create_col = _alias_aware_create_col

        if not getattr(
            Mem0Qdrant._get_bm25_encoder, "_agent_gateway_cache_aware", False
        ):

            def _cache_aware_get_bm25_encoder(self: Any) -> Any:
                if self._bm25_encoder is None:
                    try:
                        cache_dir = _layout(_resolve_context()).fastembed_cache_dir
                        self._bm25_encoder = _backend_sparse_embedder(cache_dir)
                        logger.info(f"BM25 encoder loaded (cache={cache_dir})")
                    except ImportError:
                        logger.warning(
                            "fastembed not installed - BM25 keyword search disabled."
                        )
                        self._bm25_encoder = False
                    except Exception as e:  # noqa: BLE001 - BM25 is optional
                        logger.warning(f"Failed to load BM25 encoder: {e}")
                        self._bm25_encoder = False
                return self._bm25_encoder if self._bm25_encoder is not False else None

            setattr(_cache_aware_get_bm25_encoder, "_agent_gateway_cache_aware", True)
            Mem0Qdrant._get_bm25_encoder = _cache_aware_get_bm25_encoder
    except ImportError:
        pass


_patch_mem0_fastembed()


def _resolve_context(context: TenantContext | None = None) -> TenantContext:
    if context is not None:
        return context
    bound = current_tenant_context()
    return bound if bound is not None else TenantContext.default_local()


def _layout(context: TenantContext | None = None) -> StorageLayout:
    return StorageLayout.from_config(_resolve_context(context))


def _tuning(context: TenantContext | None = None) -> MemoryTuning:
    return MemoryTuning.from_config(_resolve_context(context))


def _summary(context: TenantContext | None = None) -> SummarySettings:
    return SummarySettings.from_config(_resolve_context(context))


def _user_id(context: TenantContext | None = None) -> str:
    return config.gateway_user_id(_resolve_context(context))


def _layout_from_mem0_config(mem0_config: Any) -> StorageLayout:
    from dataclasses import replace

    from agent_gateway.core.models import model_spec

    model = str(getattr(mem0_config, "model", "") or "")
    dims = int(getattr(mem0_config, "embedding_dims", 0) or 0)
    kwargs = getattr(mem0_config, "model_kwargs", {}) or {}
    cache = str(kwargs.get("cache_dir") or "") if isinstance(kwargs, dict) else ""
    if model and dims and cache:
        base = _layout(None)
        return replace(
            base,
            embedder_model=model,
            embedder_dims=dims,
            embedder_spec=model_spec(model, dims),
            fastembed_cache_dir=cache,
        )
    return _layout(None)


def build_mem0_config(
    layout: StorageLayout,
    summary: SummarySettings,
    embedder: Any | None = None,
) -> dict[str, Any]:
    model = layout.embedder_model
    dims = layout.embedder_dims
    cache_dir = layout.fastembed_cache_dir
    if embedder is not None:
        model = str(getattr(embedder, "embedder_model", model) or model)
        dims = int(getattr(embedder, "embedder_dims", dims) or dims)
        cache_dir = str(
            getattr(embedder, "fastembed_cache_dir", cache_dir) or cache_dir
        )
    vector_config: dict[str, Any] = {
        "collection_name": layout.hot_collection,
        "embedding_model_dims": dims,
    }
    if layout.qdrant_url:
        vector_config["url"] = layout.qdrant_url
        if layout.qdrant_api_key:
            vector_config["api_key"] = layout.qdrant_api_key
    else:
        vector_config["path"] = layout.mem0_qdrant_path
        vector_config["on_disk"] = True
    return {
        "vector_store": {
            "provider": "qdrant",
            "config": vector_config,
        },
        "llm": {
            "provider": "openai",
            "config": {
                "model": summary.model,
                "openai_base_url": summary.base_url,
                # mem0 builds an OpenAI SDK client eagerly and rejects an empty
                # key. Memory writes use infer=False, so this LLM client is not
                # called; the placeholder only satisfies construction.
                "api_key": "local-model-proxy",
                "temperature": summary.temperature,
            },
        },
        "embedder": {
            "provider": "fastembed",
            "config": {
                "model": model,
                "embedding_dims": dims,
                "model_kwargs": {"cache_dir": cache_dir},
            },
        },
    }


_hot_runtime_failures: dict[str, int] = {}

_hot_last_init_attempts: dict[str, float] = {}

_hot_ensure_locks: dict[str, asyncio.Lock] = {}


def _hot_state_key(context: TenantContext) -> str:
    return f"{context.tenant_id}\0{context.root}\0{context.user_id}"


def reset_hot_init_state(context: TenantContext | None = None) -> None:
    key = _hot_state_key(_resolve_context(context))
    _hot_runtime_failures.pop(key, None)
    _hot_last_init_attempts.pop(key, None)


def _hot_retry_delay(attempt: int, context: TenantContext | None = None) -> float:
    """Exponential backoff capped so a held lock never stalls startup."""
    tuning = _tuning(context)
    return min(tuning.hot_init_retry_base * (2**attempt), tuning.hot_init_retry_max)


def _init_hot_memory(
    context: TenantContext | None = None,
    *,
    layout: StorageLayout | None = None,
    summary: SummarySettings | None = None,
) -> bool:
    ctx = _resolve_context(context)
    resolved_layout = layout or _layout(ctx)
    resolved_summary = summary or _summary(ctx)
    tuning = _tuning(ctx)
    mem0_config = build_mem0_config(resolved_layout, resolved_summary)
    # mem0's built-in PostHog telemetry blocks initialization, so force-disable it
    try:
        import posthog

        posthog.disabled = True
    except ImportError:
        pass
    logger.info(
        f"Mem0 telemetry disabled (MEM0_TELEMETRY={os.environ.get('MEM0_TELEMETRY')}), "
        "PostHog network calls will be skipped"
    )
    for attempt in range(tuning.hot_init_max_retries):
        try:
            port = cast(
                BackendMemoryStore,
                create_local_storage(ctx).get("MemoryStore"),
            )
            set_hot_memory(port.init_hot_memory(mem0_config))
            logger.info("Mem0 (hot layer) initialized")
            return True
        except Exception as e:
            logger.warning(
                f"Hot layer init attempt {attempt + 1}/{tuning.hot_init_max_retries} failed: {e}"
            )
            if attempt < tuning.hot_init_max_retries - 1:
                time.sleep(_hot_retry_delay(attempt, ctx))
    logger.error(
        f"Hot layer init failed after {tuning.hot_init_max_retries} attempts "
        f"(qdrant_path={resolved_layout.mem0_qdrant_path})"
    )
    return False


async def ensure_hot_memory(context: TenantContext | None = None) -> bool:
    if get_hot_memory() is not None:
        return True
    ctx = _resolve_context(context)
    key = _hot_state_key(ctx)
    tuning = _tuning(ctx)
    now = time.time()
    if now - _hot_last_init_attempts.get(key, 0.0) < tuning.hot_init_runtime_cooldown:
        return False
    lock = _hot_ensure_locks.setdefault(key, asyncio.Lock())
    async with lock:
        if get_hot_memory() is not None:
            return True
        if (
            time.time() - _hot_last_init_attempts.get(key, 0.0)
            < tuning.hot_init_runtime_cooldown
        ):
            return False
        _hot_last_init_attempts[key] = time.time()
        success = _init_hot_memory(ctx)
    if success:
        _hot_runtime_failures[key] = 0
        return True
    failures = _hot_runtime_failures.get(key, 0) + 1
    _hot_runtime_failures[key] = failures
    logger.error(
        f"Hot layer runtime recovery failed "
        f"({failures}/{tuning.hot_init_max_runtime_failures}) tenant={ctx.tenant_id}"
    )
    if failures >= tuning.hot_init_max_runtime_failures:
        fail_msg = (
            f"[{datetime.now().isoformat()}] HOT LAYER FATAL: {failures} "
            f"consecutive init failures tenant={ctx.tenant_id}"
        )
        logger.critical(fail_msg)
    return False


_note_needles = split_terms


def _new_episode_id() -> str:
    return f"ep_{datetime.now():%Y%m%d}_{uuid.uuid4().hex[:8]}"


def _episode_size(episode_id: str) -> int:
    """Active member count; a failed count returns 0 so writes are never blocked."""
    if not episode_id or not get_hot_memory():
        return 0
    vector_store = get_hot_memory().vector_store
    try:
        result = vector_store.client.count(
            collection_name=vector_store.collection_name,
            count_filter=Filter(
                must=[
                    FieldCondition(
                        key=EPISODE_FIELD,
                        match=MatchValue(value=episode_id),
                    )
                ],
                must_not=[
                    FieldCondition(
                        key=STATUS_FIELD,
                        match=MatchAny(any=[STATUS_SUPERSEDED, STATUS_DELETED]),
                    ),
                    FieldCondition(key="archived", match=MatchValue(value=True)),
                ],
            ),
            exact=False,
        )
        return int(result.count)
    except Exception as e:
        logger.warning(f"Episode size check failed: {e}")
        return 0


def _read_memory_row(memory_id: str) -> tuple[dict[str, Any] | None, bool]:
    hot = get_hot_memory()
    if hot is None:
        return None, False
    try:
        row = hot.get(memory_id)
    except Exception:
        row = None
    if row:
        return row, False
    payload = memory_archive.get_archived_payload(hot, memory_id)
    if payload is None:
        return None, False
    return memory_archive.row_from_payload(memory_id, payload), True


def _inherit_episode_id(
    supersedes: list[str],
    similar: list[dict[str, Any]],
    context: TenantContext | None = None,
) -> str:
    """Reuse the target's group, then the majority group among close memories."""
    tuning = _tuning(context)
    for sid in supersedes:
        try:
            row, _ = _read_memory_row(sid)
            meta = (row or {}).get("metadata") or {}
            if row and not metadata_visible(
                meta,
                current_scope_filter()
                or scope_filter_for_context(_resolve_context(context)),
            ):
                meta = {}
        except Exception:
            meta = {}
        inherited = str(meta.get(EPISODE_FIELD) or "").strip()
        if inherited and _episode_size(inherited) < tuning.episode_max_group_size:
            return inherited
    votes: dict[str, int] = {}
    best: dict[str, float] = {}
    for row in similar:
        score = float(row.get("score") or 0.0)
        if score < tuning.episode_inherit_similarity:
            continue
        episode = str(row.get("episode_id") or "").strip()
        if not episode:
            continue
        votes[episode] = votes.get(episode, 0) + 1
        best[episode] = max(best.get(episode, 0.0), score)
    for episode in sorted(votes, key=lambda key: (-votes[key], -best[key])):
        if _episode_size(episode) < tuning.episode_max_group_size:
            return episode
    return _new_episode_id()


def _cold_episode_id(
    source_memory_ids: list[str],
    explicit: str = "",
    content_vec: list[float] | None = None,
    context: TenantContext | None = None,
) -> str:
    """Closest source memory's episode; majority is the vector-less fallback."""
    tuning = _tuning(context)
    explicit = str(explicit or "").strip()
    if explicit:
        return explicit
    hot = get_hot_memory()
    if not source_memory_ids or hot is None:
        return _new_episode_id()
    try:
        points = hot.vector_store.client.retrieve(
            collection_name=hot.vector_store.collection_name,
            ids=list(source_memory_ids)[: tuning.episode_cold_lookup_limit],
            with_payload=True,
            with_vectors=content_vec is not None,
        )
    except Exception as e:
        logger.warning(f"Cold episode lookup failed: {e}")
        return _new_episode_id()
    tally: dict[str, int] = {}
    closest, closest_score = "", -1.0
    for point in points:
        payload = point.payload or {}
        if not metadata_visible(
            payload, scope_filter_for_context(_resolve_context(context))
        ):
            continue
        episode_id = str(payload.get(EPISODE_FIELD) or "").strip()
        if not episode_id:
            continue
        tally[episode_id] = tally.get(episode_id, 0) + 1
        if content_vec is not None:
            vector = _dense_vector(getattr(point, "vector", None))
            if vector:
                score = _dot(content_vec, vector)
                if score > closest_score:
                    closest, closest_score = episode_id, score
    if content_vec is not None:
        if closest and closest_score >= tuning.episode_cold_min_similarity:
            return closest
        return _new_episode_id()
    if not tally:
        return _new_episode_id()
    return max(tally, key=lambda key: tally[key])


def _importance(value: Any) -> int:
    """Clamp to the published 1-10 scale; a missing value takes the midpoint."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 5
    return max(1, min(number, 10))


def _level(value: Any) -> int:
    """Consolidation depth; zero means a first-level summary."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _dimensions_of(src: dict[str, Any]) -> dict[str, str]:
    """Normalized dimension values; the single place a write is validated."""
    source_files = [str(path) for path in (src.get("source_files") or []) if path]
    project = dimension_text(src.get("project")) or project_infer.infer_project(
        source_files
    )
    single = project_infer.single_source_project(source_files)
    if project and single and project != single:
        logger.warning(
            "project mismatch: explicit=%r inferred=%r from single-source files",
            project,
            single,
        )
    return {
        "project": project,
        "subsystem": dimension_text(src.get("subsystem")),
        "task": dimension_text(src.get("task")),
        "task_type": enum_value(src.get("task_type"), MEMORY_TASK_TYPES),
        "ticket": dimension_text(src.get("ticket")),
        "language": language_of(src.get("language"), src.get("content")),
        "interaction": enum_value(src.get("interaction"), INTERACTION_TYPES),
        "session_id": dimension_text(src.get("session_id")),
        "narrative_role": enum_value(src.get("role"), MEMORY_ROLES),
    }


def _effective_agent_id(raw: Any, context: TenantContext | None = None) -> str:
    argued = str(raw or "unknown")
    principal = current_principal()
    if (
        principal is not None
        and principal.tenant_id == _resolve_context(context).tenant_id
    ):
        if principal.mode == "jwt":
            return principal.agent_id or "unknown"
        if argued != "unknown":
            from agent_gateway.core.conventions import format_utc_timestamp

            logger.warning(
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": "agent_id_unverified",
                        "event": "agent_id_unverified",
                        "tenant_id": principal.tenant_id,
                        "agent_id": argued,
                    },
                    ensure_ascii=False,
                )
            )
    return argued


def _write_scope_ids(context: TenantContext | None = None) -> tuple[str, str]:
    ctx = _resolve_context(context)
    sf = current_scope_filter()
    if sf is not None:
        active = sf.active_scope_id
    else:
        from agent_gateway.core.scope import request_scope_id

        active = request_scope_id(ctx)
    if not active:
        return "", ""
    return active, active


def _build_metadata(
    src: dict[str, Any], now_iso: str, context: TenantContext | None = None
) -> dict[str, Any]:
    tuning = _tuning(context)
    owner_scope, visibility_scope = _write_scope_ids(context)
    return {
        # mem0 owns the agent scope; identity keys in metadata are dropped, so the
        # owner is mirrored under a non-identity key for read-side filtering.
        OWNER_AGENT_FIELD: _effective_agent_id(src.get("agent_id"), context),
        VISIBILITY_FIELD: src.get("visibility", "all"),
        OWNER_SCOPE_FIELD: owner_scope,
        VISIBILITY_SCOPE_FIELD: visibility_scope,
        SCOPE_FIELD: owner_scope,
        "tags": src.get("tags", []),
        EPISODE_FIELD: str(src.get("episode_id") or ""),
        "confidence": src.get("confidence", 1.0),
        "heat_score": tuning.default_heat_score,
        "last_accessed_at": now_iso,
        "access_count": 0,
        "archived": False,
        STATUS_FIELD: STATUS_ACTIVE,
        SUPERSEDED_BY_FIELD: "",
        REVISION_FIELD: 1,
        # Processed bitmask: bit0=summarized, bit1=retired (see server_constants)
        PROCESSED_FIELD: 0,
        # Content and context live in separate fields so a response never echoes the
        # embedded text back as if it were the fact.
        "fact": str(src.get("content") or ""),
        "context": str(src.get("context") or ""),
        # Dimensions are explicit values; the service never infers them from text.
        **_dimensions_of(src),
        "type": str(src.get("type") or ""),
        "source_files": src.get("source_files") or [],
        "source_url": str(src.get("source_url") or ""),
        "importance": _importance(src.get("importance")),
        "importance_source": memory_projection.importance_source(
            {
                "importance": _importance(src.get("importance")),
                "importance_source": src.get("importance_source")
                or ("scored" if src.get("importance") is not None else ""),
            }
        ),
        "protected": bool(src.get("protected", False)),
        "level": _level(src.get("level")),
        # Set by the consolidation pass so its own output never feeds the next round.
        "generated_by": str(src.get("generated_by") or ""),
    }


def _memory_status(meta: dict[str, Any] | None) -> str:
    """Lifecycle status; legacy entries without the field count as active."""
    return str((meta or {}).get(STATUS_FIELD) or STATUS_ACTIVE)


def _active_similar(
    content: str,
    agent_id: str = "unknown",
    visibility: str = "all",
    context: TenantContext | None = None,
) -> list[dict[str, Any]]:
    """Active hot memories closest to `content`. Search failure never blocks a write."""
    if not get_hot_memory():
        return []
    tuning = _tuning(context)
    try:
        raw = get_hot_memory().search(
            content,
            top_k=tuning.dedupe_top_k,
            threshold=0.0,
            filters={"user_id": _user_id(context)},
            explain=True,
        )
    except Exception as e:
        logger.warning(f"Hot dedupe search failed: {e}")
        return []
    rows = raw if isinstance(raw, list) else raw.get("results", [])
    content_hash = hashlib.md5(content.encode("utf-8")).hexdigest()
    similar = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        if _memory_status(r.get("metadata")) != STATUS_ACTIVE:
            continue
        details = r.get("score_details") or {}
        score = details.get("semantic_score")
        if score is None:
            score = r.get("score") or 0
        if r.get("hash") == content_hash:
            score = 1.0
        meta = r.get("metadata") or {}
        # Dedupe only within the same scope: folding a private write into a public
        # row (or the reverse) would silently change who can read the fact.
        row_visibility = str(meta.get(VISIBILITY_FIELD) or "all")
        if row_visibility != visibility:
            continue
        scope_filter = scope_filter_for_context(_resolve_context(context))
        if meta.get(OWNER_SCOPE_FIELD) or meta.get(VISIBILITY_SCOPE_FIELD):
            active_scope = scope_filter.active_scope_id
            if str(meta.get(OWNER_SCOPE_FIELD) or "") != active_scope:
                continue
        if not metadata_visible(meta, scope_filter):
            continue
        if visibility != "all":
            row_owner = str(meta.get(OWNER_AGENT_FIELD) or "unknown")
            if row_owner != agent_id:
                continue
        text = str(r.get("memory") or r.get("content") or "")
        similar.append(
            {
                "id": r["id"],
                "content": text[:117] + "..." if len(text) > 120 else text,
                "score": round(float(score), 3),
                "episode_id": str(meta.get(EPISODE_FIELD) or "").strip(),
                "fact": str(meta.get("fact") or ""),
                "context": str(meta.get("context") or ""),
            }
        )
    return similar


_HOT_IDENTITY_KEYS = frozenset({"user_id", "agent_id", "run_id", "actor_id"})


def _update_metadata(memory_id: str, meta: dict[str, Any]) -> bool:
    """Patch payload in place; mem0 update would re-embed the stored text."""
    hot = get_hot_memory()
    if not hot:
        return False
    try:
        store = getattr(hot, "vector_store", None)
        if store is None:
            return False
        existing = store.get(vector_id=memory_id)
        if existing is None:
            return False
        clean = {
            key: value for key, value in meta.items() if key not in _HOT_IDENTITY_KEYS
        }
        clean["updated_at"] = datetime.now(timezone.utc).isoformat()
        store.client.set_payload(
            collection_name=store.collection_name,
            payload=clean,
            points=[memory_id],
        )
        return True
    except Exception as e:
        logger.warning(f"Metadata update failed for {memory_id}: {e}")
        return False


def _touch_hot_access(results: list[dict[str, Any]]) -> None:
    """Bump access counters for the rows a caller actually saw.

    Keep this off the ranking path: the value is read on the next query.
    """
    hot = get_hot_memory()
    if hot is None or not results:
        return
    now = datetime.now().isoformat()
    for row in results:
        if row.get("layer") != "hot":
            continue
        memory_id = str(row.get("id") or "")
        if not memory_id:
            continue
        try:
            current = hot.get(memory_id) or {}
            meta = dict(current.get("metadata") or {})
            if not meta:
                continue
            bound_filter = current_scope_filter()
            if bound_filter is not None and not metadata_writable(meta, bound_filter):
                continue
            meta["access_count"] = int(meta.get("access_count", 0) or 0) + 1
            meta["last_accessed_at"] = now
            _update_metadata(memory_id, meta)
        except Exception as e:  # noqa: BLE001 - never fail a recall on bookkeeping
            logger.warning(f"[recall] access touch failed for {memory_id}: {e}")


def _row_visible(meta: dict[str, Any], context: TenantContext | None = None) -> bool:
    scope_filter = current_scope_filter() or scope_filter_for_context(
        _resolve_context(context)
    )
    return metadata_visible(meta, scope_filter)


def _mark_superseded(
    old_ids: list[str],
    new_id: str,
    now_iso: str,
    *,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> tuple[list[str], list[str]]:
    """Soft-retire old memories: keep content and bit0, set status plus the retired bit."""
    done: list[str] = []
    failed: list[str] = []
    intents: dict[str, write_sync.WriteIntent] = {}
    try:
        sync = cast(
            BackendOutbox,
            create_local_storage(_resolve_context(context)).get("Outbox"),
        ).backend_sync_store(context)
    except Exception as e:  # noqa: BLE001 - fail visible when outbox is unavailable
        logger.warning(f"[projection] outbox unavailable for supersede: {e}")
        return [], list(old_ids)
    for sid in old_ids:
        old, in_archive = _read_memory_row(sid)
        bound_filter = current_scope_filter() or scope_filter_for_context(
            _resolve_context(context)
        )
        if not old or not metadata_writable(old.get("metadata") or {}, bound_filter):
            failed.append(sid)
            continue
        meta = dict(old.get("metadata") or {})
        meta[STATUS_FIELD] = STATUS_SUPERSEDED
        meta[SUPERSEDED_BY_FIELD] = new_id
        meta[SUPERSEDED_AT_FIELD] = now_iso
        meta[PROCESSED_FIELD] = (
            int(meta.get(PROCESSED_FIELD, 0) or 0) | PROCESSED_RETIRED_MASK
        )
        try:
            intent = write_sync.begin(
                context,
                "hot",
                sid,
                "status",
                payload={
                    "node_id": sid,
                    "status": STATUS_SUPERSEDED,
                    "superseded_by": new_id,
                },
                store=sync,
            )
        except Exception as e:  # noqa: BLE001 - intent failure rejects primary
            logger.warning(f"[projection] intent failed for supersede {sid}: {e}")
            failed.append(sid)
            continue
        if in_archive:
            ok = memory_archive.update_archived_payload(get_hot_memory(), sid, meta)
        else:
            ok = _update_metadata(sid, meta)
        if ok:
            done.append(sid)
            intents[sid] = intent
        else:
            write_sync.fail(intent, "primary status update failed")
            failed.append(sid)
    if done:
        try:
            call_kwargs: dict[str, Any] = {
                "superseded_by": new_id,
                "db_path": db_path,
            }
            if context is not None:
                call_kwargs["context"] = context
            memory_link.record_hot_status(done, STATUS_SUPERSEDED, **call_kwargs)
        except Exception as e:  # noqa: BLE001 - keep outbox for retry
            logger.warning(f"[projection] supersede projection deferred: {e}")
            for sid in done:
                write_sync.fail(intents[sid], e)
        else:
            for sid in done:
                write_sync.ack(intents[sid])
        try:
            memory_entities.reconcile_superseded_memories(
                done,
                db_path=db_path,
                now=now_iso,
                reason="superseded",
            )
        except Exception as e:  # noqa: BLE001 - side index must not fail the write
            logger.warning(f"[graph] superseded reconcile failed: {e}")
            memory_entities.record_pending_reconcile(
                done, reason="superseded", db_path=db_path
            )
    return done, failed


def _node_metadata_dict(node: dict[str, Any] | None) -> dict[str, Any]:
    raw = (node or {}).get("metadata")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _cold_target_from_node(node: dict[str, Any], original_id: str) -> dict[str, Any]:
    meta = _node_metadata_dict(node)
    point_id = str(meta.get("point_id") or meta.get("legacy_id") or "")
    if not point_id and not original_id.startswith("cold:"):
        point_id = original_id
    return {
        "node_id": str(node.get("node_id") or ""),
        "point_id": point_id,
        "metadata": meta,
        "original_id": original_id,
    }


def _mark_cold_superseded(
    targets: list[dict[str, Any]],
    new_id: str,
    now_iso: str,
    *,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> tuple[list[str], list[str]]:
    """Retire cold points: Qdrant payload status plus graph projection."""
    if not targets:
        return [], []
    done: list[str] = []
    failed: list[str] = []
    done_nodes: list[str] = []
    qdrant = _cold_client()
    if qdrant is None:
        return [], [str(t.get("original_id") or t["node_id"]) for t in targets]
    layout = _layout(context)
    bound_filter = current_scope_filter() or scope_filter_for_context(
        _resolve_context(context)
    )
    ctx = _resolve_context(context)
    for target in targets:
        original_id = str(target.get("original_id") or target["node_id"])
        node_id = str(target["node_id"])
        meta = target.get("metadata") or {}
        point_id = str(target.get("point_id") or meta.get("point_id") or "")
        if not point_id or not metadata_writable(meta, bound_filter):
            failed.append(original_id)
            continue
        processed = int(meta.get(PROCESSED_FIELD, 0) or 0) | PROCESSED_RETIRED_MASK
        try:
            intent = write_sync.begin(
                context,
                "cold",
                point_id,
                "status",
                payload={
                    "point_id": point_id,
                    "node_id": node_id,
                    "status": STATUS_SUPERSEDED,
                    "superseded_by": new_id,
                },
            )
        except Exception as e:  # noqa: BLE001 - reject when outbox is unavailable
            logger.warning(f"[projection] cold supersede intent failed: {e}")
            failed.append(original_id)
            continue
        try:
            qdrant.set_payload(
                collection_name=layout.cold_collection,
                payload={
                    STATUS_FIELD: STATUS_SUPERSEDED,
                    SUPERSEDED_BY_FIELD: new_id,
                    SUPERSEDED_AT_FIELD: now_iso,
                    PROCESSED_FIELD: processed,
                },
                points=[point_id],
            )
        except Exception as e:  # noqa: BLE001 - fail visible per target
            write_sync.fail(intent, e)
            logger.warning(
                f"[memory] cold supersede payload failed for {point_id}: {e}"
            )
            failed.append(original_id)
            continue
        try:
            updated = memory_store.set_status(
                node_id, STATUS_SUPERSEDED, db_path=db_path
            )
            record = memory_projection.project_status(
                ctx,
                "cold",
                node_id,
                STATUS_SUPERSEDED,
                superseded_by=new_id,
                generation=intent.generation,
            )
            applied = memory_projection.apply_record(ctx, record, db_path=db_path)
            if not updated or not applied:
                raise RuntimeError("cold supersede graph update rejected")
        except Exception as e:  # noqa: BLE001 - outbox retries from primary payload
            write_sync.fail(intent, e)
            logger.warning(
                f"[memory] cold supersede projection failed for {node_id}: {e}"
            )
            failed.append(original_id)
            continue
        write_sync.ack(intent)
        done.append(original_id)
        done_nodes.append(node_id)
    if done_nodes:
        try:
            memory_entities.reconcile_superseded_memories(
                done_nodes, db_path=db_path, now=now_iso, reason="superseded"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[graph] cold superseded reconcile failed: {e}")
            memory_entities.record_pending_reconcile(
                done_nodes, reason="superseded", db_path=db_path
            )
    return done, failed


def _resolve_supersede_canonical(
    target_ids: list[str],
    *,
    db_path: str | None = None,
) -> list[str]:
    """Graph node ids for resolvable targets; unresolved ids stay out of edges."""
    canonical: list[str] = []
    for sid in target_ids:
        if not sid:
            continue
        row, _ = _read_memory_row(sid)
        if row is not None:
            if sid not in canonical:
                canonical.append(sid)
            continue
        node = memory_store.get_node(sid, db_path=db_path)
        if node is None:
            node = memory_store.find_node_by_point_id(sid, db_path=db_path)
        node_id = str((node or {}).get("node_id") or "")
        if node_id and node_id not in canonical:
            canonical.append(node_id)
    return canonical


def _supersede_target_ids(
    target_ids: list[str],
    new_id: str,
    now_iso: str,
    *,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Retire targets across hot, archive and cold; return caller ids and canonical node ids."""
    if not target_ids:
        return [], [], []
    done: list[str] = []
    failed: list[str] = []
    canonical_done: list[str] = []
    hot_ids: list[str] = []
    cold_targets: list[dict[str, Any]] = []
    hot_original_of: dict[str, str] = {}
    seen_hot: set[str] = set()
    seen_cold: set[str] = set()
    for sid in target_ids:
        if not sid:
            continue
        row, _ = _read_memory_row(sid)
        if row is not None:
            if sid not in seen_hot:
                seen_hot.add(sid)
                hot_ids.append(sid)
                hot_original_of.setdefault(sid, sid)
            continue
        node = memory_store.get_node(sid, db_path=db_path)
        if node is None:
            node = memory_store.find_node_by_point_id(sid, db_path=db_path)
        if node is None:
            failed.append(sid)
            continue
        layer = str(node.get("layer") or "")
        node_id = str(node.get("node_id") or "")
        if layer == "hot":
            if node_id and node_id not in seen_hot:
                seen_hot.add(node_id)
                hot_ids.append(node_id)
                hot_original_of.setdefault(node_id, sid)
        elif layer == "cold":
            if node_id and node_id not in seen_cold:
                seen_cold.add(node_id)
                cold_targets.append(_cold_target_from_node(node, sid))
        else:
            failed.append(sid)
    if hot_ids:
        hot_done, hot_failed = _mark_superseded(
            hot_ids, new_id, now_iso, db_path=db_path, context=context
        )
        for hid in hot_done:
            done.append(hot_original_of.get(hid, hid))
            canonical_done.append(hid)
        failed.extend(hot_failed)
        if hot_done:
            _mark_cold_stale(hot_done, context=context)
    if cold_targets:
        cold_original_to_canonical = {
            str(target.get("original_id") or target["node_id"]): str(target["node_id"])
            for target in cold_targets
        }
        cold_done, cold_failed = _mark_cold_superseded(
            cold_targets,
            new_id,
            now_iso,
            db_path=db_path,
            context=context,
        )
        for original_id in cold_done:
            done.append(original_id)
            canonical_done.append(
                cold_original_to_canonical.get(original_id, original_id)
            )
        failed.extend(cold_failed)
    return done, failed, canonical_done


def _mark_cold_stale(
    memory_ids: list[str],
    *,
    require_all_sources: bool = False,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> int:
    """Flag cold summaries derived from these hot memories (best effort)."""
    if not memory_ids or not _cold_client():
        return 0
    from agent_gateway.services.memory import archive as memory_archive

    return memory_archive._mark_cold_stale_for(
        memory_ids,
        _cold_client(),
        require_all_sources=require_all_sources,
        db_path=db_path,
        context=context,
    )


def _embed_text(item: dict[str, Any]) -> str:
    """The text actually embedded: the fact plus its context, so context is searchable."""
    fact = str(item.get("content") or "")
    context_text = str(item.get("context") or "").strip()
    return f"{fact}\nContext: {context_text}" if context_text else fact


def _content_warning(content: str, context: TenantContext | None = None) -> str:
    limit = _tuning(context).memory_max_content_chars
    if limit and len(content) > limit:
        return f"content is {len(content)} chars; keep one fact per memory"
    return ""


def _write_memory(
    item: dict[str, Any],
    now_iso: str,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    """Dedupe, persist one memory, then soft-supersede the ids it replaces."""
    bound = current_scope_filter()
    if bound is not None and not bound.can_write(bound.active_scope_id):
        return {
            "success": False,
            "memory_id": None,
            "layer": "hot",
            "error": "scope_forbidden",
            "error_code": "scope_forbidden",
        }
    tuning = _tuning(context)
    content = item["content"]
    agent_id = _effective_agent_id(item.get("agent_id"), context)
    visibility = str(item.get("visibility") or "all")
    if visibility == "agent-specific" and agent_id == "unknown":
        return {
            "success": False,
            "memory_id": None,
            "layer": "hot",
            "error": "agent-specific memory requires a non-unknown agent_id.",
        }
    content_warning = _content_warning(content, context)
    embed_text = _embed_text(item)
    similar = _active_similar(embed_text, agent_id, visibility, context)
    top = similar[0] if similar else None
    context_text = str(item.get("context") or "").strip()
    supersedes = [str(s) for s in (item.get("supersedes") or []) if s]
    # The same fact written for a different situation is a second memory, not a
    # duplicate: the dedupe key is the fact plus its context.
    different_context = bool(
        top and top.get("fact") == content and top.get("context", "") != context_text
    )

    # Idempotent write: the same fact is already active, so return its id instead of
    # creating a near-duplicate. Explicit supersede targets are still retired.
    if top and top["score"] >= tuning.dedupe_exact_similarity and not different_context:
        old = get_hot_memory().get(top["id"]) or {}
        meta = dict(old.get("metadata") or {})
        changed = False
        requested = str(item.get("episode_id") or "").strip()
        if requested and not top.get("episode_id"):
            meta[EPISODE_FIELD] = requested
            top["episode_id"] = requested
            changed = True
        # A repeated consolidation summary must keep its marker; without it the next
        # pass sees a plain memory and summarizes the same cluster again.
        if item.get("generated_by"):
            meta["generated_by"] = str(item["generated_by"])
            changed = True
        merged_tags = list(meta.get("tags") or [])
        for tag in item.get("tags") or []:
            if tag not in merged_tags:
                merged_tags.append(tag)
                changed = True
        if merged_tags:
            meta["tags"] = merged_tags
        for key in ("fact", "context", "type", "source_files", "source_url"):
            if item.get(key) and not meta.get(key):
                meta[key] = item[key]
                changed = True
        # A repeated write must still attach dimensions the stored copy lacks;
        # otherwise a later recall filter cannot find the fact it just re-sent.
        for key, value in _dimensions_of(item).items():
            if value and not meta.get(key):
                meta[key] = value
                changed = True
        if item.get("importance") is not None:
            importance = _importance(item["importance"])
            # A system-generated write must never pull a user's rating down; an
            # explicit user write still can.
            if item.get("generated_by"):
                importance = max(importance, _importance(meta.get("importance")))
            meta["importance"] = importance
            meta["importance_source"] = memory_projection.importance_source(
                {
                    "importance": importance,
                    "importance_source": item.get("importance_source")
                    or (
                        "scored"
                        if item.get("importance") is not None
                        else meta.get("importance_source")
                    ),
                }
            )
            changed = True
        if item.get("protected"):
            meta["protected"] = True
            changed = True
        # A folded summary that collapses onto an existing node must keep its depth,
        # or the next pass reads level 0 and folds it again forever.
        if item.get("level") is not None:
            meta["level"] = max(_level(meta.get("level")), _level(item["level"]))
            changed = True
        # Rewriting the same fact with supersedes pointing at itself must not
        # self-retire the only active copy.
        targets = [sid for sid in supersedes if sid != top["id"]]
        canonical_targets = _resolve_supersede_canonical(targets, db_path=db_path)
        projection_meta = {
            **meta,
            "episode_id": top.get("episode_id") or "",
            "status": STATUS_ACTIVE,
        }
        try:
            intent = write_sync.begin(
                context,
                "hot",
                top["id"],
                "upsert",
                payload={
                    "node_id": top["id"],
                    "content": content,
                    "metadata": projection_meta,
                    "supersedes": canonical_targets,
                    "created_at": now_iso,
                },
            )
        except Exception as e:  # noqa: BLE001 - reject primary on intent failure
            logger.warning(f"[projection] intent failed for dedupe {top['id']}: {e}")
            return {
                "success": False,
                "memory_id": top["id"],
                "layer": "hot",
                "deduped": True,
                "error": f"outbox unavailable: {e}",
                "warnings": [content_warning] if content_warning else [],
                "similar": [
                    s for s in similar if s["score"] >= tuning.dedupe_notice_similarity
                ],
            }
        if changed:
            if not _update_metadata(top["id"], meta):
                write_sync.fail(intent, "primary metadata update failed")
                return {
                    "success": False,
                    "memory_id": top["id"],
                    "layer": "hot",
                    "deduped": True,
                    "error": "metadata update failed",
                    "warnings": [content_warning] if content_warning else [],
                    "similar": [
                        s
                        for s in similar
                        if s["score"] >= tuning.dedupe_notice_similarity
                    ],
                }
        superseded, failed, canonical_done = _supersede_target_ids(
            targets, top["id"], now_iso, db_path=db_path, context=context
        )
        projection_warnings: list[str] = []
        try:
            link_kwargs: dict[str, Any] = {
                "supersedes": tuple(canonical_done),
                "created_at": now_iso,
                "db_path": db_path,
            }
            if context is not None:
                link_kwargs["context"] = context
            memory_link.record_hot_memory(
                top["id"], content, projection_meta, **link_kwargs
            )
        except Exception as e:  # noqa: BLE001 - defer projection to the outbox
            projection_warnings.append(write_sync.projection_failed(intent, e))
        else:
            write_sync.ack(intent)
        return {
            "success": True,
            "memory_id": top["id"],
            "layer": "hot",
            "deduped": True,
            "episode_id": top.get("episode_id") or "",
            "superseded": superseded,
            "warnings": [f"supersede target not found: {sid}" for sid in failed]
            + ([content_warning] if content_warning else [])
            + projection_warnings,
            "similar": [
                s for s in similar if s["score"] >= tuning.dedupe_notice_similarity
            ],
        }

    canonical_supersedes = _resolve_supersede_canonical(supersedes, db_path=db_path)
    metadata = _build_metadata(item, now_iso, context)
    if not metadata[EPISODE_FIELD]:
        metadata[EPISODE_FIELD] = _inherit_episode_id(
            canonical_supersedes, similar, context
        )
    revision = 1
    for sid in canonical_supersedes:
        try:
            row, _ = _read_memory_row(sid)
            old = row or {}
        except Exception:
            old = {}
        if old and not _row_visible(old.get("metadata") or {}, context):
            old = {}
        old_rev = int((old.get("metadata") or {}).get(REVISION_FIELD, 1) or 1)
        revision = max(revision, old_rev + 1)
    metadata[SUPERSES_FIELD] = canonical_supersedes
    metadata[REVISION_FIELD] = revision

    provisional_id = f"pending:{uuid.uuid4().hex}"
    try:
        intent = write_sync.begin(
            context,
            "hot",
            provisional_id,
            "upsert",
            payload={
                "node_id": provisional_id,
                "content": content,
                "metadata": metadata,
                "supersedes": canonical_supersedes,
                "created_at": now_iso,
            },
        )
    except Exception as e:  # noqa: BLE001 - reject primary on intent failure
        logger.warning(f"[projection] intent failed for hot write: {e}")
        return {
            "success": False,
            "memory_id": None,
            "layer": "hot",
            "error": f"outbox unavailable: {e}",
        }
    try:
        result = get_hot_memory().add(
            embed_text,
            user_id=_user_id(context),
            agent_id=agent_id,
            metadata=metadata,
            infer=False,
        )
    except Exception as e:
        write_sync.fail(intent, e)
        raise
    rows = result.get("results", [])
    memory_id = rows[0].get("id") if rows else None
    if not memory_id:
        write_sync.fail(intent, "primary returned no memory id")
        return {
            "success": False,
            "memory_id": None,
            "layer": "hot",
            "error": "Content could not be stored.",
        }
    final_payload = {
        "node_id": memory_id,
        "content": content,
        "metadata": metadata,
        "supersedes": canonical_supersedes,
        "created_at": now_iso,
    }
    try:
        intent.store.rekey_job(
            intent.job_id,
            memory_id,
            memory_projection.payload_digest("hot", final_payload),
        )
        intent = write_sync.WriteIntent(
            store=intent.store,
            job_id=intent.job_id,
            generation=intent.generation,
            layer=intent.layer,
            source_id=memory_id,
        )
    except Exception as e:  # noqa: BLE001 - scan recovers a lost rekey
        logger.warning(f"[projection] rekey failed for {memory_id}: {e}")
    superseded, failed, canonical_done = _supersede_target_ids(
        supersedes, memory_id, now_iso, db_path=db_path, context=context
    )
    new_projection_warnings: list[str] = []
    try:
        new_link_kwargs: dict[str, Any] = {
            "supersedes": tuple(canonical_done),
            "created_at": now_iso,
            "db_path": db_path,
        }
        if context is not None:
            new_link_kwargs["context"] = context
        memory_link.record_hot_memory(memory_id, content, metadata, **new_link_kwargs)
    except Exception as e:  # noqa: BLE001 - defer projection to the outbox
        new_projection_warnings.append(write_sync.projection_failed(intent, e))
    else:
        write_sync.ack(intent)
    return {
        "success": True,
        "memory_id": memory_id,
        "layer": "hot",
        "deduped": False,
        "episode_id": metadata[EPISODE_FIELD],
        "superseded": superseded,
        "warnings": [f"supersede target not found: {sid}" for sid in failed]
        + ([content_warning] if content_warning else [])
        + new_projection_warnings,
        "similar": [
            s for s in similar if s["score"] >= tuning.dedupe_notice_similarity
        ],
    }


def _entity_resolution_maps(
    entries: list[tuple[str, str]], entity_merge_module: Any
) -> tuple[dict[str, str], dict[str, str]]:
    from agent_gateway.core.scope import request_scope_id
    from agent_gateway.services.storage.backend_ports import (
        memory_store_port as memory_store,
    )

    scope_value = request_scope_id()
    name_map: dict[str, str] = {}
    kind_map: dict[str, str] = {}
    with memory_store.connect() as connection:
        for name, kind in entries:
            eid = entity_merge_module.find_exact_entity(
                connection, name, scope_id=scope_value
            )
            if eid is None:
                eid = memory_anchors.canonical_entity_id(
                    name, scope_value, memory_anchor_facts.current_user_id()
                )
            if str(eid) in (
                memory_anchor_facts.SELF_ENTITY_ID,
                memory_anchor_facts.self_entity_id(
                    scope_value, memory_anchor_facts.current_user_id()
                ),
            ):
                continue
            name_map[eid] = name
            kind_map[eid] = kind
    return name_map, kind_map


async def _persist_semantics(
    memory_id: str,
    result: dict[str, Any] | None,
    *,
    memory_text: str = "",
    context: TenantContext | None = None,
) -> None:
    """Store entities/facts mined by the LLM; never block the memory write."""
    if not result or not config.memory_brain_semantic(context):
        return
    entities = result.get("entities") or []
    facts = result.get("facts") or []
    if not entities and not facts:
        return
    parsed = {memory_id or "__unbound__": {"entities": entities, "facts": facts}}
    memory_texts = (
        {memory_id: memory_text} if memory_id and str(memory_text).strip() else None
    )
    try:
        if memory_id:
            await asyncio.to_thread(memory_entities.store_batch, parsed)
        await asyncio.to_thread(
            memory_entities.store_facts, parsed, memory_texts=memory_texts
        )
    except Exception as e:  # noqa: BLE001 - semantic layer is a side index
        logger.warning(f"[entities] write failed for {memory_id}: {e}")
    if config.memory_anchors_enabled(context):
        try:
            await asyncio.to_thread(
                memory_anchors.ensure_default_anchors, _user_id(context)
            )
            if config.memory_anchors_auto_promote(context):
                names = [
                    str(entry.get("name") or "").strip()
                    for entry in entities
                    if isinstance(entry, dict)
                ]
                for fact in facts:
                    if not isinstance(fact, dict):
                        continue
                    names.append(str(fact.get("subject") or "").strip())
                    names.append(str(fact.get("object") or "").strip())
                from agent_gateway.core.scope import request_scope_id

                scope_value = request_scope_id()
                ids = sorted(
                    {
                        memory_anchors.canonical_entity_id(
                            name,
                            scope_value,
                            memory_anchor_facts.current_user_id(),
                        )
                        for name in names
                        if name
                    }
                )
                if ids:
                    await asyncio.to_thread(
                        memory_anchors.auto_promote,
                        ids,
                        scope_filter=current_scope_filter(),
                    )
        except Exception as e:  # noqa: BLE001 - anchor promotion is best-effort
            logger.warning(f"[anchors] auto promote failed: {e}")
    if llm_client.is_configured():
        try:
            from agent_gateway.services.memory import entity_merge

            entries = [
                (
                    str(entry.get("name") or "").strip(),
                    str(entry.get("type") or ""),
                )
                for entry in entities
                if isinstance(entry, dict) and str(entry.get("name") or "").strip()
            ]
            name_map, kind_map = await asyncio.to_thread(
                _entity_resolution_maps, entries, entity_merge
            )
            if name_map:
                task = asyncio.create_task(
                    entity_merge.resolve_entity_async(
                        sorted(name_map), name_map, kind_map
                    )
                )
                _MERGE_TASKS.add(task)
                task.add_done_callback(_MERGE_TASKS.discard)
        except Exception as e:  # noqa: BLE001 - entity resolution is best-effort
            logger.warning(f"[entities] resolution scheduling failed: {e}")


def _cold_node_id(point_id: str) -> str:
    try:
        with memory_store.connect() as connection:
            row = connection.execute(
                "SELECT node_id FROM memory_nodes WHERE layer='cold' "
                "AND json_valid(metadata) "
                "AND json_extract(metadata, '$.point_id')=? LIMIT 1",
                (str(point_id),),
            ).fetchone()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[entities] cold id lookup failed: {e}")
        return ""
    return str(row[0]) if row else ""


async def _check_consistency(
    content: str,
    candidates: list[dict[str, Any]],
    context: TenantContext | None = None,
) -> list[dict[str, Any]]:
    """Judge every candidate in one call; extraction already ran on its own."""
    if not candidates or not llm_client.is_configured():
        return []
    items_text = "\n\n---\n\n".join(
        f"[ID: {item['node_id']}] {item.get('content', '')}" for item in candidates
    )
    prompt = prompt_loader.prompt(
        "contradiction",
        items_text=items_text,
        content=content,
    )
    raw = await llm_client.achat(
        prompt,
        temperature=0.1,
        retry=llm_client.BACKGROUND_RETRY,
        label="Consistency check failed",
    )
    parsed = llm_client.parse_json(raw)
    if not isinstance(parsed, dict):
        return []
    relations = parsed.get("relations")
    if not isinstance(relations, list):
        return []
    return [item for item in relations if isinstance(item, dict)]


def _mark_hot_disputed(
    memory_id: str,
    disputed_by: str,
    reason: str,
    context: TenantContext | None = None,
) -> bool:
    """Flag a memory as disputed with a metadata-only update.

    The previous rebuild (delete + add) changed the id, breaking superseded_by links
    and every external reference; the rebuild now stays only as a fallback.
    """
    if not get_hot_memory():
        return False
    try:
        old = get_hot_memory().get(memory_id)
        if not old:
            return False
        old_content = old.get("memory", "")
        old_meta = dict(old.get("metadata", {}) or {})
        old_meta.setdefault(PROCESSED_FIELD, 0)
        old_meta["disputed"] = True
        old_meta["disputed_by"] = disputed_by
        old_meta["dispute_reason"] = reason
        old_meta[DISPUTED_AT_FIELD] = datetime.now().isoformat()
        if _update_metadata(memory_id, old_meta):
            memory_link.record_dispute(memory_id, disputed_by, reason)
            return True
        logger.warning(
            f"[dispute] in-place update failed for {memory_id}, rebuilding (id will change)"
        )
        agent_scope = str(
            old.get("agent_id") or old_meta.get(OWNER_AGENT_FIELD) or "unknown"
        )
        get_hot_memory().delete(memory_id)
        try:
            get_hot_memory().add(
                old_content,
                user_id=_user_id(context),
                agent_id=agent_scope,
                metadata=old_meta,
            )
        except Exception as e:
            # A failure on the main path must be logged: previously it silently
            # degraded to an add without metadata, writing metadata=null and letting that
            # memory bypass the processed bit and be rescanned repeatedly
            logger.warning(
                f"[dispute] metadata rebuild failed, falling back to rebuild without it: {e}"
            )
            fallback_meta = {
                PROCESSED_FIELD: old_meta.get(PROCESSED_FIELD, 0),
                "disputed": True,
                "disputed_by": disputed_by,
                "dispute_reason": reason,
            }
            for key in (VISIBILITY_FIELD, OWNER_AGENT_FIELD):
                if key in old_meta:
                    fallback_meta[key] = old_meta[key]
            try:
                get_hot_memory().add(
                    old_content,
                    user_id=_user_id(context),
                    agent_id=agent_scope,
                    metadata=fallback_meta,
                )
            except Exception:
                return False
        return True
    except Exception:
        return False


def set_processed_bit(
    memory_id: str,
    bit: int,
    value: int,
    *,
    context: TenantContext | None = None,
    scope_filter: Any = None,
) -> bool:
    """Set or reset one bit of metadata['processed'] in the stored payload."""
    if not get_hot_memory():
        return False
    if not (0 <= bit <= PROCESSED_MAX_BIT):
        raise ValueError(err_bit_out_of_range(bit))
    try:
        old, in_archive = _read_memory_row(memory_id)
        if not old:
            return False
        meta = dict(old.get("metadata", {}) or {})
        filt = scope_filter or scope_filter_for_context(_resolve_context(context))
        if not metadata_visible(meta, filt) or not metadata_writable(meta, filt):
            return False
        flags = int(meta.get(PROCESSED_FIELD, 0) or 0)
        mask = 1 << bit
        meta[PROCESSED_FIELD] = flags | mask if value else flags & ~mask
        if in_archive:
            return memory_archive.update_archived_payload(
                get_hot_memory(), memory_id, meta
            )
        return _update_metadata(memory_id, meta)
    except Exception as e:
        logger.warning(
            f"failed to set processed bit {memory_id} bit={bit} value={value}: {e}"
        )
        return False


def set_memory_status(
    memory_ids: list[str],
    status: str,
    superseded_by: str = "",
    *,
    db_path: str | None = None,
    cold_stale_all_sources: bool = False,
    context: TenantContext | None = None,
    scope_filter: Any = None,
) -> dict[str, Any]:
    """Set lifecycle status in place. Retiring keeps bit0 and adds the retired bit.

    Restoring to active clears only the retired bit, so an explicit re-activation does
    not cause the summarizer to re-consume content it already digested.
    """
    if status not in (
        STATUS_ACTIVE,
        STATUS_SUPERSEDED,
        STATUS_ARCHIVED,
        STATUS_DELETED,
    ):
        raise ValueError(f"invalid status: {status}")
    if not get_hot_memory():
        raise RuntimeError(ERR_HOT_LAYER_NOT_READY)
    try:
        sync = cast(
            BackendOutbox,
            create_local_storage(_resolve_context(context)).get("Outbox"),
        ).backend_sync_store(context)
    except Exception as e:  # noqa: BLE001 - outbox is required for lifecycle writes
        raise RuntimeError(f"outbox unavailable: {e}") from e
    now_iso = datetime.now().isoformat()
    updated, failed, retired, updated_ids, hot_written_ids = 0, [], [], [], []
    intents: dict[str, write_sync.WriteIntent] = {}
    active_filter = scope_filter or scope_filter_for_context(_resolve_context(context))
    for mid in memory_ids:
        old, in_archive = _read_memory_row(mid)
        if not old:
            failed.append(mid)
            continue
        meta = dict(old.get("metadata") or {})
        if not metadata_visible(meta, active_filter) or not metadata_writable(
            meta, active_filter
        ):
            failed.append(mid)
            continue
        meta[STATUS_FIELD] = status
        flags = int(meta.get(PROCESSED_FIELD, 0) or 0)
        if status == STATUS_ACTIVE:
            meta[PROCESSED_FIELD] = flags & ~PROCESSED_RETIRED_MASK
            meta[SUPERSEDED_BY_FIELD] = ""
            meta[SUPERSEDED_AT_FIELD] = ""
            meta[DELETED_AT_FIELD] = ""
            meta[ARCHIVED_AT_FIELD] = ""
            meta["archived"] = False
        else:
            meta[PROCESSED_FIELD] = flags | PROCESSED_RETIRED_MASK
            if status == STATUS_SUPERSEDED:
                meta[SUPERSEDED_BY_FIELD] = superseded_by
                meta[SUPERSEDED_AT_FIELD] = now_iso
            elif status == STATUS_ARCHIVED:
                meta[ARCHIVED_AT_FIELD] = now_iso
                meta["archived"] = True
            else:
                meta[DELETED_AT_FIELD] = now_iso
                meta["archived"] = True
            retired.append(mid)
        try:
            intent = write_sync.begin(
                context,
                "hot",
                mid,
                "status",
                payload={
                    "node_id": mid,
                    "status": status,
                    "superseded_by": superseded_by,
                },
                store=sync,
            )
        except Exception as e:  # noqa: BLE001 - intent failure rejects primary
            logger.warning(f"[projection] intent failed for status {mid}: {e}")
            failed.append(mid)
            continue
        if in_archive:
            if status == STATUS_ACTIVE:
                ok = memory_archive.restore_archived_point(get_hot_memory(), mid, meta)
            else:
                ok = memory_archive.update_archived_payload(get_hot_memory(), mid, meta)
        else:
            ok = _update_metadata(mid, meta)
        if ok:
            updated += 1
            updated_ids.append(mid)
            intents[mid] = intent
            if not in_archive or status == STATUS_ACTIVE:
                hot_written_ids.append(mid)
        else:
            write_sync.fail(intent, "primary status update failed")
            failed.append(mid)
    if hot_written_ids:
        memory_archive.drop_archived_points(get_hot_memory(), hot_written_ids)
    deferred = 0
    if updated_ids:
        try:
            call_kwargs: dict[str, Any] = {
                "superseded_by": superseded_by,
                "db_path": db_path,
            }
            if context is not None:
                call_kwargs["context"] = context
            memory_link.record_hot_status(updated_ids, status, **call_kwargs)
        except Exception as e:  # noqa: BLE001 - keep outbox for retry
            deferred = len(updated_ids)
            logger.warning(f"[projection] status projection deferred: {e}")
            for mid in updated_ids:
                write_sync.fail(intents[mid], e)
        else:
            for mid in updated_ids:
                write_sync.ack(intents[mid])
    if status != STATUS_ACTIVE and updated_ids:
        try:
            memory_entities.reconcile_superseded_memories(
                updated_ids,
                db_path=db_path,
                now=now_iso,
                reason=status,
            )
        except Exception as e:  # noqa: BLE001 - side index must not fail the status write
            logger.warning(f"[graph] status reconcile failed: {e}")
            memory_entities.record_pending_reconcile(
                updated_ids, reason=status, db_path=db_path
            )
    elif status == STATUS_ACTIVE and updated_ids:
        try:
            memory_entities.restore_fact_evidence(
                updated_ids,
                db_path=db_path,
                now=now_iso,
            )
        except Exception as e:  # noqa: BLE001 - side index must not fail the status write
            logger.warning(f"[graph] status restore failed: {e}")
            memory_entities.record_pending_reconcile(
                updated_ids, reason="restore", db_path=db_path
            )
    cold_stale = (
        _mark_cold_stale(
            retired,
            require_all_sources=cold_stale_all_sources,
            db_path=db_path,
            context=context,
        )
        if retired
        else 0
    )
    return {
        "status": status,
        "updated": updated,
        "failed": len(failed),
        "failed_ids": failed,
        "cold_stale": cold_stale,
        "projection_deferred": deferred,
    }


def _memory_created_at(memory_id: str, db_path: str | None = None) -> str:
    created = ""
    try:
        row = get_hot_memory().get(memory_id) or {}
        created = str(row.get("created_at") or "")
    except Exception:
        created = ""
    if not created:
        try:
            node = memory_store.get_node(memory_id, db_path=db_path) or {}
            created = str(node.get("created_at") or "")
        except Exception:
            created = ""
    return created


def _node_scope_value(node: dict[str, Any] | None) -> str:
    if not node:
        return ""
    return str(node.get("owner_scope_id") or node.get("visibility_scope_id") or "")


def _supersede_older(
    current_id: str,
    other_id: str,
    *,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> None:
    """Retire the older side of a confirmed contradiction; never both."""
    if not current_id or not other_id or current_id == other_id:
        return
    current_node = memory_store.get_node(current_id, db_path=db_path)
    other_node = memory_store.get_node(other_id, db_path=db_path)
    current_scope = _node_scope_value(current_node)
    other_scope = _node_scope_value(other_node)
    if current_scope != other_scope:
        logger.warning(
            json.dumps(
                {
                    "ts": format_utc_timestamp(),
                    "msg": str(Event.CROSS_SCOPE_DENIED),
                    "event": str(Event.CROSS_SCOPE_DENIED),
                    "reason": "supersede_cross_scope",
                    "tenant_id": str(
                        getattr(current_tenant_context(), "tenant_id", "") or ""
                    ),
                    "scope_id": current_scope or other_scope,
                },
                ensure_ascii=False,
            )
        )
        return
    created = _memory_created_at(current_id, db_path)
    other_created = _memory_created_at(other_id, db_path)
    if not created or not other_created:
        return
    older, newer = (
        (other_id, current_id) if created >= other_created else (current_id, other_id)
    )
    _supersede_target_ids(
        [older],
        newer,
        datetime.now().isoformat(),
        db_path=db_path,
        context=context,
    )


_MAX_CONTRADICTION_TASKS = 2


def _relation_confidence(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


def _raw_fact_text(text: str) -> str:
    raw = str(text or "")
    if "\nContext: " in raw:
        return raw.rsplit("\nContext: ", 1)[0]
    return raw


def _is_protected_meta(meta: dict[str, Any], protect_at: int | None) -> bool:
    if meta.get("protected"):
        return True
    if protect_at is None:
        return False
    try:
        return int(meta.get("importance") or 0) >= int(protect_at)
    except (TypeError, ValueError):
        return False


def _shared_entity_memory_ids(
    memory_id: str,
    limit: int,
    offset: int = 0,
    context: TenantContext | None = None,
) -> tuple[list[str], int]:
    try:
        with memory_store.connect() as connection:
            entity_rows = connection.execute(
                "SELECT em.entity_id, e.name FROM entity_mentions em "
                "LEFT JOIN entities e ON e.entity_id=em.entity_id "
                "WHERE em.memory_id=?",
                (memory_id,),
            ).fetchall()
            bound_filter = current_scope_filter() or scope_filter_for_context(
                _resolve_context(context)
            )
            scope_id = bound_filter.active_scope_id
            user_id = _user_id(context)
            self_ids = {memory_anchor_facts.SELF_ENTITY_ID}
            if scope_id:
                self_ids.add(memory_anchor_facts.legacy_self_entity_id(scope_id))
                try:
                    self_ids.add(memory_anchor_facts.self_entity_id(scope_id, user_id))
                except Exception:  # noqa: BLE001 - shared scope without user id
                    pass
            entity_ids = [
                str(row[0])
                for row in entity_rows
                if row
                and row[0]
                and str(row[0]) not in self_ids
                and not memory_anchor_facts.is_reserved_self_name(str(row[1] or ""))
                and not memory_anchor_facts.is_internal_self_name(str(row[1] or ""))
            ]
            entity_ids = list(dict.fromkeys(entity_ids))
            if not entity_ids:
                return [], 0
            marks = ",".join("?" for _ in entity_ids)
            total_row = connection.execute(
                "SELECT COUNT(DISTINCT em.memory_id) "
                "FROM entity_mentions em "
                "JOIN memory_nodes n ON n.node_id=em.memory_id "
                f"WHERE em.entity_id IN ({marks}) AND em.memory_id != ? "
                "AND n.status = ?",
                (*entity_ids, memory_id, STATUS_ACTIVE),
            ).fetchone()
            total = int(total_row[0] or 0) if total_row else 0
            rows = connection.execute(
                "SELECT em.memory_id, COUNT(*) AS shared "
                "FROM entity_mentions em "
                "JOIN memory_nodes n ON n.node_id=em.memory_id "
                f"WHERE em.entity_id IN ({marks}) AND em.memory_id != ? "
                "AND n.status = ? GROUP BY em.memory_id "
                "ORDER BY shared DESC, em.memory_id LIMIT ? OFFSET ?",
                (*entity_ids, memory_id, STATUS_ACTIVE, int(limit), int(offset)),
            ).fetchall()
    except Exception as e:  # noqa: BLE001 - candidate expansion is best effort
        logger.warning(f"[memory] entity candidate query failed: {e}")
        return [], 0
    return [str(row[0]) for row in rows if row and row[0]], total


def _candidate_from_node(node: dict[str, Any]) -> dict[str, Any]:
    node_id = str(node.get("node_id") or "")
    layer = str(node.get("layer") or "hot")
    meta = _node_metadata_dict(node)
    content = str(meta.get("fact") or "")
    if layer == "hot" and not content:
        row, _ = _read_memory_row(node_id)
        row = row or {}
        row_meta = row.get("metadata") or {}
        if isinstance(row_meta, dict) and row_meta:
            meta = row_meta
        content = str(row.get("memory") or row.get("content") or meta.get("fact") or "")
    point_id = str(meta.get("point_id") or "") if layer == "cold" else ""
    return {
        "node_id": node_id,
        "layer": layer,
        "point_id": point_id,
        "content": content,
        "metadata": meta,
        "score": 0.0,
    }


def _entity_candidates(
    memory_id: str,
    context: TenantContext | None = None,
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    """Visible entity-related candidates up to limit, plus unprocessed row upper bound."""
    limit = max(1, int(limit))
    bound_filter = current_scope_filter() or scope_filter_for_context(
        _resolve_context(context)
    )
    out: list[dict[str, Any]] = []
    consumed = 0
    total = 0
    while len(out) < limit:
        ids, total = _shared_entity_memory_ids(memory_id, limit, consumed, context)
        if not ids:
            break
        nodes = memory_store.get_nodes(ids, scope_filter=bound_filter)
        for nid in ids:
            consumed += 1
            node = nodes.get(nid)
            if not node or nid == memory_id:
                continue
            if str(node.get("status") or STATUS_ACTIVE) != STATUS_ACTIVE:
                continue
            meta = _node_metadata_dict(node)
            if not metadata_visible(meta, bound_filter):
                continue
            candidate = _candidate_from_node(node)
            if not candidate["content"]:
                continue
            out.append(candidate)
            if len(out) >= limit:
                break
    remaining = max(total - consumed, 0)
    return out, remaining


def _vector_candidates(
    search_text: str,
    memory_id: str,
    context: TenantContext | None = None,
) -> list[dict[str, Any]]:
    tuning = _tuning(context)
    bound_filter = current_scope_filter() or scope_filter_for_context(
        _resolve_context(context)
    )
    out: list[dict[str, Any]] = []
    hot = get_hot_memory()
    if hot is not None:
        try:
            raw = hot.search(
                search_text,
                top_k=tuning.contradiction_top_k,
                threshold=0.0,
                filters={"user_id": _user_id(context)},
            )
            rows = raw if isinstance(raw, list) else raw.get("results", [])
            for row in rows:
                if not isinstance(row, dict) or not row.get("id"):
                    continue
                rid = str(row["id"])
                if rid == memory_id:
                    continue
                meta = row.get("metadata")
                if not isinstance(meta, dict):
                    meta = {}
                if _memory_status(meta) != STATUS_ACTIVE:
                    continue
                if not metadata_visible(meta, bound_filter):
                    continue
                score = float(row.get("score") or 0.0)
                if score < tuning.contradiction_similarity_min:
                    continue
                content = str(meta.get("fact") or "").strip() or _raw_fact_text(
                    str(row.get("memory") or row.get("content") or "")
                )
                if not content:
                    continue
                out.append(
                    {
                        "node_id": rid,
                        "layer": "hot",
                        "point_id": "",
                        "content": content,
                        "metadata": meta,
                        "score": score,
                    }
                )
        except Exception as e:  # noqa: BLE001 - one source must not drop the other
            logger.warning(f"[memory] hot vector candidate search failed: {e}")
    qdrant = _cold_client()
    if qdrant is not None:
        try:
            layout = _layout(context)
            vector = embed_query(search_text, layout)
            if vector is not None:
                query_kwargs: dict[str, Any] = {
                    "collection_name": layout.cold_collection,
                    "query": vector.tolist(),
                    "limit": tuning.contradiction_top_k,
                }
                try:
                    query_kwargs["query_filter"] = Filter(
                        must=[
                            FieldCondition(
                                key=SCOPE_FIELD,
                                match=MatchAny(
                                    any=list(bound_filter.readable_scope_ids)
                                ),
                            )
                        ]
                    )
                except Exception:  # noqa: BLE001 - optional server-side narrowing
                    pass
                try:
                    resp = qdrant.query_points(**query_kwargs)
                except TypeError:
                    query_kwargs.pop("query_filter", None)
                    resp = qdrant.query_points(**query_kwargs)
                for point in getattr(resp, "points", []) or []:
                    score = float(getattr(point, "score", 0.0) or 0.0)
                    if score < tuning.contradiction_similarity_min:
                        continue
                    point_id = str(point.id)
                    payload = dict(getattr(point, "payload", None) or {})
                    nested_payload = payload.get("metadata")
                    payload_status = str(
                        payload.get("status")
                        or (
                            nested_payload.get("status")
                            if isinstance(nested_payload, dict)
                            else ""
                        )
                        or ""
                    )
                    if payload_status == STATUS_SUPERSEDED:
                        continue
                    node = memory_store.find_node_by_point_id(
                        point_id, scope_filter=bound_filter
                    )
                    if node is None:
                        nid = str(payload.get("node_id") or "")
                        node = (
                            memory_store.get_node(nid, scope_filter=bound_filter)
                            if nid
                            else None
                        )
                    if not node:
                        continue
                    node_id = str(node.get("node_id") or "")
                    if not node_id or node_id == memory_id:
                        continue
                    if str(node.get("status") or STATUS_ACTIVE) != STATUS_ACTIVE:
                        continue
                    meta = _node_metadata_dict(node)
                    if not metadata_visible(meta, bound_filter):
                        continue
                    content = str(meta.get("fact") or payload.get("content") or "")
                    if not content:
                        continue
                    out.append(
                        {
                            "node_id": node_id,
                            "layer": "cold",
                            "point_id": str(meta.get("point_id") or point_id),
                            "content": content,
                            "metadata": meta,
                            "score": score,
                        }
                    )
        except Exception as e:  # noqa: BLE001 - hot candidates remain usable
            logger.warning(f"[memory] cold vector candidate search failed: {e}")
    return out


def _mark_cold_disputed(
    point_id: str,
    disputed_by: str,
    reason: str,
    context: TenantContext | None = None,
) -> bool:
    if not point_id or _cold_client() is None:
        return False
    try:
        _cold_client().set_payload(
            collection_name=_layout(context).cold_collection,
            payload={
                "disputed": True,
                "disputed_by": disputed_by,
                "dispute_reason": reason,
                DISPUTED_AT_FIELD: datetime.now().isoformat(),
            },
            points=[point_id],
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[memory] cold dispute payload failed for {point_id}: {e}")
        return False


def _mark_dispute_pair(
    new_info: dict[str, Any],
    target: dict[str, Any],
    reason: str,
    context: TenantContext | None = None,
) -> None:
    new_id = str(new_info["node_id"])
    target_id = str(target["node_id"])
    if str(new_info.get("layer") or "") == "hot":
        _mark_hot_disputed(new_id, target_id, reason, context)
    else:
        _mark_cold_disputed(
            str(new_info.get("point_id") or ""), target_id, reason, context
        )
    if str(target.get("layer") or "") == "hot":
        _mark_hot_disputed(target_id, new_id, reason, context)
    else:
        _mark_cold_disputed(str(target.get("point_id") or ""), new_id, reason, context)
    if new_info.get("layer") != "hot" or target.get("layer") != "hot":
        try:
            memory_link.record_dispute(new_id, target_id, reason, context=context)
        except Exception as e:  # noqa: BLE001 - dispute edge is best effort
            logger.warning(
                f"[memory] dispute edge failed for {new_id}/{target_id}: {e}"
            )


def _retire_candidates(
    targets: list[dict[str, Any]],
    new_id: str,
    now_iso: str,
    *,
    context: TenantContext | None = None,
) -> tuple[int, int, int]:
    hot_ids = [
        str(t["node_id"])
        for t in targets
        if str(t.get("layer") or "") == "hot" and t.get("node_id")
    ]
    cold_targets = [
        {
            "node_id": str(t["node_id"]),
            "point_id": str(t.get("point_id") or ""),
            "metadata": t.get("metadata") or {},
            "original_id": str(t["node_id"]),
        }
        for t in targets
        if str(t.get("layer") or "") == "cold" and t.get("node_id")
    ]
    hot_done = 0
    cold_done = 0
    failed = 0
    if hot_ids:
        done, fail = _mark_superseded(hot_ids, new_id, now_iso, context=context)
        hot_done += len(done)
        failed += len(fail)
        if done:
            _mark_cold_stale(done, context=context)
    if cold_targets:
        done, fail = _mark_cold_superseded(
            cold_targets, new_id, now_iso, context=context
        )
        cold_done += len(done)
        failed += len(fail)
    return hot_done, cold_done, failed


def _apply_consistency_relations(
    new_info: dict[str, Any],
    batch: list[dict[str, Any]],
    relations: list[dict[str, Any]],
    stats: dict[str, Any],
    now_iso: str,
    context: TenantContext | None = None,
) -> None:
    tuning = _tuning(context)
    bound_filter = current_scope_filter() or scope_filter_for_context(
        _resolve_context(context)
    )
    by_id = {str(item["node_id"]): item for item in batch}
    new_id = str(new_info["node_id"])
    for relation_item in relations:
        rid = str(relation_item.get("id") or "")
        target = by_id.get(rid)
        if target is None:
            stats["rejected_ids"] += 1
            continue
        relation = str(relation_item.get("relation") or "").strip().lower()
        if relation not in ("supersedes", "contradiction"):
            continue
        confidence = _relation_confidence(relation_item.get("confidence"))
        if confidence < tuning.consistency_min_confidence:
            stats["skipped_low_confidence"] += 1
            continue
        meta = target.get("metadata") or {}
        if _is_protected_meta(meta, tuning.memory_protect_importance):
            stats["skipped_protected"] += 1
            continue
        if not metadata_writable(meta, bound_filter):
            stats["skipped_scope"] += 1
            continue
        reason = str(relation_item.get("reason") or "")
        if relation == "supersedes":
            hot_done, cold_done, failed = _retire_candidates(
                [target], new_id, now_iso, context=context
            )
            stats["superseded_hot"] += hot_done
            stats["superseded_cold"] += cold_done
            stats["failed"] += failed
            logger.info(f"[memory] superseded {target['node_id']} by {new_id}")
        else:
            _mark_dispute_pair(new_info, target, reason, context)
            stats["contradictions"] += 1
            _supersede_older(new_id, str(target["node_id"]), context=context)


def _emit_consistency_event(
    memory_id: str,
    layer: str,
    stats: dict[str, Any],
    started: float,
) -> None:
    payload = {
        "memory_id": memory_id,
        "layer": layer,
        **stats,
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
    }
    logger.info(f"[memory] consistency {json.dumps(payload, ensure_ascii=False)}")


async def _contradiction_check_hot(
    search_text: str,
    memory_id: str,
    content_text: str,
    context: TenantContext | None = None,
) -> None:
    if not get_hot_memory():
        return
    await _consistency_check(
        memory_id=memory_id,
        layer="hot",
        search_text=search_text,
        content_text=content_text,
        context=context,
    )


async def _consistency_check(
    *,
    memory_id: str,
    layer: str,
    search_text: str,
    content_text: str,
    context: TenantContext | None = None,
    point_id: str = "",
) -> None:
    started = time.monotonic()
    check_context = _resolve_context(context)
    total_budget = config.cfg_float(
        "memory.consistency.totalBudgetSeconds",
        CONSISTENCY_TOTAL_BUDGET_S,
        context=check_context,
    )
    batch_timeout = config.cfg_float(
        "memory.consistency.batchTimeoutSeconds",
        CONSISTENCY_BATCH_TIMEOUT_S,
        context=check_context,
    )
    deadline = started + total_budget
    stats: dict[str, Any] = {
        "candidates": 0,
        "entity_candidates": 0,
        "vector_candidates": 0,
        "batches": 0,
        "judged": 0,
        "superseded_hot": 0,
        "superseded_cold": 0,
        "contradictions": 0,
        "skipped_protected": 0,
        "skipped_low_confidence": 0,
        "skipped_scope": 0,
        "rejected_ids": 0,
        "failed": 0,
        "truncated": False,
        "remaining": 0,
        "llm_errors": 0,
        "budget_exceeded": False,
    }
    try:
        if not llm_client.is_configured():
            _emit_consistency_event(memory_id, layer, stats, started)
            return
        if time.monotonic() >= deadline:
            stats["truncated"] = True
            stats["budget_exceeded"] = True
            return
        tuning = _tuning(context)
        bound_filter = current_scope_filter() or scope_filter_for_context(
            _resolve_context(context)
        )
        if config.memory_brain_semantic(_resolve_context(context)):
            try:
                parsed = await memory_entities.extract_batch(
                    [{"id": memory_id, "text": content_text}]
                )
                await _persist_semantics(
                    memory_id,
                    (parsed or {}).get(memory_id),
                    memory_text=content_text,
                    context=context,
                )
            except Exception as e:  # noqa: BLE001 - extraction failure leaves vector path
                logger.warning(f"[memory] consistency extraction failed: {e}")
        entity_list, entity_remaining = await asyncio.to_thread(
            _entity_candidates,
            memory_id,
            context,
            limit=tuning.consistency_candidate_max,
        )
        vector_list = await asyncio.to_thread(
            _vector_candidates, search_text or content_text, memory_id, context
        )
        stats["entity_candidates"] = len(entity_list)
        entity_ids = {str(item["node_id"]) for item in entity_list}
        stats["vector_candidates"] = sum(
            1 for item in vector_list if str(item["node_id"]) not in entity_ids
        )
        merged: dict[str, dict[str, Any]] = {}
        for item in entity_list + vector_list:
            nid = str(item["node_id"])
            if not nid or nid == memory_id:
                continue
            existing = merged.get(nid)
            if existing is None:
                merged[nid] = item
            else:
                existing["score"] = max(
                    float(existing.get("score") or 0.0),
                    float(item.get("score") or 0.0),
                )
        candidates: list[dict[str, Any]] = []
        for item in merged.values():
            meta = item.get("metadata") or {}
            if not metadata_visible(meta, bound_filter):
                continue
            if _is_protected_meta(meta, tuning.memory_protect_importance):
                stats["skipped_protected"] += 1
                continue
            if not metadata_writable(meta, bound_filter):
                stats["skipped_scope"] += 1
                continue
            if not str(item.get("content") or "").strip():
                continue
            candidates.append(item)
        stats["candidates"] = len(candidates)
        limit = tuning.consistency_candidate_max
        overflow = max(entity_remaining, 0)
        if len(candidates) > limit:
            overflow += len(candidates) - limit
            candidates = candidates[:limit]
        if overflow:
            stats["truncated"] = True
            stats["remaining"] = overflow
        if not candidates:
            return
        new_point_id = point_id
        if layer == "cold" and not new_point_id:
            new_node = await asyncio.to_thread(memory_store.get_node, memory_id)
            new_meta = _node_metadata_dict(new_node)
            new_point_id = str(new_meta.get("point_id") or "")
        new_info = {
            "node_id": memory_id,
            "layer": layer,
            "point_id": new_point_id,
        }
        now_iso = datetime.now().isoformat()
        batch_size = max(1, tuning.consistency_batch_size)
        for start in range(0, len(candidates), batch_size):
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                stats["truncated"] = True
                stats["remaining"] = max(
                    int(stats["remaining"]), len(candidates) - start
                )
                stats["budget_exceeded"] = True
                break
            batch = candidates[start : start + batch_size]
            stats["batches"] += 1
            try:
                relations = await _wait_for(
                    _check_consistency(content_text, batch, context),
                    timeout=min(batch_timeout, remaining_s),
                )
            except asyncio.TimeoutError:
                stats["llm_errors"] += 1
                logger.warning("[memory] consistency judge timed out")
                continue
            except Exception as e:  # noqa: BLE001 - one batch failure keeps others
                stats["llm_errors"] += 1
                logger.warning(f"[memory] consistency judge failed: {e}")
                continue
            if time.monotonic() >= deadline:
                stats["truncated"] = True
                stats["remaining"] = max(
                    int(stats["remaining"]), len(candidates) - start
                )
                stats["budget_exceeded"] = True
                break
            stats["judged"] += len(relations)
            await asyncio.to_thread(
                _apply_consistency_relations,
                new_info,
                batch,
                relations,
                stats,
                now_iso,
                context,
            )
    except Exception as e:  # noqa: BLE001 - background check must never crash worker
        stats["llm_errors"] += 1
        logger.warning(f"[memory] consistency check failed for {memory_id}: {e}")
    finally:
        try:
            _emit_consistency_event(memory_id, layer, stats, started)
        except Exception as e:  # noqa: BLE001 - logging must not mask the check
            logger.warning(f"[memory] consistency event log failed: {e}")


_contradiction_queue: (
    asyncio.Queue[tuple[tuple[str, str], Awaitable[Any], contextvars.Context]] | None
) = None
_contradiction_workers: set[asyncio.Task[Any]] = set()
_contradiction_pending: dict[tuple[str, str], Awaitable[Any]] = {}
_contradiction_running: dict[tuple[str, str], asyncio.Task[Any]] = {}


def _close_coro(coro: Awaitable[Any]) -> None:
    close = getattr(coro, "close", None)
    if callable(close):
        close()


async def _contradiction_worker() -> None:
    queue = _contradiction_queue
    while queue is not None:
        key, coro, ctx = await queue.get()
        tracked = bool(key[0] or key[1])
        task: asyncio.Task[Any] | None = None
        try:
            if tracked:
                if _contradiction_pending.get(key) is not coro or (
                    key in _contradiction_running
                ):
                    _close_coro(coro)
                    continue
            task = asyncio.create_task(_await_contradiction(coro), context=ctx)
            if tracked:
                _contradiction_running[key] = task
            await task
        except Exception as e:  # noqa: BLE001 - one memory must not kill the worker
            logger.warning(f"[contradiction] task failed: {e}")
        finally:
            if tracked and _contradiction_pending.get(key) is coro:
                _contradiction_pending.pop(key, None)
            if tracked and task is not None and _contradiction_running.get(key) is task:
                _contradiction_running.pop(key, None)
            queue.task_done()


async def _await_contradiction(coro: Awaitable[Any]) -> Any:
    return await coro


def _infer_memory_id(coro: Awaitable[Any]) -> str:
    frame = getattr(coro, "cr_frame", None)
    if frame is None:
        return ""
    return str(frame.f_locals.get("memory_id") or "")


def spawn_contradiction_check(
    coro: Awaitable[Any], *, memory_id: str | None = None
) -> None:
    """Queue a contradiction task with tenant context, coalescing by tenant and memory id."""
    global _contradiction_queue
    from agent_gateway.core.numbers import clamp_int

    ctx = _resolve_context(None)
    tenant_id = str(ctx.tenant_id) if ctx is not None else ""
    memory_key = str(memory_id or _infer_memory_id(coro))
    key = (tenant_id, memory_key)
    tracked = bool(memory_key)
    max_workers = clamp_int(
        config.cfg_int(
            "memory.consistency.maxConcurrentTasks",
            _MAX_CONTRADICTION_TASKS,
            context=ctx,
        ),
        _MAX_CONTRADICTION_TASKS,
        1,
        16,
    )
    maxsize = clamp_int(
        config.cfg_int("memory.consistency.queueMaxSize", 1000, context=ctx),
        1000,
        1,
        100000,
    )
    if _contradiction_queue is None:
        _contradiction_queue = asyncio.Queue(maxsize=maxsize)
    elif _contradiction_queue.maxsize != maxsize:
        setattr(_contradiction_queue, "maxsize", maxsize)
    for task in list(_contradiction_workers):
        if task.done():
            _contradiction_workers.discard(task)
    while len(_contradiction_workers) < max(1, max_workers):
        _contradiction_workers.add(asyncio.create_task(_contradiction_worker()))
    if tracked and (key in _contradiction_pending or key in _contradiction_running):
        _close_coro(coro)
        return
    try:
        _contradiction_queue.put_nowait((key, coro, contextvars.copy_context()))
    except asyncio.QueueFull:
        _close_coro(coro)
        logger.warning("[contradiction] queue full; dropping one check")
        return
    if tracked:
        _contradiction_pending[key] = coro


async def contradiction_check_cold(
    content: str, point_id: str, context: TenantContext | None = None
) -> None:
    if not _cold_client():
        return
    node_id = await asyncio.to_thread(_cold_node_id, point_id)
    if not node_id:
        node = await asyncio.to_thread(memory_store.find_node_by_point_id, point_id)
        node_id = str((node or {}).get("node_id") or "")
    if not node_id:
        logger.warning(
            f"[memory] consistency skipped: cold node not found for {point_id}"
        )
        return
    await _consistency_check(
        memory_id=node_id,
        layer="cold",
        search_text=content,
        content_text=content,
        context=context,
        point_id=point_id,
    )
