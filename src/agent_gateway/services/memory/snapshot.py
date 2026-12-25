"""Qdrant memory snapshot export, validation, and restore."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from qdrant_client import QdrantClient
from qdrant_client.models import (
    DeleteAlias,
    DeleteAliasOperation,
    Distance,
    PointStruct,
    SparseVectorParams,
    VectorParams,
)

from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_SNAPSHOT_EMBEDDER_MISMATCH,
    ERROR_SNAPSHOT_INCOMPLETE,
    ERROR_SNAPSHOT_INVALID_MANIFEST,
    ERROR_SNAPSHOT_INVALID_STATE,
    ERROR_SNAPSHOT_LOCKED,
    ERROR_SNAPSHOT_MISSING_DIR,
    ERROR_SNAPSHOT_POINT_MISMATCH,
    ERROR_SNAPSHOT_QUOTA_EXCEEDED,
    ERROR_SNAPSHOT_TIMEOUT,
    error_http_status,
    format_utc_timestamp,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import (
    BoundaryError,
    JsonValue,
    require_int,
    require_object,
    require_string,
)
from agent_gateway.services.memory import schedule_status

logger = setup_logging("server")

SNAPSHOT_SCHEMA = "agent-gateway/memory-snapshot/v1"
SNAPSHOT_SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"
SHARDS_DIR = "shards"
DEFAULT_BATCH_SIZE = 256
MAX_BATCH_SIZE = 10_000
STORE_IDS = ("cold", "hot")
CLI_ENTRY_NAME = "memorySnapshot"
CLI_EXIT_CODES = {
    "ok": 0,
    "operation_error": 1,
    "invalid_request": 2,
}


class SnapshotError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, namespace: str = "memory"):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code
        self.namespace = namespace
        if code == ERROR_INVALID_REQUEST:
            self.http_status = 400
        else:
            status = error_http_status(code, namespace)
            self.http_status = int(status) if isinstance(status, int) else 400


def _embedder_identity(
    context: TenantContext | None = None,
) -> dict[str, JsonValue]:
    ctx = context if context is not None else TenantContext.default_local()
    layout = StorageLayout.from_config(ctx)
    spec = layout.embedder_spec
    return {
        "model": layout.embedder_model,
        "tag": spec.tag,
        "dims": int(layout.embedder_dims),
        "identity": spec.identity,
        "query_prefix": spec.query_prefix,
        "doc_prefix": spec.doc_prefix,
        "max_tokens": int(spec.max_tokens),
    }


def _jsonable(value: Any) -> JsonValue:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return _jsonable(dump(mode="json"))
    return str(value)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def _point_dict(point: Any) -> dict[str, JsonValue]:
    point_id = getattr(point, "id", None)
    payload = getattr(point, "payload", None)
    vector = getattr(point, "vector", None)
    if isinstance(point, dict):
        point_id = point.get("id", point_id)
        payload = point.get("payload", payload)
        vector = point.get("vector", vector)
    return {
        "id": _jsonable(point_id),
        "vector": _jsonable(vector),
        "payload": _jsonable(payload or {}),
    }


def _payload_count(payload: Any) -> int:
    return 1 if isinstance(payload, dict) and payload else 0


def _vector_spec_from_info(info: Any) -> dict[str, JsonValue]:
    vectors = getattr(getattr(info, "config", None), "params", None)
    vectors = getattr(vectors, "vectors", None)
    if vectors is None:
        return {"kind": "none"}
    size = getattr(vectors, "size", None)
    if isinstance(size, int):
        distance = getattr(vectors, "distance", None)
        distance = getattr(distance, "value", distance)
        return {
            "kind": "dense",
            "size": int(size),
            "distance": str(distance or "Cosine"),
        }
    if isinstance(vectors, dict):
        named: dict[str, JsonValue] = {}
        for name, cfg in vectors.items():
            item_size = getattr(cfg, "size", None)
            distance = getattr(cfg, "distance", None)
            distance = getattr(distance, "value", distance)
            named[str(name)] = {
                "size": int(item_size or 0),
                "distance": str(distance or "Cosine"),
            }
        return {"kind": "named", "vectors": named}
    return {"kind": "none"}


def _sparse_names(info: Any) -> list[str]:
    sparse = getattr(
        getattr(getattr(info, "config", None), "params", None), "sparse_vectors", None
    )
    if isinstance(sparse, dict):
        return sorted(str(key) for key in sparse)
    return []


def _int_of(value: JsonValue | None) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _dims_from_spec(spec: Mapping[str, Any]) -> list[int]:
    kind = spec.get("kind")
    if kind == "dense":
        return [int(spec.get("size") or 0)]
    if kind == "named":
        vectors = spec.get("vectors")
        if not isinstance(vectors, Mapping):
            return []
        return [
            int(item.get("size") or 0)
            for item in vectors.values()
            if isinstance(item, Mapping)
        ]
    return []


def _is_sparse_vector(value: Mapping[str, Any]) -> bool:
    return "indices" in value and "values" in value


def _vector_dim_of_vector(vector: Any) -> list[int]:
    if isinstance(vector, list):
        if vector and isinstance(vector[0], (int, float)):
            return [len(vector)]
        dims = []
        for item in vector:
            if isinstance(item, list):
                dims.append(len(item))
        return dims
    if isinstance(vector, dict):
        if _is_sparse_vector(vector):
            return []
        dims = []
        for value in vector.values():
            if isinstance(value, list):
                dims.append(len(value))
            elif isinstance(value, dict) and not _is_sparse_vector(value):
                inner = value.get("indices") or value.get("values")
                if isinstance(inner, list):
                    dims.append(len(inner))
        return dims
    return []


def _collection_names(client: QdrantClient) -> list[str]:
    try:
        return sorted(str(item.name) for item in client.get_collections().collections)
    except Exception as exc:
        raise SnapshotError(ERROR_INTERNAL, f"list collections failed: {exc}") from exc


def _collection_aliases(client: QdrantClient) -> dict[str, str]:
    try:
        response = client.get_aliases()
    except Exception:
        return {}
    items = getattr(response, "aliases", response) or []
    aliases: dict[str, str] = {}
    for item in items:
        alias = getattr(item, "alias_name", None)
        collection = getattr(item, "collection_name", None)
        if alias and collection:
            aliases[str(alias)] = str(collection)
    return aliases


def _selected_collection_names(
    client: QdrantClient, allowed: tuple[str, ...] | None
) -> list[str]:
    names = _collection_names(client)
    if allowed is None:
        return names
    allowed_set = set(allowed)
    aliases = _collection_aliases(client)
    return [
        name
        for name in allowed
        if name in allowed_set and (name in names or aliases.get(name) in names)
    ]


def _safe_name(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)
    return cleaned or "collection"


def _open_client(path: str, label: str) -> QdrantClient:
    if not os.path.isdir(path):
        raise SnapshotError(
            ERROR_SNAPSHOT_MISSING_DIR, f"qdrant directory missing: {path}"
        )
    try:
        return QdrantClient(path=path, force_disable_check_same_thread=True)
    except Exception as exc:
        text = str(exc).lower()
        if "already accessed" in text or "lock" in text or "storage folder" in text:
            raise SnapshotError(
                ERROR_SNAPSHOT_LOCKED, f"{label} qdrant lock is held: {exc}"
            ) from exc
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_STATE, f"{label} qdrant open failed: {exc}"
        ) from exc


def _close_quietly(client: QdrantClient | None) -> None:
    if client is None:
        return
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _prepare_clients(
    cold_path: str,
    cold_client: QdrantClient | None,
    hot_path: str,
    hot_client: QdrantClient | None,
) -> dict[str, tuple[QdrantClient | None, bool]]:
    clients: dict[str, tuple[QdrantClient | None, bool]] = {}
    for store_id, path, provided in (
        ("cold", cold_path, cold_client),
        ("hot", hot_path, hot_client),
    ):
        if provided is not None:
            clients[store_id] = (provided, False)
        elif not path:
            clients[store_id] = (None, False)
        elif store_id == "hot" and not os.path.isdir(path) and os.path.isdir(cold_path):
            clients[store_id] = (None, False)
        else:
            clients[store_id] = (_open_client(path, store_id), True)
    return clients


def _persist_manifest(
    target: Path,
    manifest: dict[str, JsonValue],
    *,
    status: str | None = None,
    error_code: str | None = None,
    refresh: bool = False,
) -> None:
    if status is not None:
        manifest["status"] = status
    if error_code is not None:
        manifest["error_code"] = error_code
    if refresh:
        _refresh_manifest_totals(manifest)
    _atomic_write_json(target / MANIFEST_NAME, manifest)


def _key_of(store: str, name: str) -> str:
    return f"{store}:{name}"


def _new_manifest(
    *,
    embedder: Mapping[str, JsonValue],
    collections: list[dict[str, JsonValue]],
    batch_size: int,
    max_points: int | None,
    time_budget_seconds: float | None,
    tenant_id: str = "",
    scope_ids: str | list[str] = "all",
) -> dict[str, JsonValue]:
    now = format_utc_timestamp(datetime.now(timezone.utc))
    total_expected = sum(
        _int_of(item.get("expected_point_count")) for item in collections
    )
    names = [
        _key_of(str(item.get("store") or ""), str(item.get("name") or ""))
        for item in collections
    ]
    collections_payload: list[JsonValue] = [dict(item) for item in collections]
    names_payload: list[JsonValue] = [*names]
    scopes_value: JsonValue = (
        "all" if scope_ids == "all" else [str(item) for item in scope_ids]
    )
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "schema": SNAPSHOT_SCHEMA,
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
        "status": "incomplete",
        "error_code": "",
        "tenant_id": str(tenant_id or ""),
        "scope_ids": scopes_value,
        "embedder": dict(embedder),
        "batch_size": batch_size,
        "max_points": max_points,
        "time_budget_seconds": time_budget_seconds,
        "collections": collections_payload,
        "collection_names": names_payload,
        "point_count": 0,
        "payload_count": 0,
        "expected_point_count": total_expected,
        "shard_count": 0,
        "shards": [],
        "cursor": {
            _key_of(
                str(item.get("store") or ""), str(item.get("name") or "")
            ): item.get("cursor")
            for item in collections
        },
    }


def _refresh_manifest_totals(manifest: dict[str, JsonValue]) -> None:
    raw_collections = manifest.get("collections")
    collections = (
        [item for item in raw_collections if isinstance(item, dict)]
        if isinstance(raw_collections, list)
        else []
    )
    shards: list[JsonValue] = []
    cursor: dict[str, JsonValue] = {}
    for collection in collections:
        store = str(collection.get("store") or "")
        name = str(collection.get("name") or "")
        key = _key_of(store, name)
        cursor[key] = collection.get("cursor")
        raw_shards = collection.get("shards")
        if not isinstance(raw_shards, list):
            continue
        for shard in raw_shards:
            if not isinstance(shard, dict):
                continue
            shards.append(
                {
                    "store": store,
                    "collection": name,
                    "file": shard.get("file"),
                    "point_count": _int_of(shard.get("point_count")),
                    "payload_count": _int_of(shard.get("payload_count")),
                    "sha256": shard.get("sha256", ""),
                }
            )
    manifest["shards"] = shards
    manifest["shard_count"] = len(shards)
    manifest["point_count"] = sum(
        _int_of(item.get("point_count")) for item in collections
    )
    manifest["payload_count"] = sum(
        _int_of(item.get("payload_count")) for item in collections
    )
    manifest["cursor"] = cursor
    manifest["updated_at"] = format_utc_timestamp(datetime.now(timezone.utc))


def _payload_scope_visible(payload: Mapping[str, Any], allowed: set[str]) -> bool:
    scopes: set[str] = set()
    for source in (payload, payload.get("metadata")):
        if not isinstance(source, Mapping):
            continue
        for key in ("scope_id", "owner_scope_id", "visibility_scope_id"):
            value = str(source.get(key) or "")
            if value:
                scopes.add(value)
    if not scopes:
        return False
    return scopes <= allowed


def _manifest_scope_filter(
    manifest: Mapping[str, JsonValue], context: TenantContext | None
) -> Any:
    saved_scopes = manifest.get("scope_ids")
    if saved_scopes == "all" or context is None or not isinstance(saved_scopes, list):
        return None
    from agent_gateway.core.principal import ScopeFilter

    tenant = str(manifest.get("tenant_id") or context.tenant_id)
    return ScopeFilter(
        tenant_id=tenant,
        readable_scope_ids=tuple(str(item) for item in saved_scopes),
        active_scope_id=str(saved_scopes[0]),
        mode="authorized",
    )


def _load_manifest(target: Path) -> dict[str, JsonValue] | None:
    path = target / MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, f"invalid snapshot manifest: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "manifest must be object")
    try:
        return require_object(payload, "manifest")
    except BoundaryError as exc:
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, str(exc)) from exc


def _check_manifest_header(manifest: Mapping[str, JsonValue]) -> None:
    if manifest.get("schema") != SNAPSHOT_SCHEMA:
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "snapshot schema mismatch")
    if manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "snapshot schema_version mismatch"
        )
    if manifest.get("contract_version") != CONTRACT_VERSION:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "contract_version mismatch"
        )


MANIFEST_REQUIRED_FIELDS = (
    "package",
    "contract_version",
    "schema",
    "schema_version",
    "created_at",
    "updated_at",
    "status",
    "embedder",
    "batch_size",
    "max_points",
    "time_budget_seconds",
    "collections",
    "collection_names",
    "point_count",
    "payload_count",
    "expected_point_count",
    "shard_count",
    "shards",
    "cursor",
)
COLLECTION_REQUIRED_FIELDS = (
    "store",
    "name",
    "point_count",
    "payload_count",
    "expected_point_count",
    "vector_config",
    "shards",
    "status",
)
SHARD_REQUIRED_FIELDS = ("file", "point_count", "payload_count", "sha256")
TOP_SHARD_REQUIRED_FIELDS = ("store", "collection", *SHARD_REQUIRED_FIELDS)
EMBEDDER_IDENTITY_FIELDS = ("model", "tag", "dims", "identity")
VECTOR_CONFIG_KINDS = ("dense", "named", "none")


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_manifest_structure(manifest: Mapping[str, JsonValue]) -> None:
    for field_name in MANIFEST_REQUIRED_FIELDS:
        if field_name not in manifest:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"manifest missing required field: {field_name}",
            )
    if not isinstance(manifest.get("embedder"), dict):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "embedder must be object")
    if not isinstance(manifest.get("status"), str):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "status must be string")
    if not isinstance(manifest.get("batch_size"), int) or isinstance(
        manifest.get("batch_size"), bool
    ):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "batch_size must be int")
    for field_name in (
        "point_count",
        "payload_count",
        "expected_point_count",
        "shard_count",
    ):
        if not _is_nonneg_int(manifest.get(field_name)):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"manifest {field_name} must be non-negative integer",
            )
    max_points = manifest.get("max_points")
    if max_points is not None and not _is_nonneg_int(max_points):
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "max_points must be null or integer"
        )
    budget = manifest.get("time_budget_seconds")
    if budget is not None and (
        isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0
    ):
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST,
            "time_budget_seconds must be null or non-negative number",
        )
    names = manifest.get("collection_names")
    if not isinstance(names, list) or any(not isinstance(item, str) for item in names):
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST,
            "collection_names must be string list",
        )
    if not isinstance(manifest.get("cursor"), dict):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "cursor must be object")
    collections = manifest.get("collections")
    if not isinstance(collections, list):
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "collections must be a list"
        )
    for collection in collections:
        if not isinstance(collection, dict):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection entry"
            )
        for field_name in COLLECTION_REQUIRED_FIELDS:
            if field_name not in collection:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST,
                    f"collection missing required field: {field_name}",
                )
        for field_name in ("point_count", "payload_count", "expected_point_count"):
            if not _is_nonneg_int(collection.get(field_name)):
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST,
                    f"collection {field_name} must be non-negative integer",
                )
        if not isinstance(collection.get("status"), str):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "collection status must be string"
            )
        if not isinstance(collection.get("vector_config"), dict):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "vector_config must be object"
            )
        shards = collection.get("shards")
        if not isinstance(shards, list):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "collection shards must be list"
            )
        for shard in shards:
            if not isinstance(shard, dict):
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid shard entry"
                )
            for field_name in SHARD_REQUIRED_FIELDS:
                if field_name not in shard:
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST,
                        f"shard missing required field: {field_name}",
                    )
            if not isinstance(shard.get("file"), str) or not shard["file"]:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "shard file must be string"
                )
            for field_name in ("point_count", "payload_count"):
                if not _is_nonneg_int(shard.get(field_name)):
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST,
                        f"shard {field_name} must be non-negative integer",
                    )
            if not isinstance(shard.get("sha256"), str) or not shard["sha256"]:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "shard sha256 must be string"
                )
    top_shards = manifest.get("shards")
    if not isinstance(top_shards, list):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "shards must be list")
    for shard in top_shards:
        if not isinstance(shard, dict):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid top shard entry"
            )
        for field_name in TOP_SHARD_REQUIRED_FIELDS:
            if field_name not in shard:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST,
                    f"top shard missing required field: {field_name}",
                )


def _manifest_string(value: JsonValue | None, where: str) -> str:
    try:
        return require_string(value, where)
    except BoundaryError as exc:
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, str(exc)) from exc


def _manifest_int(value: JsonValue | None, where: str) -> int:
    try:
        return require_int(value, where)
    except BoundaryError as exc:
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, str(exc)) from exc


def _manifest_object(value: JsonValue | None, where: str) -> dict[str, JsonValue]:
    try:
        return require_object(value, where)
    except BoundaryError as exc:
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, str(exc)) from exc


def _manifest_object_list(
    value: JsonValue | None, where: str
) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, f"{where} must be a list")
    items: list[dict[str, JsonValue]] = []
    for item in value:
        if not isinstance(item, dict):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, f"invalid {where} entry"
            )
        items.append(item)
    return items


@dataclass(frozen=True)
class SnapshotEmbedder:
    model: str = ""
    tag: str = ""
    dims: int = 0
    identity: str = ""
    query_prefix: str = ""
    doc_prefix: str = ""
    max_tokens: int = 0
    extra: dict[str, JsonValue] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Mapping[str, JsonValue]) -> "SnapshotEmbedder":
        raw = dict(value)

        def take_str(key: str, default: str = "") -> str:
            if key not in raw:
                return default
            return _manifest_string(raw.pop(key), f"embedder.{key}")

        def take_int(key: str, default: int = 0) -> int:
            if key not in raw:
                return default
            return _manifest_int(raw.pop(key), f"embedder.{key}")

        return cls(
            model=take_str("model"),
            tag=take_str("tag"),
            dims=take_int("dims"),
            identity=take_str("identity"),
            query_prefix=take_str("query_prefix"),
            doc_prefix=take_str("doc_prefix"),
            max_tokens=take_int("max_tokens"),
            extra=raw,
        )

    def to_mapping(self) -> dict[str, JsonValue]:
        out: dict[str, JsonValue] = {
            "model": self.model,
            "tag": self.tag,
            "dims": self.dims,
            "identity": self.identity,
            "query_prefix": self.query_prefix,
            "doc_prefix": self.doc_prefix,
            "max_tokens": self.max_tokens,
        }
        out.update(self.extra)
        return out


@dataclass(frozen=True)
class SnapshotShard:
    file: str
    point_count: int
    payload_count: int
    sha256: str
    store: str | None = None
    collection: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, JsonValue]) -> "SnapshotShard":
        def optional_str(key: str) -> str | None:
            if key not in value or value[key] is None:
                return None
            return _manifest_string(value[key], f"shard.{key}")

        return cls(
            file=_manifest_string(value.get("file"), "shard.file"),
            point_count=_manifest_int(value.get("point_count"), "shard.point_count"),
            payload_count=_manifest_int(
                value.get("payload_count"), "shard.payload_count"
            ),
            sha256=_manifest_string(value.get("sha256"), "shard.sha256"),
            store=optional_str("store"),
            collection=optional_str("collection"),
        )

    def to_mapping(self) -> dict[str, JsonValue]:
        out: dict[str, JsonValue] = {"file": self.file}
        if self.store is not None:
            out["store"] = self.store
        if self.collection is not None:
            out["collection"] = self.collection
        out["point_count"] = self.point_count
        out["payload_count"] = self.payload_count
        out["sha256"] = self.sha256
        return out


@dataclass(frozen=True)
class SnapshotCollection:
    store: str
    name: str
    point_count: int
    payload_count: int
    expected_point_count: int
    vector_config: dict[str, JsonValue]
    shards: list[SnapshotShard]
    status: str
    cursor: JsonValue = None
    sparse_vectors: list[JsonValue] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, value: Mapping[str, JsonValue]) -> "SnapshotCollection":
        raw_shards = value.get("shards")
        if not isinstance(raw_shards, list):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "collection shards must be list"
            )
        shards = [
            SnapshotShard.from_mapping(_manifest_object(item, "shard"))
            for item in raw_shards
        ]
        sparse = value.get("sparse_vectors")
        if sparse is None:
            sparse_vectors: list[JsonValue] = []
        elif isinstance(sparse, list):
            for index, item in enumerate(sparse):
                if not isinstance(item, str):
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST,
                        f"collection.sparse_vectors[{index}] must be string",
                    )
            sparse_vectors = list(sparse)
        else:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                "collection sparse_vectors must be list",
            )
        return cls(
            store=_manifest_string(value.get("store"), "collection.store"),
            name=_manifest_string(value.get("name"), "collection.name"),
            point_count=_manifest_int(
                value.get("point_count"), "collection.point_count"
            ),
            payload_count=_manifest_int(
                value.get("payload_count"), "collection.payload_count"
            ),
            expected_point_count=_manifest_int(
                value.get("expected_point_count"), "collection.expected_point_count"
            ),
            vector_config=_manifest_object(
                value.get("vector_config"), "collection.vector_config"
            ),
            shards=shards,
            status=_manifest_string(value.get("status"), "collection.status"),
            cursor=value.get("cursor"),
            sparse_vectors=sparse_vectors,
        )

    def to_mapping(self) -> dict[str, JsonValue]:
        return {
            "store": self.store,
            "name": self.name,
            "point_count": self.point_count,
            "payload_count": self.payload_count,
            "expected_point_count": self.expected_point_count,
            "vector_config": self.vector_config,
            "sparse_vectors": self.sparse_vectors,
            "status": self.status,
            "cursor": self.cursor,
            "shards": [shard.to_mapping() for shard in self.shards],
        }


@dataclass(frozen=True)
class SnapshotCursor:
    positions: dict[str, JsonValue]

    @classmethod
    def from_mapping(cls, value: Mapping[str, JsonValue]) -> "SnapshotCursor":
        return cls(positions=dict(value))

    def to_mapping(self) -> dict[str, JsonValue]:
        return dict(self.positions)


@dataclass(frozen=True)
class SnapshotManifest:
    package: str
    contract_version: int
    schema: str
    schema_version: int
    created_at: str
    updated_at: str
    status: str
    error_code: str
    embedder: SnapshotEmbedder
    batch_size: int
    max_points: int | None
    time_budget_seconds: float | None
    collections: list[SnapshotCollection]
    collection_names: list[str]
    point_count: int
    payload_count: int
    expected_point_count: int
    shard_count: int
    shards: list[SnapshotShard]
    cursor: SnapshotCursor

    @classmethod
    def from_mapping(cls, value: Mapping[str, JsonValue]) -> "SnapshotManifest":
        _check_manifest_structure(value)
        raw_collections = value.get("collections")
        assert isinstance(raw_collections, list)
        collections = [
            SnapshotCollection.from_mapping(_manifest_object(item, "collection"))
            for item in raw_collections
        ]
        raw_shards = value.get("shards")
        assert isinstance(raw_shards, list)
        shards = [
            SnapshotShard.from_mapping(_manifest_object(item, "shard"))
            for item in raw_shards
        ]
        raw_cursor = value.get("cursor")
        cursor = SnapshotCursor.from_mapping(_manifest_object(raw_cursor, "cursor"))
        max_points_value = value.get("max_points")
        max_points = (
            max_points_value
            if isinstance(max_points_value, int)
            and not isinstance(max_points_value, bool)
            else None
        )
        budget_value = value.get("time_budget_seconds")
        budget = (
            float(budget_value)
            if isinstance(budget_value, (int, float))
            and not isinstance(budget_value, bool)
            else None
        )
        names_value = value.get("collection_names")
        names = (
            [str(item) for item in names_value] if isinstance(names_value, list) else []
        )
        embedder_value = value.get("embedder")
        error_code_value = value.get("error_code")
        error_code = error_code_value if isinstance(error_code_value, str) else ""
        return cls(
            package=_manifest_string(value.get("package"), "manifest.package"),
            contract_version=_manifest_int(
                value.get("contract_version"), "manifest.contract_version"
            ),
            schema=_manifest_string(value.get("schema"), "manifest.schema"),
            schema_version=_manifest_int(
                value.get("schema_version"), "manifest.schema_version"
            ),
            created_at=_manifest_string(value.get("created_at"), "manifest.created_at"),
            updated_at=_manifest_string(value.get("updated_at"), "manifest.updated_at"),
            status=_manifest_string(value.get("status"), "manifest.status"),
            error_code=error_code,
            embedder=SnapshotEmbedder.from_mapping(
                _manifest_object(embedder_value, "embedder")
            ),
            batch_size=_manifest_int(value.get("batch_size"), "manifest.batch_size"),
            max_points=max_points,
            time_budget_seconds=budget,
            collections=collections,
            collection_names=names,
            point_count=_manifest_int(value.get("point_count"), "manifest.point_count"),
            payload_count=_manifest_int(
                value.get("payload_count"), "manifest.payload_count"
            ),
            expected_point_count=_manifest_int(
                value.get("expected_point_count"), "manifest.expected_point_count"
            ),
            shard_count=_manifest_int(value.get("shard_count"), "manifest.shard_count"),
            shards=shards,
            cursor=cursor,
        )

    def to_mapping(self) -> dict[str, JsonValue]:
        collection_names: list[JsonValue] = [*self.collection_names]
        return {
            "package": self.package,
            "contract_version": self.contract_version,
            "schema": self.schema,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "error_code": self.error_code,
            "embedder": self.embedder.to_mapping(),
            "batch_size": self.batch_size,
            "max_points": self.max_points,
            "time_budget_seconds": self.time_budget_seconds,
            "collections": [item.to_mapping() for item in self.collections],
            "collection_names": collection_names,
            "point_count": self.point_count,
            "payload_count": self.payload_count,
            "expected_point_count": self.expected_point_count,
            "shard_count": self.shard_count,
            "shards": [item.to_mapping() for item in self.shards],
            "cursor": self.cursor.to_mapping(),
        }


def _check_batch_size(batch_size: int) -> None:
    if not isinstance(batch_size, int) or isinstance(batch_size, bool):
        raise SnapshotError(
            ERROR_INVALID_REQUEST, "batch_size must be integer", namespace="rest"
        )
    if batch_size < 1 or batch_size > MAX_BATCH_SIZE:
        raise SnapshotError(
            ERROR_INVALID_REQUEST,
            f"batch_size must be 1..{MAX_BATCH_SIZE}",
            namespace="rest",
        )


def _confined_snapshot_dir(
    raw: str,
    context: TenantContext | None,
    *,
    required: bool,
) -> Path:
    expanded = Path(os.path.abspath(os.path.expanduser(str(raw))))
    if context is not None:
        base = os.path.realpath(context.root)
        real = os.path.realpath(str(expanded))
        try:
            inside = os.path.commonpath([base, real]) == base
        except ValueError:
            inside = False
        if not inside:
            raise SnapshotError(
                ERROR_INVALID_REQUEST,
                "snapshot path escapes tenant root",
                namespace="rest",
            )
    if required and not expanded.is_dir():
        raise SnapshotError(
            ERROR_SNAPSHOT_MISSING_DIR, f"snapshot dir missing: {expanded}"
        )
    return expanded


def export_snapshot(
    target_dir: str,
    *,
    cold_path: str,
    hot_path: str,
    cold_client: QdrantClient | None = None,
    hot_client: QdrantClient | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_points: int | None = None,
    time_budget_seconds: float | None = None,
    context: TenantContext | None = None,
    cold_collections: tuple[str, ...] | None = None,
    hot_collections: tuple[str, ...] | None = None,
    scope_filter: Any = None,
    full_tenant: bool = False,
) -> dict[str, JsonValue]:
    """Export both Qdrant stores into target_dir with resumable shards."""
    if full_tenant and (scope_filter is not None):
        raise SnapshotError(
            ERROR_INVALID_REQUEST, "full_tenant conflicts with scope filter"
        )
    if full_tenant:
        from agent_gateway.core.scope import current_principal

        principal = current_principal()
        if principal is not None and not (
            principal.mode == "local" or "admin" in principal.roles
        ):
            raise SnapshotError(
                ERROR_INVALID_REQUEST, "full tenant snapshot requires admin role"
            )
    _check_batch_size(batch_size)
    if max_points is not None and (
        isinstance(max_points, bool)
        or not isinstance(max_points, int)
        or max_points < 0
    ):
        raise SnapshotError(
            ERROR_INVALID_REQUEST, "max_points must be >= 0", namespace="rest"
        )
    if time_budget_seconds is not None and (
        isinstance(time_budget_seconds, bool)
        or not isinstance(time_budget_seconds, (int, float))
        or time_budget_seconds < 0
    ):
        raise SnapshotError(
            ERROR_INVALID_REQUEST, "time_budget_seconds must be >= 0", namespace="rest"
        )
    cold_path = os.path.abspath(os.path.expanduser(str(cold_path)))
    hot_path = os.path.abspath(os.path.expanduser(str(hot_path)))
    target = _confined_snapshot_dir(target_dir, context, required=False)
    if target.exists() and not target.is_dir():
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_STATE, f"target is not a directory: {target}"
        )
    target.mkdir(parents=True, exist_ok=True)
    resolved_context = context
    tenant_value = str(getattr(resolved_context, "tenant_id", "") or "local")
    requested_scopes: str | list[str]
    if full_tenant:
        requested_scopes = "all"
    elif scope_filter is not None:
        requested_scopes = list(scope_filter.readable_scope_ids)
    else:
        requested_scopes = "all"
    trace_id = schedule_status.start("snapshot_export")
    started = time.monotonic()
    clients: dict[str, tuple[QdrantClient | None, bool]] = {}
    try:
        embedder = _embedder_identity(context)
        manifest = _load_manifest(target)
        if manifest is not None:
            _check_manifest_header(manifest)
            _check_manifest_structure(manifest)
            if manifest.get("embedder") != embedder:
                raise SnapshotError(
                    ERROR_SNAPSHOT_EMBEDDER_MISMATCH,
                    "snapshot embedder identity does not match current embedder",
                )
            saved_tenant = str(manifest.get("tenant_id") or "")
            if saved_tenant != tenant_value:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST,
                    "snapshot tenant does not match current tenant",
                )
            saved_scopes = manifest.get("scope_ids")
            if isinstance(requested_scopes, str):
                scopes_match = saved_scopes == "all"
            else:
                scopes_match = isinstance(saved_scopes, list) and {
                    str(item) for item in saved_scopes
                } == {str(item) for item in requested_scopes}
            if not scopes_match:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST,
                    "snapshot scope_ids does not match export request",
                )
            if manifest.get("status") == "complete":
                schedule_status.finish(
                    "snapshot_export",
                    "ok",
                    trace_id=trace_id,
                    result={
                        "target_dir": str(target),
                        "point_count": manifest.get("point_count", 0),
                        "payload_count": manifest.get("payload_count", 0),
                        "shard_count": manifest.get("shard_count", 0),
                        "reused": True,
                    },
                )
                return manifest
            if manifest.get("status") not in ("incomplete", "failed"):
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_STATE,
                    f"manifest status not resumable: {manifest.get('status')}",
                )
            if manifest.get("status") == "failed":
                _archive_failed_target(target)
                manifest = None
            else:
                _verify_resume_state(target, manifest)
                manifest["status"] = "incomplete"
                manifest["error_code"] = ""
                manifest["batch_size"] = batch_size
                if max_points is not None:
                    manifest["max_points"] = max_points
                manifest["time_budget_seconds"] = (
                    float(time_budget_seconds)
                    if time_budget_seconds is not None
                    else None
                )
        clients.update(_prepare_clients(cold_path, cold_client, hot_path, hot_client))
        if manifest is None:
            collections: list[dict[str, JsonValue]] = []
            for store_id in STORE_IDS:
                client = clients[store_id][0]
                if client is None:
                    continue
                allowed = cold_collections if store_id == "cold" else hot_collections
                names = _selected_collection_names(client, allowed)
                for name in names:
                    info = client.get_collection(name)
                    expected = int(client.count(name, exact=True).count)
                    sparse_vectors: list[JsonValue] = [*_sparse_names(info)]
                    collections.append(
                        {
                            "store": store_id,
                            "name": name,
                            "point_count": 0,
                            "payload_count": 0,
                            "expected_point_count": expected,
                            "vector_config": _vector_spec_from_info(info),
                            "sparse_vectors": sparse_vectors,
                            "status": "pending",
                            "cursor": None,
                            "shards": [],
                        }
                    )
            total_expected = sum(
                _int_of(item.get("expected_point_count")) for item in collections
            )
            if (
                max_points is not None
                and scope_filter is None
                and total_expected > max_points
            ):
                raise SnapshotError(
                    ERROR_SNAPSHOT_QUOTA_EXCEEDED,
                    f"snapshot points {total_expected} exceed max_points {max_points}",
                )
            manifest = _new_manifest(
                embedder=embedder,
                collections=collections,
                batch_size=batch_size,
                max_points=max_points,
                time_budget_seconds=(
                    float(time_budget_seconds)
                    if time_budget_seconds is not None
                    else None
                ),
                tenant_id=tenant_value,
                scope_ids=requested_scopes,
            )
            _persist_manifest(target, manifest)

        budget_value = manifest.get("time_budget_seconds")
        budget = (
            float(budget_value)
            if isinstance(budget_value, (int, float))
            and not isinstance(budget_value, bool)
            else None
        )
        quota_value = manifest.get("max_points")
        quota = (
            quota_value
            if isinstance(quota_value, int) and not isinstance(quota_value, bool)
            else None
        )
        embedder_dims = _int_of(embedder.get("dims"))
        raw_collections = manifest.get("collections")
        if not isinstance(raw_collections, list):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "collections must be a list"
            )
        export_collections: list[dict[str, JsonValue]] = []
        for item in raw_collections:
            if not isinstance(item, dict):
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection entry"
                )
            export_collections.append(item)
        for collection in export_collections:
            if collection.get("status") == "complete":
                continue
            store_value = collection.get("store")
            if not isinstance(store_value, str) or store_value not in clients:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection store"
                )
            store = store_value
            client = clients[store][0]
            if client is None:
                raise SnapshotError(
                    ERROR_SNAPSHOT_MISSING_DIR,
                    f"hot qdrant store missing: {hot_path or 'remote'}",
                )
            name_value = collection.get("name")
            if not isinstance(name_value, str) or not name_value:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection name"
                )
            name = name_value
            vector_config = collection.get("vector_config")
            spec_dims = _dims_from_spec(
                vector_config if isinstance(vector_config, Mapping) else {}
            )
            if spec_dims and any(dim != embedder_dims for dim in spec_dims if dim):
                raise SnapshotError(
                    ERROR_SNAPSHOT_EMBEDDER_MISMATCH,
                    f"collection {name} dims {spec_dims} != embedder {embedder_dims}",
                )
            shard_dir = target / SHARDS_DIR
            shard_dir.mkdir(parents=True, exist_ok=True)
            cursor_value = collection.get("cursor")
            cursor: str | int | None = (
                cursor_value
                if isinstance(cursor_value, str)
                or (
                    isinstance(cursor_value, int) and not isinstance(cursor_value, bool)
                )
                else None
            )
            existing_shards = collection.get("shards")
            seq = len(existing_shards) if isinstance(existing_shards, list) else 0
            while True:
                points, next_offset = client.scroll(
                    collection_name=name,
                    limit=batch_size,
                    offset=cursor,
                    with_payload=True,
                    with_vectors=True,
                )
                if not points:
                    collection["status"] = "complete"
                    collection["cursor"] = None
                    break
                exported_peek = _int_of(manifest.get("point_count")) + len(points)
                if quota is not None and exported_peek > quota:
                    raise SnapshotError(
                        ERROR_SNAPSHOT_QUOTA_EXCEEDED,
                        f"exported points exceed max_points {quota}",
                    )
                shard_file = f"{SHARDS_DIR}/{store}_{_safe_name(name)}_{seq:06d}.jsonl"
                shard_path = target / shard_file
                tmp_path = shard_path.with_name(
                    f".{shard_path.name}.{uuid.uuid4().hex}.tmp"
                )
                digest = hashlib.sha256()
                point_count = 0
                payload_count = 0
                with tmp_path.open("w", encoding="utf-8") as handle:
                    for point in points:
                        record = _point_dict(point)
                        if scope_filter is not None:
                            payload_obj = record.get("payload")
                            payload_map = (
                                payload_obj if isinstance(payload_obj, Mapping) else {}
                            )
                            meta_obj = payload_map.get("metadata")
                            combined = (
                                {**payload_map, **meta_obj}
                                if isinstance(meta_obj, Mapping)
                                else payload_map
                            )
                            from agent_gateway.core.scope import metadata_visible

                            if not metadata_visible(combined, scope_filter):
                                continue
                        line = json.dumps(record, ensure_ascii=False) + "\n"
                        handle.write(line)
                        digest.update(line.encode("utf-8"))
                        point_count += 1
                        payload_count += _payload_count(record["payload"])
                os.replace(tmp_path, shard_path)
                shard: dict[str, JsonValue] = {
                    "file": shard_file,
                    "point_count": point_count,
                    "payload_count": payload_count,
                    "sha256": digest.hexdigest(),
                }
                shards_entry = collection.get("shards")
                if not isinstance(shards_entry, list):
                    shards_entry = []
                    collection["shards"] = shards_entry
                shards_entry.append(shard)
                collection["point_count"] = (
                    _int_of(collection.get("point_count")) + point_count
                )
                collection["payload_count"] = (
                    _int_of(collection.get("payload_count")) + payload_count
                )
                seq += 1
                next_cursor: str | int | None
                if isinstance(next_offset, bool) or next_offset is None:
                    next_cursor = None
                elif isinstance(next_offset, (str, int)):
                    next_cursor = next_offset
                else:
                    next_cursor = str(next_offset)
                cursor = next_cursor
                collection["cursor"] = next_cursor
                if next_offset is None:
                    collection["status"] = "complete"
                    break
                collection["status"] = "incomplete"
                _persist_manifest(
                    target, manifest, status="incomplete", error_code="", refresh=True
                )
                if budget is not None and time.monotonic() - started >= budget:
                    _persist_manifest(
                        target,
                        manifest,
                        status="incomplete",
                        error_code=ERROR_SNAPSHOT_TIMEOUT,
                        refresh=True,
                    )
                    raise SnapshotError(
                        ERROR_SNAPSHOT_TIMEOUT,
                        "snapshot export time budget exceeded; resume with same target_dir",
                    )
            collection["status"] = "complete"
            collection["cursor"] = None
            _persist_manifest(target, manifest, refresh=True)
        for collection in export_collections:
            exported = _int_of(collection.get("point_count"))
            if scope_filter is not None:
                collection["expected_point_count"] = exported
            expected = _int_of(collection.get("expected_point_count"))
            if exported != expected:
                _persist_manifest(
                    target,
                    manifest,
                    status="failed",
                    error_code=ERROR_SNAPSHOT_POINT_MISMATCH,
                    refresh=True,
                )
                raise SnapshotError(
                    ERROR_SNAPSHOT_POINT_MISMATCH,
                    f"collection {collection.get('name')} exported {exported} != expected {expected}",
                )
        for collection in export_collections:
            collection["cursor"] = None
        _persist_manifest(
            target, manifest, status="complete", error_code="", refresh=True
        )
        schedule_status.finish(
            "snapshot_export",
            "ok",
            trace_id=trace_id,
            result={
                "target_dir": str(target),
                "point_count": manifest["point_count"],
                "payload_count": manifest["payload_count"],
                "shard_count": manifest["shard_count"],
            },
        )
        logger.info(
            json.dumps(
                {
                    "msg": Event.SNAPSHOT,
                    "operation": "export",
                    "trace_id": trace_id,
                    "status": "complete",
                    "collections": len(export_collections),
                    "point_count": manifest["point_count"],
                    "payload_count": manifest["payload_count"],
                    "shard_count": manifest["shard_count"],
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "error_code": "",
                },
                ensure_ascii=False,
            )
        )
        return manifest
    except SnapshotError as exc:
        status = "timeout" if exc.code == ERROR_SNAPSHOT_TIMEOUT else "error"
        schedule_status.finish(
            "snapshot_export", status, error=exc.detail, trace_id=trace_id
        )
        logger.warning(
            json.dumps(
                {
                    "msg": Event.SNAPSHOT,
                    "operation": "export",
                    "trace_id": trace_id,
                    "status": status,
                    "error_code": exc.code,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
                ensure_ascii=False,
            )
        )
        raise
    except Exception as exc:
        schedule_status.finish(
            "snapshot_export", "error", error=str(exc), trace_id=trace_id
        )
        logger.warning(
            json.dumps(
                {
                    "msg": Event.SNAPSHOT,
                    "operation": "export",
                    "trace_id": trace_id,
                    "status": "error",
                    "error_code": ERROR_INTERNAL,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
                ensure_ascii=False,
            )
        )
        raise
    finally:
        for client, owned in clients.values():
            if owned:
                _close_quietly(client)


def _flatten_shards(manifest: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
    raw_collections = manifest.get("collections")
    if not isinstance(raw_collections, list):
        return []
    shards: list[dict[str, JsonValue]] = []
    for collection in raw_collections:
        if not isinstance(collection, dict):
            continue
        raw_shards = collection.get("shards")
        if not isinstance(raw_shards, list):
            continue
        for shard in raw_shards:
            if not isinstance(shard, dict):
                continue
            shards.append(
                {
                    "store": collection.get("store"),
                    "collection": collection.get("name"),
                    "file": shard.get("file"),
                    "point_count": shard.get("point_count"),
                    "payload_count": shard.get("payload_count"),
                    "sha256": shard.get("sha256"),
                }
            )
    return shards


def _scan_shard(
    source: Path,
    shard: Mapping[str, JsonValue],
    collection_name: str,
    expected_dims: int,
    seen_ids: set[str],
    seen_files: set[Path],
) -> tuple[int, int]:
    file_name_value = shard.get("file")
    if not isinstance(file_name_value, str) or not file_name_value:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "shard file must be string"
        )
    file_name = file_name_value
    shard_path = (source / file_name).resolve()
    if source.resolve() not in shard_path.parents:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST,
            f"shard path escapes snapshot dir: {file_name}",
        )
    if shard_path in seen_files:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, f"shard file reused: {file_name}"
        )
    seen_files.add(shard_path)
    if not shard_path.is_file():
        raise SnapshotError(ERROR_SNAPSHOT_MISSING_DIR, f"shard missing: {file_name}")
    data = shard_path.read_bytes()
    actual_sha = hashlib.sha256(data).hexdigest()
    if shard["sha256"] != actual_sha:
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH, f"shard hash mismatch: {file_name}"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, f"shard is not utf-8: {file_name}"
        ) from exc
    shard_points = 0
    shard_payloads = 0
    for line_no, raw_line in enumerate(text.split("\n"), 1):
        if not raw_line.strip():
            continue
        try:
            record = json.loads(raw_line)
        except ValueError as exc:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"invalid shard json {file_name}:{line_no}",
            ) from exc
        if not isinstance(record, dict) or "id" not in record or "vector" not in record:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"invalid point record {file_name}:{line_no}",
            )
        key = str(record["id"])
        if key in seen_ids:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"duplicate point id {key} in {collection_name}",
            )
        seen_ids.add(key)
        dims = _vector_dim_of_vector(record.get("vector"))
        dense = [dim for dim in dims if dim > 0]
        if expected_dims > 0 and dense and any(dim != expected_dims for dim in dense):
            raise SnapshotError(
                ERROR_SNAPSHOT_EMBEDDER_MISMATCH,
                f"point {key} vector dims {dims} != embedder {expected_dims}",
            )
        payload = record.get("payload", {})
        if not isinstance(payload, dict):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"payload must be object in {file_name}:{line_no}",
            )
        shard_points += 1
        shard_payloads += _payload_count(payload)
    shard_point_count = _int_of(shard.get("point_count"))
    shard_payload_count = _int_of(shard.get("payload_count"))
    if shard_points != shard_point_count:
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH,
            f"shard {file_name} points {shard_points} != {shard_point_count}",
        )
    if shard_payloads != shard_payload_count:
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH,
            f"shard {file_name} payloads {shard_payloads} != {shard_payload_count}",
        )
    return shard_points, shard_payloads


def _verify_resume_state(source: Path, manifest: dict[str, JsonValue]) -> None:
    saved = manifest.get("embedder")
    dims = saved.get("dims") if isinstance(saved, dict) else None
    expected_dims = (
        int(dims) if isinstance(dims, int) and not isinstance(dims, bool) else 0
    )
    seen_files: set[Path] = set()
    for collection in _manifest_object_list(manifest.get("collections"), "collections"):
        store_value = collection.get("store")
        name_value = collection.get("name")
        if (
            store_value not in STORE_IDS
            or not isinstance(name_value, str)
            or not name_value
        ):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"invalid collection: {store_value}:{name_value}",
            )
        name = name_value
        seen_ids: set[str] = set()
        point_sum = 0
        payload_sum = 0
        for shard in _manifest_object_list(
            collection.get("shards"), "collection.shards"
        ):
            points, payloads = _scan_shard(
                source, shard, name, expected_dims, seen_ids, seen_files
            )
            point_sum += points
            payload_sum += payloads
        point_count = _int_of(collection.get("point_count"))
        payload_count = _int_of(collection.get("payload_count"))
        if point_sum != point_count:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"collection {name} points {point_sum} != {point_count}",
            )
        if payload_sum != payload_count:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"collection {name} payloads {payload_sum} != {payload_count}",
            )
        expected = _int_of(collection.get("expected_point_count"))
        if point_sum > expected:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"collection {name} exported {point_sum} > expected {expected}",
            )
        if collection.get("status") == "complete":
            if point_sum != expected:
                raise SnapshotError(
                    ERROR_SNAPSHOT_POINT_MISMATCH,
                    f"collection {name} complete with {point_sum} != expected {expected}",
                )
            collection["cursor"] = None
        elif point_sum == expected:
            collection["status"] = "complete"
            collection["cursor"] = None
        elif not collection.get("shards"):
            collection["status"] = "pending"
            collection["cursor"] = None
        elif collection.get("cursor") is None:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_STATE, f"resume cursor missing: {name}"
            )
    _refresh_manifest_totals(manifest)


def validate_snapshot(
    source_dir: str, *, context: TenantContext | None = None
) -> dict[str, JsonValue]:
    """Validate manifest, embedder identity/dims, shards, and point counts."""
    source = _confined_snapshot_dir(source_dir, context, required=True)
    manifest = _load_manifest(source)
    if manifest is None:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST,
            f"manifest missing: {source / MANIFEST_NAME}",
        )
    _check_manifest_header(manifest)
    _check_manifest_structure(manifest)
    status = manifest.get("status")
    if status != "complete":
        code = (
            ERROR_SNAPSHOT_INCOMPLETE
            if status in ("incomplete", "failed")
            else ERROR_SNAPSHOT_INVALID_STATE
        )
        raise SnapshotError(code, f"snapshot is not complete: {status}")
    embedder = _embedder_identity(context)
    if context is not None:
        saved_tenant = manifest.get("tenant_id")
        if not isinstance(saved_tenant, str) or not saved_tenant:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "snapshot tenant_id is missing"
            )
        if saved_tenant != context.tenant_id:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                "snapshot tenant does not match current tenant",
            )
        saved_scopes = manifest.get("scope_ids")
        from agent_gateway.core.scope import (
            current_principal,
            current_scope_filter,
            scope_filter_for_context,
        )

        principal = current_principal()
        if saved_scopes == "all":
            if principal is not None and not (
                principal.mode == "local" or "admin" in principal.roles
            ):
                raise SnapshotError(
                    ERROR_INVALID_REQUEST,
                    "full tenant snapshot requires admin role",
                )
        elif isinstance(saved_scopes, list) and saved_scopes:
            allowed = current_scope_filter() or scope_filter_for_context(context)
            for scope in saved_scopes:
                if not isinstance(scope, str) or not allowed.contains(scope):
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST,
                        "snapshot scope is not readable",
                    )
        else:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                "snapshot scope_ids is missing or invalid",
            )
    saved_embedder = manifest.get("embedder")
    if not isinstance(saved_embedder, dict):
        raise SnapshotError(ERROR_SNAPSHOT_INVALID_MANIFEST, "embedder missing")
    for field_name in EMBEDDER_IDENTITY_FIELDS:
        if saved_embedder.get(field_name) != embedder.get(field_name):
            raise SnapshotError(
                ERROR_SNAPSHOT_EMBEDDER_MISMATCH,
                f"embedder {field_name} mismatch: {saved_embedder.get(field_name)!r} != {embedder.get(field_name)!r}",
            )
    embedder_dims = embedder.get("dims")
    if not isinstance(embedder_dims, int) or isinstance(embedder_dims, bool):
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "embedder dims must be integer"
        )
    expected_dims = embedder_dims
    SnapshotManifest.from_mapping(manifest)
    collections = _manifest_object_list(manifest.get("collections"), "collections")
    total_points = 0
    total_payloads = 0
    total_shards = 0
    total_expected = 0
    derived_names: list[str] = []
    seen_keys: set[str] = set()
    seen_files: set[Path] = set()
    for collection in collections:
        store_value = collection.get("store")
        name_value = collection.get("name")
        if (
            store_value not in STORE_IDS
            or not isinstance(name_value, str)
            or not name_value
        ):
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                f"invalid collection: {store_value}:{name_value}",
            )
        store = str(store_value)
        name = name_value
        key = _key_of(store, name)
        if key in seen_keys:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, f"duplicate collection: {key}"
            )
        seen_keys.add(key)
        derived_names.append(key)
        if collection.get("status") != "complete":
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_STATE, f"collection incomplete: {name}"
            )
        vector_config = collection.get("vector_config")
        spec_dims = _dims_from_spec(
            vector_config if isinstance(vector_config, Mapping) else {}
        )
        if spec_dims and any(dim != expected_dims for dim in spec_dims if dim):
            raise SnapshotError(
                ERROR_SNAPSHOT_EMBEDDER_MISMATCH,
                f"collection {name} dims {spec_dims} != embedder {expected_dims}",
            )
        shard_rows = _manifest_object_list(
            collection.get("shards"), "collection.shards"
        )
        point_sum = 0
        payload_sum = 0
        seen_ids: set[str] = set()
        for shard in shard_rows:
            shard_points, shard_payloads = _scan_shard(
                source, shard, name, expected_dims, seen_ids, seen_files
            )
            point_sum += shard_points
            payload_sum += shard_payloads
            total_shards += 1
            manifest_scope_ids = manifest.get("scope_ids")
            if context is not None and isinstance(manifest_scope_ids, list):
                allowed_scopes = {str(item) for item in manifest_scope_ids}
                shard_file = shard.get("file")
                if isinstance(shard_file, str) and shard_file:
                    for raw_line in (
                        (source / shard_file).read_text(encoding="utf-8").split("\n")
                    ):
                        if not raw_line.strip():
                            continue
                        record = json.loads(raw_line)
                        payload_obj = record.get("payload")
                        payload_map = (
                            payload_obj if isinstance(payload_obj, Mapping) else {}
                        )
                        if not _payload_scope_visible(payload_map, allowed_scopes):
                            raise SnapshotError(
                                ERROR_SNAPSHOT_INVALID_MANIFEST,
                                "snapshot point scope is not readable",
                            )
        point_count = _int_of(collection.get("point_count"))
        payload_count = _int_of(collection.get("payload_count"))
        if point_sum != point_count:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"collection {name} points {point_sum} != {point_count}",
            )
        if payload_sum != payload_count:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"collection {name} payloads {payload_sum} != {payload_count}",
            )
        expected = _int_of(collection.get("expected_point_count"))
        if expected != point_sum:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"collection {name} expected {expected} != points {point_sum}",
            )
        total_expected += expected
        total_points += point_sum
        total_payloads += payload_sum
    if manifest.get("collection_names") != derived_names:
        raise SnapshotError(
            ERROR_SNAPSHOT_INVALID_MANIFEST, "collection_names mismatch"
        )
    if total_points != manifest.get("point_count"):
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH,
            f"manifest point_count {manifest.get('point_count')} != shards {total_points}",
        )
    if total_payloads != manifest.get("payload_count"):
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH,
            f"manifest payload_count {manifest.get('payload_count')} != shards {total_payloads}",
        )
    if total_expected != manifest.get("expected_point_count"):
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH,
            f"manifest expected_point_count {manifest.get('expected_point_count')} != {total_expected}",
        )
    if total_shards != manifest.get("shard_count"):
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH,
            f"manifest shard_count {manifest.get('shard_count')} != shards {total_shards}",
        )
    if manifest.get("shards") != _flatten_shards(manifest):
        raise SnapshotError(
            ERROR_SNAPSHOT_POINT_MISMATCH, "manifest shard list mismatch"
        )
    max_points = manifest.get("max_points")
    if isinstance(max_points, int) and total_points > max_points:
        raise SnapshotError(
            ERROR_SNAPSHOT_QUOTA_EXCEEDED,
            f"snapshot points {total_points} exceed max_points {max_points}",
        )
    return manifest


def _create_collection(
    client: QdrantClient, name: str, collection: Mapping[str, Any]
) -> None:
    raw_spec = collection.get("vector_config")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    kind = spec.get("kind")
    if kind == "dense":
        vectors_config: Any = VectorParams(
            size=int(spec.get("size") or 0),
            distance=Distance(str(spec.get("distance") or "Cosine")),
        )
    elif kind == "named":
        raw_vectors = spec.get("vectors")
        vectors: Mapping[str, Any] = (
            raw_vectors if isinstance(raw_vectors, Mapping) else {}
        )
        vectors_config = {
            vector_name: VectorParams(
                size=int(item.get("size") or 0),
                distance=Distance(str(item.get("distance") or "Cosine")),
            )
            for vector_name, item in vectors.items()
            if isinstance(item, Mapping)
        }
    else:
        vectors_config = None
    raw_sparse_names = collection.get("sparse_vectors")
    sparse_names = (
        [str(item) for item in raw_sparse_names]
        if isinstance(raw_sparse_names, list)
        else []
    )
    sparse_config = (
        {sparse_name: SparseVectorParams() for sparse_name in sparse_names}
        if sparse_names
        else None
    )
    client.create_collection(
        collection_name=name,
        vectors_config=vectors_config,
        sparse_vectors_config=sparse_config,
    )


def _restore_store(
    manifest: Mapping[str, JsonValue],
    store: str,
    source: Path,
    staging: Path,
    batch_size: int,
) -> list[str]:
    raw_collections = manifest.get("collections")
    items: list[dict[str, JsonValue]] = []
    if isinstance(raw_collections, list):
        for collection in raw_collections:
            if isinstance(collection, dict) and collection.get("store") == store:
                items.append(collection)
    if not items:
        return []
    client = QdrantClient(path=str(staging), force_disable_check_same_thread=True)
    restored: list[str] = []
    try:
        for collection in items:
            name_value = collection.get("name")
            if not isinstance(name_value, str) or not name_value:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection name"
                )
            name = name_value
            _create_collection(client, name, collection)
            pending: list[dict[str, Any]] = []
            for shard in _manifest_object_list(
                collection.get("shards"), "collection.shards"
            ):
                shard_file = shard.get("file")
                if not isinstance(shard_file, str) or not shard_file:
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST, "shard file must be string"
                    )
                shard_path = source / shard_file
                for raw_line in shard_path.read_text(encoding="utf-8").split("\n"):
                    if not raw_line.strip():
                        continue
                    pending.append(json.loads(raw_line))
                    if len(pending) >= batch_size:
                        _upsert_points(client, name, pending)
                        pending = []
            if pending:
                _upsert_points(client, name, pending)
            actual = int(client.count(name, exact=True).count)
            if actual != _int_of(collection.get("point_count")):
                raise SnapshotError(
                    ERROR_SNAPSHOT_POINT_MISMATCH,
                    f"restored collection {name} count {actual} != {collection.get('point_count')}",
                )
            restored.append(name)
    finally:
        _close_quietly(client)
    return restored


def _upsert_points(client: QdrantClient, name: str, rows: list[dict[str, Any]]) -> None:
    points = []
    for record in rows:
        points.append(
            PointStruct(
                id=record["id"],
                vector=record["vector"],
                payload=record.get("payload") or {},
            )
        )
    client.upsert(collection_name=name, points=points)


def _archive_failed_target(target: Path) -> None:
    trash = _trash_path(target, target.parent)
    os.replace(str(target), str(trash))
    target.mkdir(parents=True, exist_ok=True)


def _trash_path(target: Path, parent: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    unique = uuid.uuid4().hex[:8]
    trash_dir = parent / ".trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    return trash_dir / f"{target.name}-{stamp}-{unique}"


def _swap_paths(
    cold_path: Path,
    hot_path: Path,
    cold_staging: Path | None,
    hot_staging: Path | None,
    cold_parent: Path,
) -> list[str]:
    hot_abs = os.path.abspath(str(hot_path))
    cold_abs = os.path.abspath(str(cold_path))
    nested = hot_abs.startswith(cold_abs + os.sep)
    records: list[tuple[Path, str | None]] = []

    def swap(staging: Path | None, target: Path, backup_parent: Path) -> None:
        backup: str | None = None
        if target.exists():
            backup_path = _trash_path(target, backup_parent)
            os.replace(str(target), str(backup_path))
            backup = str(backup_path)
        records.append((target, backup))
        if staging is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(staging), str(target))

    try:
        swap(cold_staging, cold_path, cold_parent)
        if nested:
            swap(hot_staging, hot_path, cold_parent)
        else:
            swap(hot_staging, hot_path, hot_path.parent)
    except Exception:
        for target, backup in reversed(records):
            try:
                if target.exists():
                    displaced = _trash_path(target, target.parent)
                    os.replace(str(target), str(displaced))
                if backup is not None:
                    backup_path = Path(backup)
                    if backup_path.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(str(backup_path), str(target))
            except OSError:
                pass
        raise
    return [backup for _, backup in records if backup is not None]


def _validate_remote_scope(
    manifest: Mapping[str, JsonValue], layout: StorageLayout
) -> None:
    expected = {"cold": layout.cold_collection, "hot": layout.hot_collection}
    raw = manifest.get("collections")
    if not isinstance(raw, list):
        return
    for item in raw:
        if not isinstance(item, dict):
            continue
        store = str(item.get("store") or "")
        name = str(item.get("name") or "")
        if store not in expected or name != expected[store]:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST,
                "snapshot collection is outside tenant scope",
            )


def _remote_collection_present(client: QdrantClient, name: str) -> bool:
    checker = getattr(client, "collection_exists", None)
    if callable(checker):
        try:
            return bool(checker(name))
        except Exception:
            pass
    try:
        return name in {item.name for item in client.get_collections().collections}
    except Exception:
        return False


def _remove_remote_target(client: QdrantClient, name: str) -> None:
    backing = _collection_aliases(client).get(name)
    if backing is not None:
        try:
            client.update_collection_aliases(
                [DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=name))]
            )
        except Exception as exc:
            raise SnapshotError(
                ERROR_INTERNAL, f"delete alias {name} failed: {exc}"
            ) from exc
        if backing != name and _remote_collection_present(client, backing):
            try:
                client.delete_collection(backing)
            except Exception as exc:
                raise SnapshotError(
                    ERROR_INTERNAL, f"delete backing {backing} failed: {exc}"
                ) from exc
        return
    if _remote_collection_present(client, name):
        client.delete_collection(name)


def _restore_remote_snapshot(
    manifest: Mapping[str, JsonValue],
    source: Path,
    layout: StorageLayout,
    batch_size: int,
) -> dict[str, Any]:
    _validate_remote_scope(manifest, layout)
    client = QdrantClient(
        url=layout.qdrant_url,
        api_key=layout.qdrant_api_key or None,
        force_disable_check_same_thread=True,
    )
    restored: list[str] = []
    try:
        raw = manifest.get("collections")
        items = (
            [item for item in raw if isinstance(item, dict)]
            if isinstance(raw, list)
            else []
        )
        for collection in items:
            name_value = collection.get("name")
            if not isinstance(name_value, str) or not name_value:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection name"
                )
            name = name_value
            _remove_remote_target(client, name)
            _create_collection(client, name, collection)
            pending: list[dict[str, Any]] = []
            for shard in _manifest_object_list(
                collection.get("shards"), "collection.shards"
            ):
                shard_file = shard.get("file")
                if not isinstance(shard_file, str) or not shard_file:
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST, "shard file must be string"
                    )
                shard_path = source / shard_file
                for raw_line in shard_path.read_text(encoding="utf-8").split("\n"):
                    if not raw_line.strip():
                        continue
                    pending.append(json.loads(raw_line))
                    if len(pending) >= batch_size:
                        _upsert_points(client, name, pending)
                        pending = []
            if pending:
                _upsert_points(client, name, pending)
            actual = int(client.count(name, exact=True).count)
            if actual != _int_of(collection.get("point_count")):
                raise SnapshotError(
                    ERROR_SNAPSHOT_POINT_MISMATCH,
                    f"restored collection {name} count {actual} != {collection.get('point_count')}",
                )
            restored.append(name)
    finally:
        _close_quietly(client)
    return {
        "status": "restored",
        "source_dir": str(source),
        "cold_path": "remote",
        "hot_path": "remote",
        "collections": restored,
        "cold_collections": [
            name for name in restored if name == layout.cold_collection
        ],
        "hot_collections": [name for name in restored if name == layout.hot_collection],
        "point_count": _int_of(manifest.get("point_count")),
        "payload_count": _int_of(manifest.get("payload_count")),
        "shard_count": _int_of(manifest.get("shard_count")),
        "backups": [],
        "mode": "remote",
    }


def _merge_collection(
    manifest: Mapping[str, JsonValue],
    source: Path,
    store_id: str,
    client: QdrantClient,
    batch_size: int,
    allowed_scopes: set[str],
) -> list[str]:
    raw_collections = manifest.get("collections")
    items = (
        [
            item
            for item in raw_collections
            if isinstance(item, dict) and item.get("store") == store_id
        ]
        if isinstance(raw_collections, list)
        else []
    )
    restored: list[str] = []
    for collection in items:
        name_value = collection.get("name")
        if not isinstance(name_value, str) or not name_value:
            raise SnapshotError(
                ERROR_SNAPSHOT_INVALID_MANIFEST, "invalid collection name"
            )
        name = name_value
        if not _remote_collection_present(client, name):
            _create_collection(client, name, collection)
        pending: list[dict[str, Any]] = []
        expected_ids: list[Any] = []
        for shard in _manifest_object_list(
            collection.get("shards"), "collection.shards"
        ):
            shard_file = shard.get("file")
            if not isinstance(shard_file, str) or not shard_file:
                raise SnapshotError(
                    ERROR_SNAPSHOT_INVALID_MANIFEST, "shard file must be string"
                )
            shard_path = source / shard_file
            for raw_line in shard_path.read_text(encoding="utf-8").split("\n"):
                if not raw_line.strip():
                    continue
                record = json.loads(raw_line)
                payload_obj = record.get("payload")
                payload_map = payload_obj if isinstance(payload_obj, Mapping) else {}
                if not _payload_scope_visible(payload_map, allowed_scopes):
                    raise SnapshotError(
                        ERROR_SNAPSHOT_INVALID_MANIFEST,
                        "snapshot point scope is not readable",
                    )
                pending.append(record)
                expected_ids.append(record.get("id"))
                if len(pending) >= batch_size:
                    _upsert_points(client, name, pending)
                    pending = []
        if pending:
            _upsert_points(client, name, pending)
        for start in range(0, len(expected_ids), 256):
            chunk = expected_ids[start : start + 256]
            found = client.retrieve(
                collection_name=name,
                ids=chunk,
                with_payload=False,
                with_vectors=False,
            )
            if len(found) != len(chunk):
                raise SnapshotError(
                    ERROR_SNAPSHOT_POINT_MISMATCH,
                    f"restored collection {name} missing points",
                )
        actual = int(client.count(name, exact=True).count)
        expected = _int_of(collection.get("point_count"))
        if actual < expected:
            raise SnapshotError(
                ERROR_SNAPSHOT_POINT_MISMATCH,
                f"restored collection {name} count {actual} < {expected}",
            )
        restored.append(name)
    return restored


def _restore_local_merge(
    manifest: Mapping[str, JsonValue],
    source: Path,
    cold_path: Path,
    hot_path: Path,
    batch_size: int,
    allowed_scopes: set[str],
) -> dict[str, Any]:
    cold_path.mkdir(parents=True, exist_ok=True)
    hot_path.mkdir(parents=True, exist_ok=True)
    cold_collections: list[str] = []
    hot_collections: list[str] = []
    cold_client = QdrantClient(
        path=str(cold_path), force_disable_check_same_thread=True
    )
    try:
        cold_collections = _merge_collection(
            manifest, source, "cold", cold_client, batch_size, allowed_scopes
        )
    finally:
        _close_quietly(cold_client)
    hot_client = QdrantClient(path=str(hot_path), force_disable_check_same_thread=True)
    try:
        hot_collections = _merge_collection(
            manifest, source, "hot", hot_client, batch_size, allowed_scopes
        )
    finally:
        _close_quietly(hot_client)
    return {
        "status": "restored",
        "source_dir": str(source),
        "cold_path": str(cold_path),
        "hot_path": str(hot_path),
        "collections": cold_collections + hot_collections,
        "cold_collections": cold_collections,
        "hot_collections": hot_collections,
        "point_count": _int_of(manifest.get("point_count")),
        "payload_count": _int_of(manifest.get("payload_count")),
        "shard_count": _int_of(manifest.get("shard_count")),
        "backups": [],
        "mode": "scoped_merge",
    }


def _restore_remote_merge(
    manifest: Mapping[str, JsonValue],
    source: Path,
    layout: StorageLayout,
    batch_size: int,
    allowed_scopes: set[str],
) -> dict[str, Any]:
    _validate_remote_scope(manifest, layout)
    client = QdrantClient(
        url=layout.qdrant_url,
        api_key=layout.qdrant_api_key or None,
        force_disable_check_same_thread=True,
    )
    try:
        cold_collections = _merge_collection(
            manifest, source, "cold", client, batch_size, allowed_scopes
        )
        hot_collections = _merge_collection(
            manifest, source, "hot", client, batch_size, allowed_scopes
        )
    finally:
        _close_quietly(client)
    return {
        "status": "restored",
        "source_dir": str(source),
        "cold_path": "remote",
        "hot_path": "remote",
        "collections": cold_collections + hot_collections,
        "cold_collections": cold_collections,
        "hot_collections": hot_collections,
        "point_count": _int_of(manifest.get("point_count")),
        "payload_count": _int_of(manifest.get("payload_count")),
        "shard_count": _int_of(manifest.get("shard_count")),
        "backups": [],
        "mode": "scoped_merge",
    }


def restore_snapshot(
    source_dir: str,
    *,
    cold_path: str,
    hot_path: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    """Validate a snapshot and restore both Qdrant stores after full verification."""
    _check_batch_size(batch_size)
    schedule_status.start("snapshot_restore")
    try:
        manifest = validate_snapshot(source_dir, context=context)
        source = Path(os.path.abspath(os.path.expanduser(str(source_dir))))
        scope_filter = _manifest_scope_filter(manifest, context)
        if scope_filter is not None:
            allowed_scopes = set(scope_filter.readable_scope_ids)
            layout = StorageLayout.from_config(context) if context is not None else None
            if layout is not None and layout.qdrant_remote:
                result = _restore_remote_merge(
                    manifest, source, layout, batch_size, allowed_scopes
                )
            else:
                cold = Path(os.path.abspath(os.path.expanduser(str(cold_path))))
                hot = Path(os.path.abspath(os.path.expanduser(str(hot_path))))
                result = _restore_local_merge(
                    manifest, source, cold, hot, batch_size, allowed_scopes
                )
            schedule_status.finish("snapshot_restore", "ok", result=result)
            return result
        if context is not None:
            layout = StorageLayout.from_config(context)
            if layout.qdrant_remote:
                result = _restore_remote_snapshot(manifest, source, layout, batch_size)
                schedule_status.finish("snapshot_restore", "ok", result=result)
                return result
        cold = Path(os.path.abspath(os.path.expanduser(str(cold_path))))
        hot = Path(os.path.abspath(os.path.expanduser(str(hot_path))))
        cold_parent = cold.parent
        cold_parent.mkdir(parents=True, exist_ok=True)
        nested_hot = os.path.abspath(str(hot)).startswith(
            os.path.abspath(str(cold)) + os.sep
        )
        hot_parent = cold_parent if nested_hot else hot.parent
        hot_parent.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:10]
        cold_staging = cold_parent / f".snapshot-restore-{token}-cold"
        hot_staging = hot_parent / f".snapshot-restore-{token}-hot"
        cold_staging.mkdir(parents=True, exist_ok=False)
        hot_staging.mkdir(parents=True, exist_ok=False)
        try:
            cold_collections = _restore_store(
                manifest, "cold", source, cold_staging, batch_size
            )
            hot_collections = _restore_store(
                manifest, "hot", source, hot_staging, batch_size
            )
            backups = _swap_paths(
                cold,
                hot,
                cold_staging,
                hot_staging,
                cold_parent,
            )
        except Exception:
            for staging, parent in (
                (cold_staging, cold_parent),
                (hot_staging, hot_parent),
            ):
                if staging.exists():
                    trash = _trash_path(staging, parent)
                    try:
                        os.replace(str(staging), str(trash))
                    except OSError:
                        pass
            raise
        result = {
            "status": "restored",
            "source_dir": str(source),
            "cold_path": str(cold),
            "hot_path": str(hot),
            "collections": cold_collections + hot_collections,
            "cold_collections": cold_collections,
            "hot_collections": hot_collections,
            "point_count": _int_of(manifest.get("point_count")),
            "payload_count": _int_of(manifest.get("payload_count")),
            "shard_count": _int_of(manifest.get("shard_count")),
            "backups": backups,
        }
        schedule_status.finish("snapshot_restore", "ok", result=result)
        return result
    except SnapshotError as exc:
        schedule_status.finish("snapshot_restore", "error", error=exc.detail)
        raise
    except Exception as exc:
        schedule_status.finish("snapshot_restore", "error", error=str(exc))
        raise


def default_store_paths(
    context: TenantContext | None = None,
) -> tuple[str, str]:
    """Default cold root and derived hot root from the tenant layout."""
    ctx = context if context is not None else TenantContext.default_local()
    layout = StorageLayout.from_config(ctx)
    return layout.qdrant_path, layout.mem0_qdrant_path


class _SnapshotParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise SnapshotError(ERROR_INVALID_REQUEST, message, namespace="rest")


def _build_parser() -> argparse.ArgumentParser:
    parser = _SnapshotParser(
        prog="agent_gateway.services.memory.snapshot",
        description="Offline Qdrant memory snapshot export, validation and restore.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_store_paths(p: argparse.ArgumentParser) -> None:
        p.add_argument("--qdrant-path", default="", help="cold Qdrant root")
        p.add_argument("--hot-path", default="", help="hot mem0 Qdrant root")

    export = sub.add_parser("export", help="export Qdrant collections to shards")
    export.add_argument("target_dir_pos", nargs="?", default="")
    export.add_argument("--target-dir", default="")
    export.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    export.add_argument("--max-points", type=int, default=None)
    export.add_argument("--time-budget-seconds", type=float, default=None)
    add_store_paths(export)

    restore = sub.add_parser("restore", help="validate and restore a snapshot")
    restore.add_argument("source_dir_pos", nargs="?", default="")
    restore.add_argument("--source-dir", default="")
    restore.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    add_store_paths(restore)

    validate = sub.add_parser("validate", help="validate snapshot manifest and shards")
    validate.add_argument("source_dir_pos", nargs="?", default="")
    validate.add_argument("--source-dir", default="")
    add_store_paths(validate)
    return parser


def _emit(payload: Mapping[str, Any]) -> None:
    stream = sys.stdout if payload.get("ok") else sys.stderr
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def main(argv: list[str] | None = None) -> int:
    """Sync entry used by the host bootstrap and `python -m`."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SnapshotError as exc:
        _emit(
            {
                "ok": False,
                "operation": "parse",
                "entry": CLI_ENTRY_NAME,
                "error_code": exc.code,
                "detail": exc.detail,
            }
        )
        return CLI_EXIT_CODES["invalid_request"]
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    try:
        from agent_gateway.core.tenant import tenant_from_env

        context = tenant_from_env()
        layout = StorageLayout.from_config(context)
        default_cold = layout.qdrant_path
        default_hot_path = layout.mem0_qdrant_path
    except Exception as exc:
        _emit(
            {
                "ok": False,
                "operation": args.command,
                "entry": CLI_ENTRY_NAME,
                "error_code": ERROR_INTERNAL,
                "detail": str(exc),
            }
        )
        return CLI_EXIT_CODES["operation_error"]
    cold_path = getattr(args, "qdrant_path", "") or default_cold
    try:
        from agent_gateway.core.models import index_name, model_tag

        default_cold_abs = os.path.expanduser(cold_path)
        if layout.qdrant_remote:
            derived_hot = ""
        elif os.path.realpath(default_cold_abs) == os.path.realpath(default_cold):
            derived_hot = default_hot_path
        else:
            derived_hot = os.path.join(
                default_cold_abs,
                index_name("mem0", model_tag(layout.embedder_model)),
            )
    except Exception:
        derived_hot = os.path.join(os.path.expanduser(cold_path), "mem0")
    hot_path = getattr(args, "hot_path", "") or derived_hot
    operation = args.command
    trace_id = schedule_status.start("snapshot_cli")
    try:
        if operation == "validate":
            source_dir = args.source_dir or args.source_dir_pos
            if not source_dir:
                raise SnapshotError(
                    ERROR_INVALID_REQUEST, "--source-dir is required", namespace="rest"
                )
            manifest = validate_snapshot(
                source_dir, context=context if layout.qdrant_remote else None
            )
            if layout.qdrant_remote:
                _validate_remote_scope(manifest, layout)
            collections = _manifest_object_list(
                manifest.get("collections"), "collections"
            )
            result = {
                "status": "validated",
                "source_dir": os.path.abspath(os.path.expanduser(source_dir)),
                "schema": manifest.get("schema"),
                "schema_version": manifest.get("schema_version"),
                "embedder": manifest.get("embedder"),
                "collections": [
                    {
                        "store": item.get("store"),
                        "name": item.get("name"),
                        "vector_config": item.get("vector_config"),
                        "point_count": item.get("point_count"),
                        "payload_count": item.get("payload_count"),
                    }
                    for item in collections
                ],
                "point_count": manifest.get("point_count"),
                "payload_count": manifest.get("payload_count"),
                "shard_count": manifest.get("shard_count"),
            }
            schedule_status.finish(
                "snapshot_cli", "ok", result=result, trace_id=trace_id
            )
        elif operation == "export":
            target_dir = args.target_dir or args.target_dir_pos
            if not target_dir:
                raise SnapshotError(
                    ERROR_INVALID_REQUEST, "--target-dir is required", namespace="rest"
                )
            remote_client = (
                QdrantClient(
                    url=layout.qdrant_url,
                    api_key=layout.qdrant_api_key or None,
                    force_disable_check_same_thread=True,
                )
                if layout.qdrant_remote
                else None
            )
            try:
                manifest = export_snapshot(
                    target_dir,
                    cold_path=cold_path,
                    hot_path=hot_path,
                    cold_client=remote_client,
                    hot_client=remote_client,
                    batch_size=args.batch_size,
                    max_points=args.max_points,
                    time_budget_seconds=args.time_budget_seconds,
                    context=context if layout.qdrant_remote else None,
                    cold_collections=(layout.cold_collection,)
                    if layout.qdrant_remote
                    else None,
                    hot_collections=(layout.hot_collection,)
                    if layout.qdrant_remote
                    else None,
                )
            finally:
                _close_quietly(remote_client)
            result = manifest
            schedule_status.finish(
                "snapshot_cli",
                "ok",
                result={"operation": "export", "target_dir": target_dir},
                trace_id=trace_id,
            )
        else:
            source_dir = args.source_dir or args.source_dir_pos
            if not source_dir:
                raise SnapshotError(
                    ERROR_INVALID_REQUEST, "--source-dir is required", namespace="rest"
                )
            restored = restore_snapshot(
                source_dir,
                cold_path=cold_path,
                hot_path=hot_path,
                batch_size=args.batch_size,
                context=context if layout.qdrant_remote else None,
            )
            result = restored
            schedule_status.finish(
                "snapshot_cli",
                "ok",
                result=result,
                trace_id=trace_id,
            )
        _emit({"ok": True, "operation": operation, "entry": CLI_ENTRY_NAME, **result})
        return CLI_EXIT_CODES["ok"]
    except SnapshotError as exc:
        schedule_status.finish(
            "snapshot_cli", "error", error=exc.detail, trace_id=trace_id
        )
        _emit(
            {
                "ok": False,
                "operation": operation,
                "entry": CLI_ENTRY_NAME,
                "error_code": exc.code,
                "detail": exc.detail,
                "target_dir": getattr(args, "target_dir", "")
                or getattr(args, "target_dir_pos", ""),
                "source_dir": getattr(args, "source_dir", "")
                or getattr(args, "source_dir_pos", ""),
            }
        )
        if exc.code == ERROR_INVALID_REQUEST:
            return CLI_EXIT_CODES["invalid_request"]
        return CLI_EXIT_CODES["operation_error"]
    except Exception as exc:
        schedule_status.finish(
            "snapshot_cli", "error", error=str(exc), trace_id=trace_id
        )
        _emit(
            {
                "ok": False,
                "operation": operation,
                "entry": CLI_ENTRY_NAME,
                "error_code": ERROR_INTERNAL,
                "detail": str(exc),
            }
        )
        return CLI_EXIT_CODES["operation_error"]


if __name__ == "__main__":
    sys.exit(main())
