"""Hot/cold memory operations for the MCP server.

Contains the mem0 hot-layer lifecycle, the cold-layer search, heat/contradiction
bookkeeping, and the memory tool handlers. server.py keeps the entry point,
project/websearch tools, and the HTTP endpoints; the few functions it still
calls are exported without the leading underscore.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from agent_gateway.llm import client as llm_client
from agent_gateway.core import config, prompt_loader
from mem0 import Memory
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_lifecycle import (
    OWNER_AGENT_FIELD,
    VISIBILITY_FIELD,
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
    AI_API_KEY,
    ARCHIVED_AT_FIELD,
    COLD_COLLECTION,
    CONTRADICTION_SIMILARITY_MAX,
    CONTRADICTION_SIMILARITY_MIN,
    CONTRADICTION_TOP_K,
    DEDUPE_EXACT_SIMILARITY,
    DEDUPE_NOTICE_SIMILARITY,
    DEDUPE_TOP_K,
    DEFAULT_HEAT_SCORE,
    DEFAULT_USER_ID,
    DELETED_AT_FIELD,
    DISPUTED_AT_FIELD,
    EPISODE_COLD_LOOKUP_LIMIT,
    EPISODE_COLD_MIN_SIMILARITY,
    EPISODE_FIELD,
    EPISODE_INHERIT_SIMILARITY,
    EPISODE_MAX_GROUP_SIZE,
    ERR_HOT_LAYER_NOT_READY,
    HOT_INIT_MAX_RETRIES,
    HOT_INIT_MAX_RUNTIME_FAILURES,
    HOT_INIT_RETRY_BASE,
    HOT_INIT_RETRY_MAX,
    HOT_INIT_RUNTIME_COOLDOWN,
    MEM0_QDRANT_PATH,
    PROCESSED_FIELD,
    PROCESSED_MAX_BIT,
    PROCESSED_RETIRED_MASK,
    REVISION_FIELD,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    STATUS_FIELD,
    STATUS_SUPERSEDED,
    SUMMARY_LLM_API_URL,
    SUMMARY_LLM_MODEL,
    SUMMARY_LLM_TEMPERATURE,
    SUPERSEDED_AT_FIELD,
    SUPERSEDED_BY_FIELD,
    SUPERSES_FIELD,
    err_bit_out_of_range,
)
from agent_gateway.core.embedder import (
    EMBEDDER_DIMS,
    EMBEDDER_MODEL,
    PooledEmbedder,
    embed_query,
)
from agent_gateway.core.runtime_state import (
    get_hot_memory as _runtime_get_hot_memory,
    get_qdrant as _runtime_get_qdrant,
    set_hot_memory,
)
from agent_gateway.services.memory import anchor_facts as memory_anchor_facts
from agent_gateway.services.memory import anchors as memory_anchors
from agent_gateway.services.memory import archive as memory_archive
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import link as memory_link
from agent_gateway.services.memory import project_infer
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.retrieval.arms.recall import (  # noqa: F401
    dense_vector as _dense_vector,
    dot as _dot,
    project_hot_result as _project_hot_result,
)
from agent_gateway.core.config import (
    memory_max_content_chars,
)
from agent_gateway.services.retrieval.text.analyzer import split_terms

logger = setup_logging("server")

get_hot_memory: Callable[[], Any] = _runtime_get_hot_memory
get_qdrant: Callable[[], Any] = _runtime_get_qdrant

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
            self.config.model = self.config.model or EMBEDDER_MODEL
            # Borrow the shared model so mem0 does not hold a second ~1GB copy.
            self.dense_model = PooledEmbedder(EMBEDDER_DIMS)
            if not self.config.embedding_dims:
                self.config.embedding_dims = self.dense_model.embedding_size

        def _optimized_embed(self: Any, text: Any, memory_action: Any = None) -> Any:
            normalized = str(text).replace("\n", " ")
            if memory_action in ("search", "query"):
                cached = embed_query(normalized)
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
    except ImportError:
        pass


_patch_mem0_fastembed()

MEM0_CONFIG = {
    "vector_store": {
        "provider": "qdrant",
        "config": {
            "path": MEM0_QDRANT_PATH,
            "on_disk": True,
            "embedding_model_dims": EMBEDDER_DIMS,
        },
    },
    "llm": {
        "provider": "openai",
        "config": {
            "model": SUMMARY_LLM_MODEL,
            "openai_base_url": SUMMARY_LLM_API_URL,
            "api_key": AI_API_KEY,
            "temperature": SUMMARY_LLM_TEMPERATURE,
        },
    },
    "embedder": {
        "provider": "fastembed",
        "config": {
            "model": EMBEDDER_MODEL,
        },
    },
}

_hot_runtime_failures = 0

_hot_last_init_attempt = 0.0


def _hot_retry_delay(attempt: int) -> float:
    """Exponential backoff capped so a held lock never stalls startup."""
    return min(HOT_INIT_RETRY_BASE * (2**attempt), HOT_INIT_RETRY_MAX)


def _init_hot_memory() -> bool:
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
    for attempt in range(HOT_INIT_MAX_RETRIES):
        try:
            set_hot_memory(Memory.from_config(MEM0_CONFIG))
            logger.info("Mem0 (hot layer) initialized")
            return True
        except Exception as e:
            logger.warning(
                f"Hot layer init attempt {attempt + 1}/{HOT_INIT_MAX_RETRIES} failed: {e}"
            )
            if attempt < HOT_INIT_MAX_RETRIES - 1:
                time.sleep(_hot_retry_delay(attempt))
    logger.error(
        f"Hot layer init failed after {HOT_INIT_MAX_RETRIES} attempts "
        f"(qdrant_path={MEM0_QDRANT_PATH})"
    )
    return False


_ensure_hot_lock = asyncio.Lock()


async def ensure_hot_memory() -> bool:
    global _hot_runtime_failures, _hot_last_init_attempt
    if get_hot_memory() is not None:
        return True
    now = time.time()
    if now - _hot_last_init_attempt < HOT_INIT_RUNTIME_COOLDOWN:
        return False
    async with _ensure_hot_lock:
        if get_hot_memory() is not None:
            return True
        if time.time() - _hot_last_init_attempt < HOT_INIT_RUNTIME_COOLDOWN:
            return False
        _hot_last_init_attempt = time.time()
        success = _init_hot_memory()
    if success:
        _hot_runtime_failures = 0
        return True
    _hot_runtime_failures += 1
    logger.error(
        f"Hot layer runtime recovery failed ({_hot_runtime_failures}/{HOT_INIT_MAX_RUNTIME_FAILURES})"
    )
    if _hot_runtime_failures >= HOT_INIT_MAX_RUNTIME_FAILURES:
        fail_msg = f"[{datetime.now().isoformat()}] HOT LAYER FATAL: {_hot_runtime_failures} consecutive init failures"
        logger.critical(fail_msg)
        sys.exit(1)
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


def _inherit_episode_id(supersedes: list[str], similar: list[dict[str, Any]]) -> str:
    """Reuse the target's group, then the majority group among close memories."""
    for sid in supersedes:
        try:
            row, _ = _read_memory_row(sid)
            meta = (row or {}).get("metadata") or {}
        except Exception:
            meta = {}
        inherited = str(meta.get(EPISODE_FIELD) or "").strip()
        if inherited and _episode_size(inherited) < EPISODE_MAX_GROUP_SIZE:
            return inherited
    votes: dict[str, int] = {}
    best: dict[str, float] = {}
    for row in similar:
        score = float(row.get("score") or 0.0)
        if score < EPISODE_INHERIT_SIMILARITY:
            continue
        episode = str(row.get("episode_id") or "").strip()
        if not episode:
            continue
        votes[episode] = votes.get(episode, 0) + 1
        best[episode] = max(best.get(episode, 0.0), score)
    for episode in sorted(votes, key=lambda key: (-votes[key], -best[key])):
        if _episode_size(episode) < EPISODE_MAX_GROUP_SIZE:
            return episode
    return _new_episode_id()


def _cold_episode_id(
    source_memory_ids: list[str],
    explicit: str = "",
    content_vec: list[float] | None = None,
) -> str:
    """Closest source memory's episode; majority is the vector-less fallback."""
    explicit = str(explicit or "").strip()
    if explicit:
        return explicit
    hot = get_hot_memory()
    if not source_memory_ids or hot is None:
        return _new_episode_id()
    try:
        points = hot.vector_store.client.retrieve(
            collection_name=hot.vector_store.collection_name,
            ids=list(source_memory_ids)[:EPISODE_COLD_LOOKUP_LIMIT],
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
        if closest and closest_score >= EPISODE_COLD_MIN_SIMILARITY:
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
    project = dimension_text(src.get("project")) or project_infer.infer_project(
        src.get("source_files") or []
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


def _build_metadata(src: dict[str, Any], now_iso: str) -> dict[str, Any]:
    return {
        # mem0 owns the agent scope; identity keys in metadata are dropped, so the
        # owner is mirrored under a non-identity key for read-side filtering.
        OWNER_AGENT_FIELD: str(src.get("agent_id") or "unknown"),
        VISIBILITY_FIELD: src.get("visibility", "all"),
        "tags": src.get("tags", []),
        EPISODE_FIELD: str(src.get("episode_id") or ""),
        "confidence": src.get("confidence", 1.0),
        "heat_score": DEFAULT_HEAT_SCORE,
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
        "importance_source": str(
            src.get("importance_source")
            or ("scored" if src.get("importance") is not None else "default")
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
    content: str, agent_id: str = "unknown", visibility: str = "all"
) -> list[dict[str, Any]]:
    """Active hot memories closest to `content`. Search failure never blocks a write.

    mem0's final score is a hybrid (semantic + BM25) divided by 2, so identical text
    lands near 0.55. Dedupe thresholds must therefore read semantic_score from
    score_details, with the stored content hash as the deterministic exact match.
    """
    if not get_hot_memory():
        return []
    try:
        raw = get_hot_memory().search(
            content,
            top_k=DEDUPE_TOP_K,
            threshold=0.0,
            filters={"user_id": DEFAULT_USER_ID},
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
            meta["access_count"] = int(meta.get("access_count", 0) or 0) + 1
            meta["last_accessed_at"] = now
            _update_metadata(memory_id, meta)
        except Exception as e:  # noqa: BLE001 - never fail a recall on bookkeeping
            logger.warning(f"[recall] access touch failed for {memory_id}: {e}")


def _mark_superseded(
    old_ids: list[str],
    new_id: str,
    now_iso: str,
    *,
    db_path: str | None = None,
) -> tuple[list[str], list[str]]:
    """Soft-retire old memories: keep content and bit0, set status plus the retired bit."""
    done: list[str] = []
    failed: list[str] = []
    for sid in old_ids:
        old, in_archive = _read_memory_row(sid)
        if not old:
            failed.append(sid)
            continue
        meta = dict(old.get("metadata") or {})
        meta[STATUS_FIELD] = STATUS_SUPERSEDED
        meta[SUPERSEDED_BY_FIELD] = new_id
        meta[SUPERSEDED_AT_FIELD] = now_iso
        meta[PROCESSED_FIELD] = (
            int(meta.get(PROCESSED_FIELD, 0) or 0) | PROCESSED_RETIRED_MASK
        )
        if in_archive:
            ok = memory_archive.update_archived_payload(get_hot_memory(), sid, meta)
        else:
            ok = _update_metadata(sid, meta)
        if ok:
            done.append(sid)
        else:
            failed.append(sid)
    if done:
        memory_link.record_hot_status(
            done,
            STATUS_SUPERSEDED,
            superseded_by=new_id,
            db_path=db_path,
        )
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


def _mark_cold_stale(
    memory_ids: list[str],
    *,
    require_all_sources: bool = False,
    db_path: str | None = None,
) -> int:
    """Flag cold summaries derived from these hot memories (best effort)."""
    if not memory_ids or not get_qdrant():
        return 0
    from agent_gateway.services.memory import archive as memory_archive

    return memory_archive._mark_cold_stale_for(
        memory_ids,
        get_qdrant(),
        require_all_sources=require_all_sources,
        db_path=db_path,
    )


def _embed_text(item: dict[str, Any]) -> str:
    """The text actually embedded: the fact plus its context, so context is searchable."""
    fact = str(item.get("content") or "")
    context = str(item.get("context") or "").strip()
    return f"{fact}\nContext: {context}" if context else fact


def _content_warning(content: str) -> str:
    limit = memory_max_content_chars()
    if limit and len(content) > limit:
        return f"content is {len(content)} chars; keep one fact per memory"
    return ""


def _write_memory(
    item: dict[str, Any], now_iso: str, db_path: str | None = None
) -> dict[str, Any]:
    """Dedupe, persist one memory, then soft-supersede the ids it replaces.

    `db_path` only targets the graph mirror; the hot layer has a single store.
    """
    content = item["content"]
    agent_id = str(item.get("agent_id") or "unknown")
    visibility = str(item.get("visibility") or "all")
    if visibility == "agent-specific" and agent_id == "unknown":
        return {
            "success": False,
            "memory_id": None,
            "layer": "hot",
            "error": "agent-specific memory requires a non-unknown agent_id.",
        }
    content_warning = _content_warning(content)
    embed_text = _embed_text(item)
    similar = _active_similar(embed_text, agent_id, visibility)
    top = similar[0] if similar else None
    context = str(item.get("context") or "").strip()
    supersedes = [str(s) for s in (item.get("supersedes") or []) if s]
    # The same fact written for a different situation is a second memory, not a
    # duplicate: the dedupe key is the fact plus its context.
    different_context = bool(
        top and top.get("fact") == content and top.get("context", "") != context
    )

    # Idempotent write: the same fact is already active, so return its id instead of
    # creating a near-duplicate. Explicit supersede targets are still retired.
    if top and top["score"] >= DEDUPE_EXACT_SIMILARITY and not different_context:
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
            meta["importance_source"] = str(
                item.get("importance_source")
                or ("scored" if item.get("importance") is not None else "default")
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
        if changed:
            _update_metadata(top["id"], meta)
        # Rewriting the same fact with supersedes pointing at itself must not
        # self-retire the only active copy.
        targets = [sid for sid in supersedes if sid != top["id"]]
        superseded, failed = _mark_superseded(
            targets, top["id"], now_iso, db_path=db_path
        )
        _mark_cold_stale(superseded)
        # Resending the merged metadata keeps level/importance/protected on the node;
        # the graph upsert replaces metadata wholesale.
        memory_link.record_hot_memory(
            top["id"],
            content,
            {
                **meta,
                "episode_id": top.get("episode_id") or "",
                "status": STATUS_ACTIVE,
            },
            supersedes=tuple(targets),
            created_at=now_iso,
            db_path=db_path,
        )
        return {
            "success": True,
            "memory_id": top["id"],
            "layer": "hot",
            "deduped": True,
            "episode_id": top.get("episode_id") or "",
            "superseded": superseded,
            "warnings": [f"supersede target not found: {sid}" for sid in failed]
            + ([content_warning] if content_warning else []),
            "similar": [s for s in similar if s["score"] >= DEDUPE_NOTICE_SIMILARITY],
        }

    metadata = _build_metadata(item, now_iso)
    if not metadata[EPISODE_FIELD]:
        metadata[EPISODE_FIELD] = _inherit_episode_id(supersedes, similar)
    revision = 1
    for sid in supersedes:
        try:
            row, _ = _read_memory_row(sid)
            old = row or {}
        except Exception:
            old = {}
        old_rev = int((old.get("metadata") or {}).get(REVISION_FIELD, 1) or 1)
        revision = max(revision, old_rev + 1)
    metadata[SUPERSES_FIELD] = supersedes
    metadata[REVISION_FIELD] = revision

    result = get_hot_memory().add(
        embed_text,
        user_id=DEFAULT_USER_ID,
        agent_id=agent_id,
        metadata=metadata,
        infer=False,
    )
    rows = result.get("results", [])
    memory_id = rows[0].get("id") if rows else None
    if not memory_id:
        return {
            "success": False,
            "memory_id": None,
            "layer": "hot",
            "error": "Content could not be stored.",
        }
    superseded, failed = _mark_superseded(
        supersedes, memory_id, now_iso, db_path=db_path
    )
    if superseded:
        _mark_cold_stale(superseded)
    memory_link.record_hot_memory(
        memory_id,
        content,
        metadata,
        supersedes=tuple(supersedes),
        created_at=now_iso,
        db_path=db_path,
    )
    return {
        "success": True,
        "memory_id": memory_id,
        "layer": "hot",
        "deduped": False,
        "episode_id": metadata[EPISODE_FIELD],
        "superseded": superseded,
        "warnings": [f"supersede target not found: {sid}" for sid in failed]
        + ([content_warning] if content_warning else []),
        "similar": [s for s in similar if s["score"] >= DEDUPE_NOTICE_SIMILARITY],
    }


def _entity_resolution_maps(
    entries: list[tuple[str, str]], entity_merge_module: Any
) -> tuple[dict[str, str], dict[str, str]]:
    from agent_gateway.services.memory import store as memory_store

    name_map: dict[str, str] = {}
    kind_map: dict[str, str] = {}
    with memory_store.connect() as connection:
        for name, kind in entries:
            eid = entity_merge_module.find_exact_entity(connection, name)
            if eid is None:
                eid = memory_anchors.canonical_entity_id(name)
            if str(eid) == memory_anchor_facts.SELF_ENTITY_ID:
                continue
            name_map[eid] = name
            kind_map[eid] = kind
    return name_map, kind_map


async def _persist_semantics(
    memory_id: str, result: dict[str, Any] | None, *, memory_text: str = ""
) -> None:
    """Store entities/facts mined by the LLM; never block the memory write."""
    if not result or not config.memory_brain_semantic():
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
    if config.memory_anchors_enabled():
        try:
            await asyncio.to_thread(
                memory_anchors.ensure_default_anchors, DEFAULT_USER_ID
            )
            if config.memory_anchors_auto_promote():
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
                ids = sorted(
                    {memory_anchors.canonical_entity_id(name) for name in names if name}
                )
                if ids:
                    await asyncio.to_thread(memory_anchors.auto_promote, ids)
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


async def _extract_semantics(content: str, memory_id: str) -> None:
    """Run the extraction prompt when no similar band triggered the combined call."""
    if not config.memory_brain_semantic() or not llm_client.is_configured():
        return
    try:
        parsed = await memory_entities.extract_batch(
            [{"id": memory_id, "text": content}]
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[entities] extraction failed for {memory_id}: {e}")
        return
    await _persist_semantics(
        memory_id, (parsed or {}).get(memory_id), memory_text=content
    )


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


async def _check_contradiction(
    content: str, similar_items: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if not similar_items or not llm_client.is_configured():
        return None
    items_text = "\n\n---\n\n".join(
        [
            f"[ID: {item.get('id', 'unknown')}] {item.get('content', item.get('memory', ''))}"
            for item in similar_items[
                :CONTRADICTION_TOP_K
            ]  # overfit-allow: 矛盾检测候选窗口由调用方 band 与 top_k 限制
        ]
    )
    from agent_gateway.services.memory import facts as fact_rules

    prompt = prompt_loader.prompt(
        "contradiction",
        items_text=items_text,
        content=content,
        schema=fact_rules.schema_text(prompt_loader.current_lang()),
    )
    raw = await llm_client.achat(
        prompt,
        temperature=0.1,
        retry=llm_client.BACKGROUND_RETRY,
        label="Contradiction check failed",
    )
    return llm_client.parse_json(raw)


def _mark_hot_disputed(memory_id: str, disputed_by: str, reason: str) -> bool:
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
                user_id=DEFAULT_USER_ID,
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
                    user_id=DEFAULT_USER_ID,
                    agent_id=agent_scope,
                    metadata=fallback_meta,
                )
            except Exception:
                return False
        return True
    except Exception:
        return False


def set_processed_bit(memory_id: str, bit: int, value: int) -> bool:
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
    now_iso = datetime.now().isoformat()
    updated, failed, retired, updated_ids, hot_written_ids = 0, [], [], [], []
    for mid in memory_ids:
        old, in_archive = _read_memory_row(mid)
        if not old:
            failed.append(mid)
            continue
        meta = dict(old.get("metadata") or {})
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
            if not in_archive or status == STATUS_ACTIVE:
                hot_written_ids.append(mid)
        else:
            failed.append(mid)
    if hot_written_ids:
        memory_archive.drop_archived_points(get_hot_memory(), hot_written_ids)
    memory_link.record_hot_status(
        updated_ids, status, superseded_by=superseded_by, db_path=db_path
    )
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


def _supersede_older(
    current_id: str, other_id: str, *, db_path: str | None = None
) -> None:
    """Retire the older side of a confirmed contradiction; never both."""
    if not current_id or not other_id or current_id == other_id:
        return
    created = _memory_created_at(current_id, db_path)
    other_created = _memory_created_at(other_id, db_path)
    if not created or not other_created:
        return
    older, newer = (
        (other_id, current_id) if created >= other_created else (current_id, other_id)
    )
    done, _ = _mark_superseded(
        [older], newer, datetime.now().isoformat(), db_path=db_path
    )
    if done:
        _mark_cold_stale(done)


_MAX_CONTRADICTION_TASKS = 5


def _contradiction_band(rows: list[Any], memory_id: str) -> list[dict[str, Any]]:
    """Active neighbours inside the band: closer is a duplicate, farther is unrelated."""
    return [
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("id") != memory_id
        and _memory_status(row.get("metadata")) == STATUS_ACTIVE
        and CONTRADICTION_SIMILARITY_MIN
        <= float(row.get("score") or 0)
        <= CONTRADICTION_SIMILARITY_MAX
    ]


async def _contradiction_check_hot(
    search_text: str, memory_id: str, content_text: str
) -> None:
    if not get_hot_memory():
        return
    try:
        # No rerank passed: MEM0_CONFIG does not configure a reranker, so mem0's internal
        # `if rerank and self.reranker` is always false — passing it is a no-op that only
        # adds confusion.
        similar_raw = get_hot_memory().search(
            search_text,
            top_k=CONTRADICTION_TOP_K,
            threshold=0.0,
            filters={"user_id": DEFAULT_USER_ID},
        )
        similar_list = (
            similar_raw
            if isinstance(similar_raw, list)
            else similar_raw.get("results", [])
        )
        band = _contradiction_band(similar_list, memory_id)
        if not band:
            await _extract_semantics(content_text, memory_id)
        else:
            result = await _check_contradiction(content_text, band)
            await _persist_semantics(memory_id, result, memory_text=content_text)
            if result and result.get("relation") == "contradiction":
                cid, reason = result.get("conflicting_id", ""), result.get("reason", "")
                _mark_hot_disputed(memory_id, cid, reason)
                if cid:
                    _mark_hot_disputed(cid, memory_id, reason)
                    _supersede_older(memory_id, cid)
                logger.info(f"Contradiction detected: {memory_id} <-> {cid} ({reason})")
    except Exception as e:
        logger.warning(f"Hot contradiction check failed: {e}")


_contradiction_queue: asyncio.Queue[Awaitable[Any]] | None = None
_contradiction_workers: set[asyncio.Task[Any]] = set()


async def _contradiction_worker() -> None:
    queue = _contradiction_queue
    while queue is not None:
        coro = await queue.get()
        try:
            await coro
        except Exception as e:  # noqa: BLE001 - one memory must not kill the worker
            logger.warning(f"[contradiction] task failed: {e}")
        finally:
            queue.task_done()


def spawn_contradiction_check(coro: Awaitable[Any]) -> None:
    """Queue a contradiction task; a bounded worker pool keeps backlog off the caller."""
    global _contradiction_queue
    if _contradiction_queue is None:
        _contradiction_queue = asyncio.Queue(maxsize=1000)
    for task in list(_contradiction_workers):
        if task.done():
            _contradiction_workers.discard(task)
    while len(_contradiction_workers) < _MAX_CONTRADICTION_TASKS:
        _contradiction_workers.add(asyncio.create_task(_contradiction_worker()))
    try:
        _contradiction_queue.put_nowait(coro)
    except asyncio.QueueFull:
        logger.warning("[contradiction] queue full; dropping one check")


async def contradiction_check_cold(content: str, point_id: str) -> None:
    if not get_qdrant():
        return
    try:
        vector = embed_query(content)
        if vector is None:
            return
        vec = vector.tolist()
        resp = get_qdrant().query_points(
            collection_name=COLD_COLLECTION, query=vec, limit=CONTRADICTION_TOP_K
        )
        band = [
            r
            for r in resp.points
            if r.id != point_id
            and CONTRADICTION_SIMILARITY_MIN
            <= float(r.score or 0)
            <= CONTRADICTION_SIMILARITY_MAX
        ]
        if not band:
            await _extract_semantics(
                content, await asyncio.to_thread(_cold_node_id, point_id)
            )
        else:
            similar = [
                {"id": r.id, "content": r.payload.get("content", "")} for r in band
            ]
            result = await _check_contradiction(content, similar)
            node_id = await asyncio.to_thread(_cold_node_id, point_id)
            await _persist_semantics(node_id, result, memory_text=content)
            if result and result.get("relation") == "contradiction":
                cid, reason = result.get("conflicting_id", ""), result.get("reason", "")
                for pid in [point_id, cid]:
                    if pid:
                        try:
                            get_qdrant().set_payload(
                                collection_name=COLD_COLLECTION,
                                payload={
                                    "disputed": True,
                                    "disputed_by": cid if pid == point_id else point_id,
                                    "dispute_reason": reason,
                                    DISPUTED_AT_FIELD: datetime.now().isoformat(),
                                },
                                points=[pid],
                            )
                        except Exception:
                            pass
                left = memory_store.find_node_by_point_id(str(point_id))
                right = memory_store.find_node_by_point_id(str(cid))
                if left and right:
                    memory_link.record_dispute(
                        left["node_id"], right["node_id"], reason
                    )
                    left_at = str(left.get("created_at") or "")
                    right_at = str(right.get("created_at") or "")
                    older = (
                        right["node_id"]
                        if left_at and right_at and left_at >= right_at
                        else left["node_id"]
                    )
                    memory_entities.reconcile_superseded_memories(
                        [older],
                        reason="contradiction:contested",
                        now=datetime.now().isoformat(),
                    )
                logger.info(
                    f"Cold contradiction detected: {point_id} <-> {cid} ({reason})"
                )
    except Exception as e:
        logger.warning(f"Cold contradiction check failed: {e}")
