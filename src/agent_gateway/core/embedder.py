"""Shared embedder module for the gateway.

Split out of server.py (2026-08-30, refactor phase 4): fastembed configuration and
the single embedder instance. Shared by the hot layer (server.py's
MEM0_CONFIG/_patch_mem0_fastembed), the cold layer (ColdMemoryArm) and note
vector search. Code moved as-is, no logic changes.

Note: this module does not import mem0/qdrant — server.py's module-level side-effect
ordering (POSTHOG_DISABLED/MEM0_TELEMETRY + _patch_mem0_fastembed before import mem0)
is unaffected.
"""

from __future__ import annotations

import gc
import os
import threading
import time
from collections import OrderedDict
from typing import Any

from collections.abc import Iterable, Iterator
from contextlib import contextmanager

import numpy as np
from fastembed import TextEmbedding

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.models import configured_model_id, model_spec

# ---------------------------------------------------------------------------
# Configuration (same as pre-split server.py; injected by Swift MCPProcessManager via env)
# ---------------------------------------------------------------------------

EMBEDDER_MODEL = configured_model_id()
FASTEMBED_CACHE_DIR = config.fastembed_cache_path()

logger = setup_logging("server")

#: Fallback dims value. **A fallback, not a default**: only used when the model
#: cannot be found in the fastembed metadata. 384 = the dims of `all-MiniLM-L6-v2`,
#: the value hardcoded before this mechanism was introduced (so the default path
#: is byte-for-byte unchanged).
_FALLBACK_EMBEDDER_DIMS = 384

#: Field names of the fastembed metadata (`TextEmbedding.list_supported_models()`
#: entries). They are single-source constants because they are **external library
#: field names**: when the library renames them, it fails loudly here in one place,
#: instead of every lookup silently returning nothing and falling back across the board.
_META_MODEL_FIELD = "model"
_META_DIM_FIELD = "dim"


def resolve_embedder_dims(
    model_name: str, *, fallback: int = _FALLBACK_EMBEDDER_DIMS
) -> int:
    """Resolve a model's vector dims from the fastembed metadata.

    Dims are an **intrinsic property of the model**, so they are read only from
    fastembed's own metadata: having Swift inject them would mean building a second
    "model name → dims" mapping, which is bound to drift from the real value (swap
    the model, forget to update the mapping → collection dims no longer match vector
    dims). A missing entry / unusable field / lookup exception all fall back to
    `fallback` and log a warning.

    Pure metadata read: no ONNX model is loaded and no network is used (measured at
    ~30 entries, the cost is negligible).
    """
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
        f"falling back to {fallback} dims. If this model's dims are not {fallback}, "
        "vector search will fail on a dims mismatch — check the EMBEDDER_MODEL spelling first"
    )
    return fallback


#: Vector dims of the current embedder (resolved from model metadata, see `resolve_embedder_dims`).
EMBEDDER_DIMS = resolve_embedder_dims(EMBEDDER_MODEL)

#: Model descriptor: id, tag and the query/doc prefixes the model expects.
EMBEDDER_SPEC = model_spec(EMBEDDER_MODEL, EMBEDDER_DIMS)


def describe_dim_mismatch(existing_dims: int | None, expected_dims: int) -> str | None:
    """Remediation advice when the collection dims disagree with the current embedder
    dims; returns None when they match or cannot be determined.

    Why an explicit error is required: **collection dims are fixed at first creation**.
    After swapping the model (dims change) the old vectors are not comparable with the
    new query vectors, and Qdrant raises a dimension error on query — while
    `ColdMemoryArm.retrieve` swallows the exception into a single warning, presenting as
    "cold-layer search silently fails, users just see fewer results". Calling it out at
    startup is far cheaper than tracing back from "the search results look wrong".
    """
    if existing_dims is None or existing_dims == expected_dims:
        return None
    return (
        f"Cold-layer collection dims mismatch: collection has {existing_dims} dims, the "
        f"current embedder {EMBEDDER_MODEL!r} has {expected_dims} dims. Remediation "
        f"(collection dims are immutable): revert to the original model "
        f"(EMBEDDER_MODEL / config.yaml mcp.embedderModel), or delete the cold-layer "
        f"collection so it is recreated with the new dims and all vectors are rescanned"
    )


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


#: Seconds without an active session before the model is released; 0 = keep resident.
IDLE_UNLOAD_SECONDS = config.embedder_idle_unload_seconds()

_shared_embedder: TextEmbedding | None = None
_embedder_users = 0
_embedder_last_used = time.monotonic()
_embedder_lock = threading.RLock()
_unload_thread: threading.Thread | None = None


def _get_shared_embedder() -> TextEmbedding | None:
    """Load the model on first use.

    Optimizations: enable_cpu_mem_arena=False disables ONNX Runtime's CPU arena
    pre-allocation (which mallocs a ~1GB block by default); threads=1 limits the thread
    count; CPUExecutionProvider avoids the extra memory of the CoreML/Azure providers.
    The lock keeps concurrent callers from loading a second copy.
    """
    global _shared_embedder, _embedder_last_used
    with _embedder_lock:
        if _shared_embedder is None:
            try:
                _shared_embedder = TextEmbedding(
                    model_name=EMBEDDER_MODEL,
                    cache_dir=FASTEMBED_CACHE_DIR,
                    threads=1,
                    providers=["CPUExecutionProvider"],
                    enable_cpu_mem_arena=False,
                )
                logger.info(f"Embedder loaded: {EMBEDDER_MODEL}")
            except Exception as e:
                logger.warning(f"Shared embedder init failed (retry on next call): {e}")
        if _shared_embedder is not None:
            _embedder_last_used = time.monotonic()
        return _shared_embedder


def _ensure_unload_thread() -> None:
    global _unload_thread
    if IDLE_UNLOAD_SECONDS <= 0:
        return
    with _embedder_lock:
        if _unload_thread is None:
            _unload_thread = threading.Thread(
                target=_unload_loop, name="embedder-idle-unload", daemon=True
            )
            _unload_thread.start()


def _unload_loop() -> None:
    interval = max(5.0, min(60.0, IDLE_UNLOAD_SECONDS / 2))
    while True:
        time.sleep(interval)
        unload_if_idle()


def unload_if_idle(now: float | None = None) -> bool:
    """Release the model when unused for `IDLE_UNLOAD_SECONDS`; True when released."""
    global _shared_embedder
    if IDLE_UNLOAD_SECONDS <= 0:
        return False
    with _embedder_lock:
        if _shared_embedder is None or _embedder_users > 0:
            return False
        current = time.monotonic() if now is None else now
        if current - _embedder_last_used < IDLE_UNLOAD_SECONDS:
            return False
        released = _shared_embedder
        _shared_embedder = None
    del released
    gc.collect()
    logger.info(
        f"Embedder released after {IDLE_UNLOAD_SECONDS}s idle: {EMBEDDER_MODEL}"
    )
    return True


@contextmanager
def embedder_session() -> Iterator[TextEmbedding | None]:
    """Yield the shared embedder for the duration of one call.

    The model is not unloaded while any session is active, so long batch jobs keep
    their handle; releasing the last session restarts the idle timer.
    """
    global _embedder_users
    _ensure_unload_thread()
    with _embedder_lock:
        emb = _get_shared_embedder()
        if emb is not None:
            _embedder_users += 1
    if emb is None:
        yield None
        return
    try:
        yield emb
    finally:
        with _embedder_lock:
            _embedder_users -= 1
            _embedder_last_used = time.monotonic()


class PooledEmbedder:
    """mem0-facing handle that borrows the shared model per call instead of holding
    its own copy."""

    def __init__(self, embedding_size: int):
        self.embedding_size = embedding_size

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
        encode = (
            EMBEDDER_SPEC.encode_query
            if action in ("search", "query")
            else EMBEDDER_SPEC.encode_doc
        )
        encoded = [encode(str(doc)) for doc in docs]
        with embedder_session() as emb:
            if emb is None:
                raise RuntimeError("embedder unavailable")
            yield from emb.embed(encoded, **kwargs)


def embed_doc(text: str) -> np.ndarray | None:
    """Embed one document-side string via the configured doc prefix."""
    with embedder_session() as emb:
        if emb is None:
            return None
        vectors = list(emb.embed([EMBEDDER_SPEC.encode_doc(str(text))]))
    if not vectors:
        return None
    return np.asarray(vectors[0], dtype=np.float32)


def embedder_loaded() -> bool:
    """True when the shared embedder is already loaded in this process."""
    return _shared_embedder is not None


def embed_texts(texts: list[str]) -> list[np.ndarray]:
    """Embed passages (document side); empty input or no embedder returns []."""
    if not texts:
        return []
    with embedder_session() as emb:
        if emb is None:
            return []
        return [
            np.asarray(vec, dtype=np.float32)
            for vec in emb.embed([EMBEDDER_SPEC.encode_doc(text) for text in texts])
        ]


# ---------------------------------------------------------------------------
# Query vector cache
# ---------------------------------------------------------------------------

#: Query-embedding LRU capacity (entries). 0 disables caching.
_QUERY_CACHE_SIZE = int(os.environ.get("EMBED_QUERY_CACHE_SIZE", "64"))
_query_cache: OrderedDict[str, np.ndarray] = OrderedDict()
_query_cache_lock = threading.Lock()


def embed_query(text: str) -> np.ndarray | None:
    """Embed a single query string, with a small LRU cache. Returns None when the
    embedder is unavailable.

    Within one agent turn, several search tools are often called concurrently with the
    same query and each used to embed it independently. Query
    embedding is a pure function, ~45ms per call, so the cache eliminates this
    duplicated work. Note that mem0 internally uses its own embedder and does not go
    through this function, so that path cannot be shared.

    Returns a float32 ndarray. **Read-only for callers** — the object itself is stored
    in the cache.
    """
    if _QUERY_CACHE_SIZE > 0:
        with _query_cache_lock:
            hit = _query_cache.get(text)
            if hit is not None:
                _query_cache.move_to_end(text)
                return hit

    with embedder_session() as emb:
        if emb is None:
            return None
        vec = np.asarray(
            list(emb.embed([EMBEDDER_SPEC.encode_query(text)]))[0], dtype=np.float32
        )

    if _QUERY_CACHE_SIZE > 0:
        with _query_cache_lock:
            _query_cache[text] = vec
            _query_cache.move_to_end(text)
            while len(_query_cache) > _QUERY_CACHE_SIZE:
                _query_cache.popitem(last=False)
    return vec


def count_tokens(text: str) -> int | None:
    """Token count before truncation, or None when the tokenizer is unavailable."""
    with embedder_session() as emb:
        if emb is None:
            return None
        counter = getattr(getattr(emb, "model", emb), "token_count", None)
        if not callable(counter):
            return None
        try:
            return int(counter(text))
        except Exception as e:  # noqa: BLE001 - a missing count must not stop calibration
            logger.warning(f"Token count failed: {e}")
            return None
