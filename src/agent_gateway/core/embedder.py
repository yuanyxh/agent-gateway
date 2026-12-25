"""Layout-scoped fastembed instances, query cache and embedding helpers."""

from __future__ import annotations

import gc
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
from fastembed import TextEmbedding

from agent_gateway.core.log_utils import setup_logging

if TYPE_CHECKING:
    from agent_gateway.core.settings import StorageLayout

logger = setup_logging("server")

_FALLBACK_EMBEDDER_DIMS = 384
_META_MODEL_FIELD = "model"
_META_DIM_FIELD = "dim"

LayoutKey = tuple[str, str, int]


def resolve_embedder_dims(
    model_name: str, *, fallback: int = _FALLBACK_EMBEDDER_DIMS
) -> int:
    """Resolve a model's vector dims from fastembed metadata."""
    try:
        for entry in TextEmbedding.list_supported_models():
            if entry.get(_META_MODEL_FIELD) != model_name:
                continue
            dim = entry.get(_META_DIM_FIELD)
            if isinstance(dim, int) and dim > 0:
                return dim
            logger.warning(
                f"fastembed metadata for {model_name!r} has unusable "
                f"{_META_DIM_FIELD}={dim!r}; falling back to {fallback} dims"
            )
            return fallback
    except Exception as e:
        logger.warning(
            f"fastembed metadata lookup failed ({type(e).__name__}: {e}); "
            f"falling back to {fallback} dims"
        )
        return fallback

    logger.warning(
        f"Model {model_name!r} is not in fastembed supported models; "
        f"falling back to {fallback} dims"
    )
    return fallback


def describe_dim_mismatch(
    existing_dims: int | None,
    expected_dims: int,
    model: str = "",
) -> str | None:
    """Remediation advice when collection dims disagree with current embedder dims."""
    if existing_dims is None or existing_dims == expected_dims:
        return None
    subject = f"the current embedder {model!r}" if model else "the current embedder"
    return (
        f"Cold-layer collection dims mismatch: collection has {existing_dims} dims, "
        f"{subject} has {expected_dims} dims. Remediation (collection dims are "
        "immutable): revert to the original model or delete the cold-layer "
        "collection so it is recreated and vectors are rescanned"
    )


def _default_layout() -> StorageLayout:
    from agent_gateway.core.settings import StorageLayout
    from agent_gateway.core.tenant import TenantContext

    return StorageLayout.from_config(TenantContext.default_local())


def _resolve_layout(layout: StorageLayout | None) -> StorageLayout:
    return layout if layout is not None else _default_layout()


def _layout_key(layout: StorageLayout) -> LayoutKey:
    return (
        layout.embedder_model,
        layout.fastembed_cache_dir,
        layout.embedder_dims,
    )


@dataclass
class _EmbedderState:
    layout: StorageLayout
    users: int = 0
    last_used: float = 0.0
    embedder: TextEmbedding | None = None


_states: dict[LayoutKey, _EmbedderState] = {}
_embedder_lock = threading.RLock()
_unload_thread: threading.Thread | None = None


def _ensure_unload_thread(layout: StorageLayout) -> None:
    global _unload_thread
    if layout.embedder_idle_unload_seconds <= 0:
        return
    with _embedder_lock:
        if _unload_thread is None or not _unload_thread.is_alive():
            _unload_thread = threading.Thread(
                target=_unload_loop, name="embedder-idle-unload", daemon=True
            )
            _unload_thread.start()


def _state_for(layout: StorageLayout) -> _EmbedderState:
    key = _layout_key(layout)
    with _embedder_lock:
        state = _states.get(key)
        if state is None:
            state = _EmbedderState(layout=layout, last_used=time.monotonic())
            _states[key] = state
        else:
            state.layout = layout
        if state.embedder is None:
            try:
                state.embedder = TextEmbedding(
                    model_name=layout.embedder_model,
                    cache_dir=layout.fastembed_cache_dir,
                    threads=1,
                    providers=["CPUExecutionProvider"],
                    enable_cpu_mem_arena=False,
                )
                logger.info(
                    f"Embedder loaded: {layout.embedder_model} "
                    f"(cache={layout.fastembed_cache_dir})"
                )
            except Exception as e:
                logger.warning(f"Shared embedder init failed (retry on next call): {e}")
        if state.embedder is not None:
            state.last_used = time.monotonic()
        return state


def _unload_interval() -> float:
    with _embedder_lock:
        idles = [
            state.layout.embedder_idle_unload_seconds
            for state in _states.values()
            if state.layout.embedder_idle_unload_seconds > 0
        ]
    if not idles:
        return 60.0
    return max(5.0, min(60.0, min(idles) / 2))


def _unload_loop() -> None:
    while True:
        time.sleep(_unload_interval())
        unload_if_idle()


def unload_if_idle(now: float | None = None) -> bool:
    """Release embedders idle beyond their layout threshold; True when released."""
    current = time.monotonic() if now is None else now
    released_any = False
    with _embedder_lock:
        for state in _states.values():
            idle = state.layout.embedder_idle_unload_seconds
            if idle <= 0 or state.embedder is None or state.users > 0:
                continue
            if current - state.last_used < idle:
                continue
            state.embedder = None
            released_any = True
            logger.info(
                f"Embedder released after {idle}s idle: {state.layout.embedder_model}"
            )
    if released_any:
        gc.collect()
    return released_any


@contextmanager
def embedder_session(
    layout: StorageLayout | None = None,
) -> Iterator[TextEmbedding | None]:
    """Yield the layout-scoped embedder for one call."""
    resolved = _resolve_layout(layout)
    _ensure_unload_thread(resolved)
    state = _state_for(resolved)
    emb = state.embedder
    if emb is not None:
        with _embedder_lock:
            state.users += 1
    if emb is None:
        yield None
        return
    try:
        yield emb
    finally:
        with _embedder_lock:
            state.users -= 1
            state.last_used = time.monotonic()


class PooledEmbedder:
    """mem0-facing handle that borrows the layout's shared model per call."""

    def __init__(
        self, embedding_size: int, layout: StorageLayout | None = None
    ) -> None:
        self.embedding_size = embedding_size
        self._layout = layout

    def embed(
        self,
        documents: str | Iterable[object],
        action: str | None = None,
        **kwargs: Any,
    ) -> Iterator[np.ndarray]:
        docs: list[object]
        if isinstance(documents, str):
            docs = [documents]
        else:
            docs = list(documents)
        layout = _resolve_layout(self._layout)
        encode = (
            layout.embedder_spec.encode_query
            if action in ("search", "query")
            else layout.embedder_spec.encode_doc
        )
        encoded = [encode(str(doc)) for doc in docs]
        with embedder_session(layout) as emb:
            if emb is None:
                raise RuntimeError("embedder unavailable")
            yield from emb.embed(encoded, **kwargs)


def embed_doc(text: str, layout: StorageLayout | None = None) -> np.ndarray | None:
    """Embed one document-side string via the configured doc prefix."""
    resolved = _resolve_layout(layout)
    with embedder_session(resolved) as emb:
        if emb is None:
            return None
        vectors = list(emb.embed([resolved.embedder_spec.encode_doc(str(text))]))
    if not vectors:
        return None
    return np.asarray(vectors[0], dtype=np.float32)


def embedder_loaded(layout: StorageLayout | None = None) -> bool:
    """True when the shared embedder for the layout is already loaded."""
    with _embedder_lock:
        if layout is None:
            return any(state.embedder is not None for state in _states.values())
        state = _states.get(_layout_key(layout))
        return state is not None and state.embedder is not None


def embed_texts(
    texts: list[str], layout: StorageLayout | None = None
) -> list[np.ndarray]:
    """Embed passages (document side); empty input or no embedder returns []."""
    if not texts:
        return []
    resolved = _resolve_layout(layout)
    with embedder_session(resolved) as emb:
        if emb is None:
            return []
        encode = resolved.embedder_spec.encode_doc
        return [
            np.asarray(vec, dtype=np.float32)
            for vec in emb.embed([encode(text) for text in texts])
        ]


_query_caches: dict[tuple[LayoutKey, str, str], OrderedDict[str, np.ndarray]] = {}
_query_cache_lock = threading.Lock()


def _query_cache_size() -> int:
    try:
        return max(0, int(os.environ.get("EMBED_QUERY_CACHE_SIZE", "128")))
    except ValueError:
        return 128


def _query_scope_key() -> tuple[str, str]:
    from agent_gateway.core.scope import current_scope_filter, current_scope_ref
    from agent_gateway.core.tenant import current_tenant_context

    ctx = current_tenant_context()
    scope_ref = current_scope_ref()
    filt = current_scope_filter()
    tenant_id = str(ctx.tenant_id) if ctx is not None else "local"
    scope_id = str(scope_ref.scope_id) if scope_ref is not None else ""
    if not scope_id and filt is not None:
        scope_id = str(filt.active_scope_id or "")
    if not scope_id and ctx is not None:
        scope_id = f"personal:{tenant_id}:{ctx.user_id}"
    return tenant_id, scope_id


def embed_query(text: str, layout: StorageLayout | None = None) -> np.ndarray | None:
    """Embed a single query string with a tenant/scope-scoped LRU cache."""
    resolved = _resolve_layout(layout)
    cache_key = (_layout_key(resolved), *_query_scope_key())
    size = _query_cache_size()
    with _query_cache_lock:
        cache = _query_caches.setdefault(cache_key, OrderedDict())
        if size > 0:
            hit = cache.get(text)
            if hit is not None:
                cache.move_to_end(text)
                return hit

    with embedder_session(resolved) as emb:
        if emb is None:
            return None
        encode = resolved.embedder_spec.encode_query
        vec = np.asarray(list(emb.embed([encode(text)]))[0], dtype=np.float32)

    if size > 0:
        with _query_cache_lock:
            cache = _query_caches.setdefault(cache_key, OrderedDict())
            cache[text] = vec
            cache.move_to_end(text)
            while len(cache) > size:
                cache.popitem(last=False)
    return vec


def count_tokens(text: str, layout: StorageLayout | None = None) -> int | None:
    """Token count before truncation, or None when the tokenizer is unavailable."""
    with embedder_session(layout) as emb:
        if emb is None:
            return None
        counter = getattr(getattr(emb, "model", emb), "token_count", None)
        if not callable(counter):
            return None
        try:
            return int(counter(text))
        except Exception as e:
            logger.warning(f"Token count failed: {e}")
            return None
