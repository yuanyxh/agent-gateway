"""Embedding model identity: tags, index names and descriptors."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any

DEFAULT_MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"


def configured_model_id(context: Any = None) -> str:
    from agent_gateway.core.config import embedder_model

    return embedder_model(context)


@dataclass(frozen=True)
class ModelSpec:
    """Embedding model descriptor.

    Prefixes and dims are data, not code branches: switching models must not add
    `if model.startswith(...)` anywhere in the pipeline.
    """

    id: str
    tag: str
    dims: int
    query_prefix: str = ""
    doc_prefix: str = ""
    max_tokens: int = 512

    @property
    def identity(self) -> str:
        base = f"{self.tag}:{self.dims}"
        if not self.query_prefix and not self.doc_prefix:
            return base
        digest = hashlib.sha1(
            f"{self.query_prefix}\0{self.doc_prefix}".encode()
        ).hexdigest()[:8]
        return f"{base}:{digest}"

    def encode_query(self, text: str) -> str:
        return f"{self.query_prefix}{text}"

    def encode_doc(self, text: str) -> str:
        return f"{self.doc_prefix}{text}"


_MODEL_TAGS = {
    "sentence-transformers/all-MiniLM-L6-v2": "minilm384",
    "jinaai/jina-embeddings-v2-base-zh": "jinazh768",
}

#: Model input limits, from fastembed's model metadata. Input past these is
#: truncated by the tokenizer, so calibration reports how often it happens.
_MODEL_MAX_TOKENS = {
    "sentence-transformers/all-MiniLM-L6-v2": 256,
    "jinaai/jina-embeddings-v2-base-zh": 8192,
}
#: Conservative limit for a model absent from the table above.
DEFAULT_MAX_TOKENS = 512


#: Tag of the model whose index names predate versioning; it keeps the bare names.
LEGACY_TAG = "minilm384"


def index_name(base: str, tag: str) -> str:
    """Collection / table name for a model: the legacy tag keeps the bare name."""
    return base if tag == LEGACY_TAG else f"{base}_{tag}"


def model_tag(model_id: str) -> str:
    """Short tag used for index names and threshold tables."""
    known = _MODEL_TAGS.get(model_id)
    if known:
        return known
    return "".join(ch for ch in model_id.split("/")[-1] if ch.isalnum()).lower()[:16]


def model_spec(model_id: str, dims: int) -> ModelSpec:
    return ModelSpec(
        id=model_id,
        tag=model_tag(model_id),
        dims=dims,
        query_prefix=os.environ.get("EMBEDDER_QUERY_PREFIX", ""),
        doc_prefix=os.environ.get("EMBEDDER_DOC_PREFIX", ""),
        max_tokens=_MODEL_MAX_TOKENS.get(model_id, DEFAULT_MAX_TOKENS),
    )
