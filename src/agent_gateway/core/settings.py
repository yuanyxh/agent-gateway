"""Pure media constants plus tenant-scoped layout and tuning values."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

from agent_gateway.core import config
from agent_gateway.core.memory_lifecycle import (
    ARCHIVED_AT_FIELD as ARCHIVED_AT_FIELD,
    COLD_SOURCE_MEMORY_IDS_FIELD as COLD_SOURCE_MEMORY_IDS_FIELD,
    COLD_STALE_FIELD as COLD_STALE_FIELD,
    DELETED_AT_FIELD as DELETED_AT_FIELD,
    DISPUTED_AT_FIELD as DISPUTED_AT_FIELD,
    EPISODE_FIELD as EPISODE_FIELD,
    PROCESSED_CONSUMED_MASK as PROCESSED_CONSUMED_MASK,
    PROCESSED_FIELD as PROCESSED_FIELD,
    PROCESSED_RETIRED_MASK as PROCESSED_RETIRED_MASK,
    PROCESSED_SUMMARIZED_MASK as PROCESSED_SUMMARIZED_MASK,
    REVISION_FIELD as REVISION_FIELD,
    STATUS_ACTIVE as STATUS_ACTIVE,
    STATUS_ARCHIVED as STATUS_ARCHIVED,
    STATUS_DELETED as STATUS_DELETED,
    STATUS_FIELD as STATUS_FIELD,
    STATUS_HIDDEN as STATUS_HIDDEN,
    STATUS_SUPERSEDED as STATUS_SUPERSEDED,
    SUPERSEDED_AT_FIELD as SUPERSEDED_AT_FIELD,
    SUPERSEDED_BY_FIELD as SUPERSEDED_BY_FIELD,
    SUPERSES_FIELD as SUPERSES_FIELD,
)
from agent_gateway.core.models import (
    ModelSpec,
    index_name,
    model_spec,
    model_tag,
)
from agent_gateway.core.tenant import TenantContext

PROCESSED_MAX_BIT = 7

ERR_MEMORY_IDS_EMPTY = "memory_ids must not be empty"
ERR_VALUE_INVALID = "value must be 0 (reset) or 1 (set)"
ERR_BIT_VALUE_NOT_INT = "bit/value must be integers"
ERR_HOT_LAYER_NOT_READY = "Hot layer not initialized"

DEFAULT_NOTE_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".txt",
    ".py",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
)


def err_bit_out_of_range(bit: int | None = None) -> str:
    """Out-of-range text for bit; the actual value is appended when provided."""
    return f"bit out of range 0-{PROCESSED_MAX_BIT}" + (
        "" if bit is None else f": {bit}"
    )


def tenant_collection_namespace(context: TenantContext) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", context.tenant_id.lower()).strip("_")[:24]
    identity = f"{context.tenant_id}\0{context.root}".encode()
    digest = hashlib.sha256(identity).hexdigest()[:8]
    return f"t_{slug or 'tenant'}_{digest}"


@dataclass(frozen=True)
class StorageLayout:
    qdrant_path: str
    mem0_qdrant_path: str
    model_tag: str
    cold_collection: str
    embedder_model: str
    embedder_spec: ModelSpec
    embedder_dims: int
    fastembed_cache_dir: str
    embedder_idle_unload_seconds: int = 0
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    hot_collection: str = "mem0"
    collection_namespace: str = ""

    @property
    def qdrant_remote(self) -> bool:
        return bool(self.qdrant_url)

    @classmethod
    def from_config(cls, context: TenantContext) -> StorageLayout:
        from agent_gateway.core.embedder import resolve_embedder_dims

        model = config.embedder_model(context)
        dims = resolve_embedder_dims(model)
        tag = model_tag(model)
        url = config.qdrant_url(context)
        api_key = config.qdrant_api_key(context)
        hot_collection = "mem0"
        cold_collection = index_name("knowledge_base", tag)
        qdrant = config.qdrant_path(context)
        mem0_qdrant = os.path.join(qdrant, index_name("mem0", tag))
        namespace = ""
        if url:
            namespace = tenant_collection_namespace(context)
            cold_collection = f"{cold_collection}_{namespace}"
            hot_collection = f"{index_name('mem0', tag)}_{namespace}"
            qdrant = ""
            mem0_qdrant = ""
        return cls(
            qdrant_path=qdrant,
            mem0_qdrant_path=mem0_qdrant,
            model_tag=tag,
            cold_collection=cold_collection,
            embedder_model=model,
            embedder_spec=model_spec(model, dims),
            embedder_dims=dims,
            fastembed_cache_dir=config.fastembed_cache_path(context),
            embedder_idle_unload_seconds=config.embedder_idle_unload_seconds(context),
            qdrant_url=url,
            qdrant_api_key=api_key,
            hot_collection=hot_collection,
            collection_namespace=namespace,
        )


@dataclass(frozen=True)
class MemoryTuning:
    hot_init_max_retries: int
    hot_init_retry_base: float
    hot_init_retry_max: float
    hot_init_runtime_cooldown: int
    hot_init_max_runtime_failures: int
    default_heat_score: float
    heat_increment: float
    heat_max: float
    heat_decay_per_day: float
    dedupe_top_k: int
    dedupe_exact_similarity: float
    dedupe_notice_similarity: float
    episode_inherit_similarity: float
    episode_expand_top_n: int
    episode_expand_per_group: int
    episode_expand_decay: float
    episode_max_group_size: int
    episode_cold_lookup_limit: int
    episode_cold_min_similarity: float
    archive_days: int
    archive_interval_hours: int
    contradiction_similarity_min: float
    contradiction_similarity_max: float
    contradiction_top_k: int
    consistency_candidate_max: int
    consistency_batch_size: int
    consistency_min_confidence: float
    memory_max_content_chars: int | None
    memory_protect_importance: int | None
    memory_max_summaries: int | None
    memory_max_summaries_per_episode: int | None

    @classmethod
    def from_config(cls, context: TenantContext) -> MemoryTuning:
        return cls(
            hot_init_max_retries=config.cfg_int(
                "memory.hotInit.maxRetries", 3, context=context
            ),
            hot_init_retry_base=config.cfg_float(
                "memory.hotInit.retryBase", 0.5, context=context
            ),
            hot_init_retry_max=config.cfg_float(
                "memory.hotInit.retryMax", 8.0, context=context
            ),
            hot_init_runtime_cooldown=config.cfg_int(
                "memory.hotInit.runtimeCooldownSeconds", 60, context=context
            ),
            hot_init_max_runtime_failures=config.cfg_int(
                "memory.hotInit.maxRuntimeFailures", 5, context=context
            ),
            default_heat_score=config.cfg_float(
                "memory.heat.defaultScore", 1.0, context=context
            ),
            heat_increment=config.cfg_float(
                "memory.heat.increment", 0.1, context=context
            ),
            heat_max=config.cfg_float("memory.heat.max", 1.0, context=context),
            heat_decay_per_day=config.cfg_float(
                "memory.heat.decayPerDay", 0.01, context=context
            ),
            dedupe_top_k=config.cfg_int("memory.dedupe.topK", 3, context=context),
            dedupe_exact_similarity=config.cfg_float(
                "memory.dedupe.exactSimilarity", 0.97, context=context
            ),
            dedupe_notice_similarity=config.cfg_float(
                "memory.dedupe.noticeSimilarity", 0.90, context=context
            ),
            episode_inherit_similarity=config.cfg_float(
                "memory.episode.inheritSimilarity", 0.65, context=context
            ),
            episode_expand_top_n=config.cfg_int(
                "memory.episode.expandTopN", 3, context=context
            ),
            episode_expand_per_group=config.cfg_int(
                "memory.episode.expandPerGroup", 3, context=context
            ),
            episode_expand_decay=config.cfg_float(
                "memory.episode.expandDecay", 0.98, context=context
            ),
            episode_max_group_size=config.cfg_int(
                "memory.episode.maxGroupSize", 8, context=context
            ),
            episode_cold_lookup_limit=config.cfg_int(
                "memory.episode.coldLookupLimit", 200, context=context
            ),
            episode_cold_min_similarity=config.cfg_float(
                "memory.episode.coldMinSimilarity", 0.45, context=context
            ),
            archive_days=config.cfg_int("memory.archive.days", 90, context=context),
            archive_interval_hours=config.cfg_int(
                "memory.archive.intervalHours", 24, context=context
            ),
            contradiction_similarity_min=config.cfg_float(
                "memory.contradiction.similarityMin", 0.4, context=context
            ),
            contradiction_similarity_max=config.cfg_float(
                "memory.contradiction.similarityMax", 0.75, context=context
            ),
            contradiction_top_k=config.cfg_int(
                "memory.contradiction.topK", 5, context=context
            ),
            consistency_candidate_max=config.cfg_int(
                "memory.consistency.candidateMax", 200, context=context
            ),
            consistency_batch_size=config.cfg_int(
                "memory.consistency.batchSize", 20, context=context
            ),
            consistency_min_confidence=config.cfg_float(
                "memory.consistency.minConfidence", 0.8, context=context
            ),
            memory_max_content_chars=config.memory_max_content_chars(context),
            memory_protect_importance=config.memory_protect_importance(context),
            memory_max_summaries=config.memory_max_summaries(context),
            memory_max_summaries_per_episode=config.memory_max_summaries_per_episode(
                context
            ),
        )


@dataclass(frozen=True)
class SummarySettings:
    model: str
    api_url: str
    temperature: float
    api_key: str

    @classmethod
    def from_config(cls, context: TenantContext) -> SummarySettings:
        return cls(
            model=config.summary_model(context),
            api_url=config.summary_api_url(context),
            temperature=config.cfg_float(
                "memory.summary.llmTemperature", 0.1, context=context
            ),
            api_key=config.ai_api_key(context),
        )


@dataclass(frozen=True)
class NotesSettings:
    notes_dir: str
    exclude_dirs: frozenset[str]
    extensions: tuple[str, ...]

    @classmethod
    def from_config(cls, context: TenantContext) -> NotesSettings:
        base = config.notes_dir(context)
        from agent_gateway.core.scope import current_principal, current_scope_filter

        principal = current_principal()
        if base and principal is not None and principal.mode != "local":
            bound = current_scope_filter()
            scope_id = (
                bound.active_scope_id
                if bound is not None
                else principal.active_scope_id
            )
            if not scope_id:
                base = ""
            else:
                root = os.path.realpath(base)
                scoped = os.path.realpath(os.path.join(root, "scopes", scope_id))
                if scoped != root and not scoped.startswith(root + os.sep):
                    base = ""
                else:
                    base = scoped
        return cls(
            notes_dir=base,
            exclude_dirs=frozenset(config.note_exclude_dirs(context)),
            extensions=config.note_extensions(DEFAULT_NOTE_EXTENSIONS, context=context),
        )
