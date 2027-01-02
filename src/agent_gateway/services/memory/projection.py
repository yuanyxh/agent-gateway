"""Pure projection mapping, transactional graph apply, queue drain and scans."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_gateway.core import runtime_state, storage
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.principal import personal_scope_id
from agent_gateway.core.scope import (
    OWNER_SCOPE_FIELD,
    SCOPE_FIELD,
    VISIBILITY_SCOPE_FIELD,
)
from agent_gateway.core.settings import EPISODE_FIELD, StorageLayout
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.core.memory_lifecycle import (
    COLD_SOURCE_MEMORY_IDS_FIELD,
    OWNER_AGENT_FIELD,
    REVISION_FIELD,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_FIELD,
    STATUS_SUPERSEDED,
    SUPERSEDED_BY_FIELD,
    SUPERSES_FIELD,
    VISIBILITY_FIELD,
)
from agent_gateway.services.memory import store
from agent_gateway.services.memory.sync_store import SCAN_LEASE_SECONDS, SyncStore

logger = setup_logging("server")

PROJECTION_DIGEST_KEY = "projection_digest"
PROJECTED_AT_KEY = "projected_at"
PROJECTION_GENERATION_KEY = "projection_generation"
PROJECTION_TENANT_KEY = "projection_tenant_id"
PROJECTION_USER_KEY = "projection_user_id"
PROJECTION_SOURCE_KEYS_KEY = "projection_source_keys"
PROJECTION_KEYS = frozenset(
    {
        PROJECTION_DIGEST_KEY,
        PROJECTED_AT_KEY,
        PROJECTION_GENERATION_KEY,
        PROJECTION_TENANT_KEY,
        PROJECTION_USER_KEY,
        PROJECTION_SOURCE_KEYS_KEY,
    }
)
HOT_OWNED_EDGE_TYPES = ("supersedes", "episode")
COLD_OWNED_EDGE_TYPES = ("derived_from", "episode")
DELETE_OPERATIONS = frozenset({"delete", "purge", "remove"})
SCAN_DEFAULT_LAYERS = ("hot", "cold")
DEFAULT_PAGE_SIZE = 256
TITLE_CHARS = 120
DRAIN_LEASE_SECONDS = 300.0

_HOT_FLAT_SKIP = frozenset(
    {
        "id",
        "node_id",
        "memory_id",
        "layer",
        "content",
        "memory",
        "data",
        "metadata",
        "supersedes",
        "created_at",
        "source_file",
        "status",
        "type",
        "fact",
        "context",
        "point_id",
        "edges",
        "user_id",
        "agent_id",
        "run_id",
        "actor_id",
        "role",
        "hash",
        "updated_at",
        "text_lemmatized",
        "attributed_to",
        "expiration_date",
    }
)
_COLD_FLAT_SKIP = frozenset(
    {
        "id",
        "node_id",
        "layer",
        "content",
        "metadata",
        "point_id",
        "created_at",
        "source_file",
        "status",
        "type",
        "fact",
        EPISODE_FIELD,
        COLD_SOURCE_MEMORY_IDS_FIELD,
        "edges",
        "user_id",
    }
)


class ProjectionError(RuntimeError):
    pass


class PrimaryUnavailable(ProjectionError):
    pass


@dataclass(frozen=True)
class ProjectedEdge:
    from_id: str
    to_id: str
    type: str
    weight: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectedRecord:
    node_id: str
    layer: str
    status: str
    content_hash: str
    title: str
    source_file: str
    created_at: str
    type: str
    metadata: dict[str, Any]
    edges: tuple[ProjectedEdge, ...]
    digest: str
    generation: int
    tenant_id: str
    user_id: str
    partial: bool = False
    replace_owned_edges: bool = True
    owned_edge_types: tuple[str, ...] = ()
    owner_scope_id: str = ""
    visibility_scope_id: str = ""


@dataclass(frozen=True)
class PrimaryPage:
    items: list[dict[str, Any]]
    next_cursor: str | None
    remaining: int | None = None


type PrimaryPageResult = (
    PrimaryPage
    | tuple[list[dict[str, Any]], str | None]
    | tuple[list[dict[str, Any]], str | None, int | None]
)
type PrimaryPageProvider = Callable[[str, str, int], PrimaryPageResult]
type PayloadProvider = Callable[[str, str], dict[str, Any] | None]
type PointChecker = Callable[[str, str], bool]


def next_generation() -> int:
    return time.time_ns()


def _record_scope_ids(scope: TenantContext, meta: dict[str, Any]) -> tuple[str, str]:
    owner = str(meta.get(OWNER_SCOPE_FIELD) or meta.get(SCOPE_FIELD) or "")
    if not owner:
        owner = personal_scope_id(scope.tenant_id, scope.user_id)
    visibility = str(meta.get(VISIBILITY_SCOPE_FIELD) or owner)
    return owner, visibility


def _item_scope_visible(item: dict[str, Any], scope_filter: Any) -> bool:
    from agent_gateway.core.scope import metadata_visible

    nested = item.get("metadata")
    combined = {**item, **nested} if isinstance(nested, dict) else dict(item)
    return metadata_visible(combined, scope_filter)


def _canonical_digest(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def payload_digest(layer: str, payload: Any) -> str:
    return _canonical_digest({"layer": str(layer), "payload": payload})


def _title(content: str) -> tuple[str, bool]:
    line = " ".join(str(content or "").split())
    truncated = len(line) > TITLE_CHARS
    return line[:TITLE_CHARS], truncated


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def importance_source(meta: dict[str, Any]) -> str:
    """Explicit provenance wins; a non-default score cannot be unscored."""
    explicit = str(meta.get("importance_source") or "").strip()
    if explicit and explicit != "default":
        return explicit
    return "default" if _int(meta.get("importance"), 5) == 5 else "scored"


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _tags(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(tag) for tag in value if tag]


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if item]


def _strip_projection(metadata: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in metadata.items() if key not in PROJECTION_KEYS}


def _flat_metadata(
    raw: dict[str, Any], meta: dict[str, Any], skip: frozenset[str]
) -> dict[str, Any]:
    merged = dict(meta)
    for key, value in raw.items():
        if key in skip or key in PROJECTION_KEYS:
            continue
        if key not in merged:
            merged[key] = value
    return merged


def _record_digest(parts: dict[str, Any]) -> str:
    return _canonical_digest(parts)


def _edge_digest(edges: Sequence[ProjectedEdge]) -> list[list[Any]]:
    return sorted(
        [
            edge.from_id,
            edge.to_id,
            edge.type,
            round(float(edge.weight), 6),
            _canonical_digest(edge.metadata),
        ]
        for edge in edges
    )


def _resolve_scope(context: TenantContext | None) -> TenantContext:
    if context is not None:
        return context
    bound = current_tenant_context()
    return bound if bound is not None else TenantContext.default_local()


def _scope_layout(scope: TenantContext) -> StorageLayout:
    return StorageLayout.from_config(scope)


def _graph_db_path(context: TenantContext | None, db_path: str | None) -> str:
    if db_path:
        return db_path
    scope = _resolve_scope(context)
    return str(Path(scope.root).expanduser() / storage.MEMORY_GRAPH_DB)


def project_payload(
    context: TenantContext | None,
    layer: str,
    payload: dict[str, Any],
    *,
    generation: int | None = None,
) -> ProjectedRecord:
    scope = _resolve_scope(context)
    normalized = str(layer or "").strip().lower()
    raw = dict(payload or {})
    if normalized == "hot":
        record = _project_hot(scope, raw, int(generation or 0))
    elif normalized == "cold":
        record = _project_cold(scope, raw, int(generation or 0))
    else:
        raise ProjectionError(f"unknown layer: {layer}")
    return record


def _project_hot(
    scope: TenantContext, raw: dict[str, Any], generation: int
) -> ProjectedRecord:
    nested = raw.get("metadata")
    base_meta = dict(nested) if isinstance(nested, dict) else {}
    meta = _flat_metadata(raw, base_meta, _HOT_FLAT_SKIP)
    meta = _strip_projection(meta)
    node_id = str(
        raw.get("node_id")
        or raw.get("memory_id")
        or raw.get("id")
        or meta.get("point_id")
        or raw.get("point_id")
        or ""
    ).strip()
    if not node_id:
        raise ProjectionError("hot payload missing node_id")
    content = str(
        raw.get("content")
        or raw.get("memory")
        or meta.get("fact")
        or raw.get("fact")
        or raw.get("data")
        or ""
    )
    context_value = str(raw.get("context") or meta.get("context") or "")
    if not meta.get("fact") and not meta.get("context") and "\nContext: " in content:
        fact_part, context_part = content.rsplit("\nContext: ", 1)
        content = fact_part
        context_value = context_part
    status = str(raw.get("status") or meta.get(STATUS_FIELD) or STATUS_ACTIVE)
    node_type = str(raw.get("type") or meta.get("type") or "")
    source_files = _string_list(meta.get("source_files") or raw.get("source_files"))
    source_file = str(
        raw.get("source_file")
        or meta.get("source_file")
        or (source_files[0] if source_files else "")
    )
    created_at = str(raw.get("created_at") or meta.get("created_at") or "")
    supersedes = _string_list(raw.get("supersedes") or meta.get(SUPERSES_FIELD))
    title, title_truncated = _title(content)
    owner_scope, visibility_scope = _record_scope_ids(scope, meta)
    node_meta = dict(meta)
    node_meta.update(
        {
            "point_id": str(meta.get("point_id") or node_id),
            STATUS_FIELD: status,
            EPISODE_FIELD: str(meta.get(EPISODE_FIELD) or raw.get(EPISODE_FIELD) or ""),
            REVISION_FIELD: _int(meta.get(REVISION_FIELD), 1),
            SUPERSES_FIELD: supersedes,
            "type": node_type,
            "context": context_value,
            "fact": str(meta.get("fact") or content),
            "project": str(meta.get("project") or ""),
            "subsystem": str(meta.get("subsystem") or ""),
            "task": str(meta.get("task") or ""),
            "task_type": str(meta.get("task_type") or ""),
            "ticket": str(meta.get("ticket") or ""),
            "language": str(meta.get("language") or ""),
            "interaction": str(meta.get("interaction") or ""),
            "session_id": str(meta.get("session_id") or ""),
            "narrative_role": str(meta.get("narrative_role") or ""),
            "source_files": source_files,
            "source_url": str(meta.get("source_url") or ""),
            "generated_by": str(meta.get("generated_by") or ""),
            "level": _int(meta.get("level"), 0),
            "importance": _int(meta.get("importance"), 5),
            "importance_source": importance_source(meta),
            "title_truncated": title_truncated,
            "protected": bool(meta.get("protected", False)),
            "tags": _tags(meta.get("tags")),
            "confidence": _float(meta.get("confidence"), 1.0),
            VISIBILITY_FIELD: str(meta.get(VISIBILITY_FIELD) or "all"),
            OWNER_AGENT_FIELD: str(meta.get(OWNER_AGENT_FIELD) or "unknown"),
            OWNER_SCOPE_FIELD: owner_scope,
            VISIBILITY_SCOPE_FIELD: visibility_scope,
            SCOPE_FIELD: owner_scope,
        }
    )
    edges: list[ProjectedEdge] = [
        ProjectedEdge(node_id, sid, "supersedes")
        for sid in supersedes
        if sid and sid != node_id
    ]
    superseded_by = str(meta.get(SUPERSEDED_BY_FIELD) or "").strip()
    if status == STATUS_SUPERSEDED and superseded_by and superseded_by != node_id:
        edges.append(ProjectedEdge(superseded_by, node_id, "supersedes"))
    disputed_by = str(meta.get("disputed_by") or "").strip()
    if meta.get("disputed") and disputed_by and disputed_by != node_id:
        left, right = sorted((node_id, disputed_by))
        edges.append(
            ProjectedEdge(
                left,
                right,
                "disputes",
                metadata={"reason": str(meta.get("dispute_reason") or "")},
            )
        )
    digest_meta = {
        key: value for key, value in node_meta.items() if key not in PROJECTION_KEYS
    }
    digest = _record_digest(
        {
            "partial": False,
            "layer": "hot",
            "node_id": node_id,
            "status": status,
            "content_hash": store.content_hash(content),
            "title": title,
            "source_file": source_file,
            "type": node_type,
            "metadata": digest_meta,
            "edges": _edge_digest(edges),
        }
    )
    return ProjectedRecord(
        node_id=node_id,
        layer="hot",
        status=status,
        content_hash=store.content_hash(content),
        title=title,
        source_file=source_file,
        created_at=created_at,
        type=node_type,
        metadata=node_meta,
        edges=tuple(edges),
        digest=digest,
        generation=generation,
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        partial=False,
        replace_owned_edges=True,
        owned_edge_types=HOT_OWNED_EDGE_TYPES,
        owner_scope_id=owner_scope,
        visibility_scope_id=visibility_scope,
    )


def _project_cold(
    scope: TenantContext, raw: dict[str, Any], generation: int
) -> ProjectedRecord:
    nested = raw.get("metadata")
    base_meta = dict(nested) if isinstance(nested, dict) else {}
    meta = _flat_metadata(raw, base_meta, _COLD_FLAT_SKIP)
    meta = _strip_projection(meta)
    content = str(
        raw.get("content")
        or meta.get("fact")
        or raw.get("fact")
        or raw.get("data")
        or ""
    )
    source_file = str(raw.get("source_file") or meta.get("source_file") or "")
    content_hash = store.content_hash(content)
    owner_scope, visibility_scope = _record_scope_ids(scope, meta)
    explicit_node_id = str(raw.get("node_id") or meta.get("node_id") or "").strip()
    if explicit_node_id:
        node_id = explicit_node_id
    else:
        explicit_scope = bool(
            str(
                meta.get(OWNER_SCOPE_FIELD)
                or meta.get(SCOPE_FIELD)
                or meta.get(VISIBILITY_SCOPE_FIELD)
                or ""
            ).strip()
        )
        node_id = store.cold_node_id(
            source_file,
            content_hash,
            owner_scope if explicit_scope else "",
        )
    if not node_id:
        raise ProjectionError("cold payload missing node_id")
    point_id = str(
        raw.get("point_id") or raw.get("id") or meta.get("point_id") or ""
    ).strip()
    explicit_status = raw.get("status") or meta.get(STATUS_FIELD)
    if explicit_status:
        status = str(explicit_status)
    elif raw.get("archived") is True or meta.get("archived") is True:
        status = STATUS_ARCHIVED
    else:
        status = STATUS_ACTIVE
    node_type = str(raw.get("type") or meta.get("type") or "")
    created_at = str(raw.get("created_at") or meta.get("created_at") or "")
    source_memory_ids = _string_list(
        raw.get(COLD_SOURCE_MEMORY_IDS_FIELD)
        or meta.get(COLD_SOURCE_MEMORY_IDS_FIELD)
        or raw.get("source_memory_ids")
        or meta.get("source_memory_ids")
    )
    title, title_truncated = _title(content)
    legacy_ids = _string_list(meta.get("legacy_ids") or raw.get("legacy_ids"))
    owner_scope, visibility_scope = _record_scope_ids(scope, meta)
    node_meta = dict(meta)
    node_meta.update(
        {
            "point_id": point_id,
            "legacy_ids": legacy_ids,
            STATUS_FIELD: status,
            EPISODE_FIELD: str(meta.get(EPISODE_FIELD) or raw.get(EPISODE_FIELD) or ""),
            "fact": content,
            COLD_SOURCE_MEMORY_IDS_FIELD: source_memory_ids,
            "source_memory_ids": source_memory_ids,
            "importance": _int(meta.get("importance"), 5),
            "importance_source": importance_source(meta),
            "protected": bool(meta.get("protected", False)),
            "title_truncated": title_truncated,
            OWNER_SCOPE_FIELD: owner_scope,
            VISIBILITY_SCOPE_FIELD: visibility_scope,
            SCOPE_FIELD: owner_scope,
        }
    )
    edges = [
        ProjectedEdge(node_id, source, "derived_from")
        for source in source_memory_ids
        if source and source != node_id
    ]
    digest_meta = {
        key: value for key, value in node_meta.items() if key not in PROJECTION_KEYS
    }
    digest = _record_digest(
        {
            "partial": False,
            "layer": "cold",
            "node_id": node_id,
            "status": status,
            "content_hash": content_hash,
            "title": title,
            "source_file": source_file,
            "type": node_type,
            "metadata": digest_meta,
            "edges": _edge_digest(edges),
        }
    )
    return ProjectedRecord(
        node_id=node_id,
        layer="cold",
        status=status,
        content_hash=content_hash,
        title=title,
        source_file=source_file,
        created_at=created_at,
        type=node_type,
        metadata=node_meta,
        edges=tuple(edges),
        digest=digest,
        generation=generation,
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        partial=False,
        replace_owned_edges=True,
        owned_edge_types=COLD_OWNED_EDGE_TYPES,
        owner_scope_id=owner_scope,
        visibility_scope_id=visibility_scope,
    )


def project_status(
    context: TenantContext | None,
    layer: str,
    source_id: str,
    status: str,
    *,
    superseded_by: str = "",
    generation: int | None = None,
) -> ProjectedRecord:
    scope = _resolve_scope(context)
    normalized = str(layer or "hot").strip().lower()
    node_id = str(source_id or "").strip()
    if not node_id:
        raise ProjectionError("status projection missing node_id")
    edge_list: list[ProjectedEdge] = []
    if status == STATUS_SUPERSEDED and superseded_by and superseded_by != node_id:
        edge_list.append(ProjectedEdge(superseded_by, node_id, "supersedes"))
    edges = tuple(edge_list)
    superseded_by_meta = (
        superseded_by
        if status == STATUS_SUPERSEDED and superseded_by != node_id
        else ""
    )
    metadata = {"superseded_by": superseded_by_meta}
    digest = _record_digest(
        {
            "partial": True,
            "layer": normalized,
            "node_id": node_id,
            "status": status,
            "metadata": metadata,
            "edges": _edge_digest(edges),
        }
    )
    owned = COLD_OWNED_EDGE_TYPES if normalized == "cold" else HOT_OWNED_EDGE_TYPES
    return ProjectedRecord(
        node_id=node_id,
        layer=normalized,
        status=status,
        content_hash="",
        title="",
        source_file="",
        created_at="",
        type="",
        metadata=metadata,
        edges=edges,
        digest=digest,
        generation=int(generation or 0),
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        partial=True,
        replace_owned_edges=True,
        owned_edge_types=owned,
    )


def _decode_metadata(raw: object) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _fetch_node(connection: sqlite3.Connection, node_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT node_id, layer, status, content_hash, title, source_file, "
        "created_at, updated_at, metadata, owner_scope_id, visibility_scope_id "
        "FROM memory_nodes WHERE node_id=?",
        (node_id,),
    ).fetchone()
    if row is None:
        return None
    data = {
        "node_id": str(row[0]),
        "layer": str(row[1] or ""),
        "status": str(row[2] or ""),
        "content_hash": str(row[3] or ""),
        "title": str(row[4] or ""),
        "source_file": str(row[5] or ""),
        "created_at": str(row[6] or ""),
        "updated_at": str(row[7] or ""),
        "metadata": _decode_metadata(row[8]),
        "owner_scope_id": str(row[9] or ""),
        "visibility_scope_id": str(row[10] or ""),
    }
    return data


_UPSERT_NODE_SQL = """
INSERT INTO memory_nodes
  (node_id, layer, type, status, content_hash, title, source_file,
   created_at, updated_at, metadata, owner_scope_id, visibility_scope_id,
   promoted_from_scope_id)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(node_id) DO UPDATE SET
  layer=excluded.layer,
  type=excluded.type,
  status=excluded.status,
  content_hash=excluded.content_hash,
  title=excluded.title,
  source_file=excluded.source_file,
  created_at=CASE
    WHEN memory_nodes.created_at != '' THEN memory_nodes.created_at
    ELSE excluded.created_at END,
  updated_at=excluded.updated_at,
  metadata=excluded.metadata,
  owner_scope_id=CASE WHEN excluded.owner_scope_id != ''
    THEN excluded.owner_scope_id ELSE memory_nodes.owner_scope_id END,
  visibility_scope_id=CASE WHEN excluded.visibility_scope_id != ''
    THEN excluded.visibility_scope_id ELSE memory_nodes.visibility_scope_id END,
  promoted_from_scope_id=CASE WHEN excluded.promoted_from_scope_id != ''
    THEN excluded.promoted_from_scope_id ELSE memory_nodes.promoted_from_scope_id END
"""


def _episode_edges(
    connection: sqlite3.Connection, record: ProjectedRecord
) -> list[ProjectedEdge]:
    episode = str(record.metadata.get(EPISODE_FIELD) or "").strip()
    if not episode:
        return []
    sql = (
        "SELECT node_id FROM memory_nodes WHERE json_valid(metadata) "
        "AND json_extract(metadata, '$.episode_id')=? AND node_id!=?"
    )
    params: list[object] = [episode, record.node_id]
    if record.layer == "hot":
        sql += " AND layer='hot'"
    if record.owner_scope_id:
        sql += " AND (owner_scope_id=? OR visibility_scope_id=?)"
        params.extend([record.owner_scope_id, record.owner_scope_id])
    sql += " LIMIT 200"
    rows = connection.execute(sql, params).fetchall()
    return [
        ProjectedEdge(record.node_id, str(row[0]), "episode") for row in rows if row[0]
    ]


def _normalize_edges(
    record: ProjectedRecord, extra: Sequence[ProjectedEdge]
) -> list[ProjectedEdge]:
    seen: set[tuple[str, str, str]] = set()
    result: list[ProjectedEdge] = []
    for edge in [*record.edges, *extra]:
        if (
            not edge.from_id
            or not edge.to_id
            or edge.from_id == edge.to_id
            or edge.type not in store.CONTROLLED_EDGE_TYPES
        ):
            continue
        key = (edge.from_id, edge.to_id, edge.type)
        if key in seen:
            continue
        seen.add(key)
        result.append(edge)
    return result


def _insert_edges(
    connection: sqlite3.Connection,
    edges: Sequence[ProjectedEdge],
    now_iso: str,
    scope_id: str = "",
) -> int:
    rows: list[tuple[str, str, str, float, str, str, str]] = []
    for edge in edges:
        if edge.type not in store.CONTROLLED_EDGE_TYPES:
            raise ValueError(f"unknown edge type: {edge.type}")
        payload = json.dumps(edge.metadata or {}, ensure_ascii=False, sort_keys=True)
        rows.append(
            (
                edge.from_id,
                edge.to_id,
                edge.type,
                float(edge.weight),
                now_iso,
                payload,
                scope_id,
            )
        )
    if not rows:
        return 0
    connection.executemany(
        """
        INSERT INTO memory_edges
          (from_id, to_id, type, predicate, weight, created_at, metadata, scope_id)
        VALUES (?, ?, ?, '', ?, ?, ?, ?)
        ON CONFLICT(from_id, to_id, type, predicate) DO UPDATE SET
          weight=excluded.weight,
          metadata=excluded.metadata,
          scope_id=CASE WHEN excluded.scope_id != ''
            THEN excluded.scope_id ELSE memory_edges.scope_id END
        """,
        rows,
    )
    return len(rows)


def apply_projection(
    connection: sqlite3.Connection,
    context: TenantContext | None,
    record: ProjectedRecord,
) -> bool:
    scope = _resolve_scope(context)
    if record.tenant_id and record.tenant_id != scope.tenant_id:
        raise ProjectionError("record tenant does not match context")
    now_iso = datetime.now(timezone.utc).isoformat()
    started = not connection.in_transaction
    if started:
        connection.execute("BEGIN IMMEDIATE")
    else:
        connection.execute("SAVEPOINT memory_projection")
    try:
        applied = _apply_in_transaction(connection, scope, record, now_iso)
    except Exception:
        if started:
            connection.rollback()
        else:
            connection.execute("ROLLBACK TO SAVEPOINT memory_projection")
            connection.execute("RELEASE SAVEPOINT memory_projection")
        raise
    if started:
        connection.commit()
    else:
        connection.execute("RELEASE SAVEPOINT memory_projection")
    return applied


def _apply_in_transaction(
    connection: sqlite3.Connection,
    scope: TenantContext,
    record: ProjectedRecord,
    now_iso: str,
) -> bool:
    existing = _fetch_node(connection, record.node_id)
    existing_meta = dict((existing or {}).get("metadata") or {})
    existing_tenant = str(existing_meta.get(PROJECTION_TENANT_KEY) or "")
    if existing_tenant and existing_tenant != record.tenant_id:
        logger.warning(
            f"[projection] tenant collision skipped for {record.node_id}: "
            f"{existing_tenant} != {record.tenant_id}"
        )
        return False
    existing_gen = _int(existing_meta.get(PROJECTION_GENERATION_KEY), 0)
    if record.generation < existing_gen:
        return False
    if (
        existing_meta.get(PROJECTION_DIGEST_KEY) == record.digest
        and existing is not None
    ):
        return False
    projection_meta = {
        PROJECTION_DIGEST_KEY: record.digest,
        PROJECTED_AT_KEY: now_iso,
        PROJECTION_GENERATION_KEY: record.generation,
        PROJECTION_TENANT_KEY: record.tenant_id,
        PROJECTION_USER_KEY: record.user_id,
    }
    if record.partial:
        if existing is None:
            return False
        merged = dict(existing_meta)
        merged[STATUS_FIELD] = record.status
        merged.update(record.metadata)
        merged.update(projection_meta)
        connection.execute(
            "UPDATE memory_nodes SET status=?, metadata=?, updated_at=? WHERE node_id=?",
            (
                record.status,
                json.dumps(merged, ensure_ascii=False, sort_keys=True),
                now_iso,
                record.node_id,
            ),
        )
        edges = _normalize_edges(record, [])
        incoming_supersedes = any(
            edge.type == "supersedes" and edge.to_id == record.node_id for edge in edges
        )
        if record.status != STATUS_SUPERSEDED or incoming_supersedes:
            connection.execute(
                "DELETE FROM memory_edges WHERE to_id=? AND type='supersedes'",
                (record.node_id,),
            )
        _insert_edges(connection, edges, now_iso, record.owner_scope_id)
        return True
    previous_source = set(_string_list(existing_meta.get(PROJECTION_SOURCE_KEYS_KEY)))
    merged = {
        key: value
        for key, value in existing_meta.items()
        if key not in previous_source and key not in PROJECTION_KEYS
    }
    merged.update(record.metadata)
    if record.layer == "cold" and existing is not None:
        previous_point = str(existing_meta.get("point_id") or "")
        current_point = str(merged.get("point_id") or "")
        legacy = _string_list(existing_meta.get("legacy_ids")) + _string_list(
            merged.get("legacy_ids")
        )
        deduped = list(dict.fromkeys(item for item in legacy if item))
        if (
            previous_point
            and previous_point != current_point
            and previous_point not in deduped
        ):
            deduped.append(previous_point)
        merged["legacy_ids"] = deduped
    merged[PROJECTION_SOURCE_KEYS_KEY] = sorted(str(key) for key in record.metadata)
    merged.update(projection_meta)
    created_at = (
        (str(existing.get("created_at") or "") if existing is not None else "")
        or record.created_at
        or now_iso
    )
    connection.execute(
        _UPSERT_NODE_SQL,
        (
            record.node_id,
            record.layer,
            record.type,
            record.status,
            record.content_hash,
            record.title,
            record.source_file,
            created_at,
            now_iso,
            json.dumps(merged, ensure_ascii=False, sort_keys=True),
            record.owner_scope_id,
            record.visibility_scope_id,
            "",
        ),
    )
    episode_edges = _episode_edges(connection, record)
    edges = _normalize_edges(record, episode_edges)
    if record.replace_owned_edges and record.owned_edge_types:
        placeholders = ",".join("?" for _ in record.owned_edge_types)
        connection.execute(
            f"DELETE FROM memory_edges WHERE from_id=? AND type IN ({placeholders})",
            (record.node_id, *record.owned_edge_types),
        )
    incoming_supersedes = any(
        edge.type == "supersedes" and edge.to_id == record.node_id for edge in edges
    )
    if record.status != STATUS_SUPERSEDED or incoming_supersedes:
        connection.execute(
            "DELETE FROM memory_edges WHERE to_id=? AND type='supersedes'",
            (record.node_id,),
        )
    _insert_edges(connection, edges, now_iso, record.owner_scope_id)
    return True


def apply_record(
    context: TenantContext | None,
    record: ProjectedRecord,
    *,
    db_path: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> bool:
    scope = _resolve_scope(context)
    if connection is not None:
        return apply_projection(connection, scope, record)
    with store.connect(_graph_db_path(scope, db_path)) as conn:
        return apply_projection(conn, scope, record)


def project_one(
    context: TenantContext | None,
    layer: str,
    payload: dict[str, Any],
    *,
    db_path: str | None = None,
    generation: int | None = None,
    connection: sqlite3.Connection | None = None,
) -> bool:
    gen = next_generation() if generation is None else int(generation)
    record = project_payload(context, layer, payload, generation=gen)
    return apply_record(context, record, db_path=db_path, connection=connection)


def _point_to_payload(point: Any) -> dict[str, Any]:
    payload = getattr(point, "payload", None)
    data = dict(payload) if isinstance(payload, dict) else {}
    data["id"] = str(getattr(point, "id", "") or "")
    return data


def _default_primary_page(
    scope: TenantContext, layer: str, cursor: str, limit: int
) -> PrimaryPage:
    if layer == "hot":
        hot = runtime_state.get_hot_memory()
        if hot is None:
            raise PrimaryUnavailable("hot primary unavailable")
        vector_store = getattr(hot, "vector_store", None)
        client = getattr(vector_store, "client", None)
        if vector_store is None or client is None or not hasattr(client, "scroll"):
            raise PrimaryUnavailable("hot primary unavailable")
        query_filter = None
        create_filter = getattr(vector_store, "_create_filter", None)
        if callable(create_filter):
            try:
                query_filter = create_filter({"user_id": scope.user_id})
            except Exception:
                query_filter = None
        result = client.scroll(
            collection_name=str(getattr(vector_store, "collection_name", "") or ""),
            scroll_filter=query_filter,
            limit=int(limit),
            offset=cursor or None,
            with_payload=True,
            with_vectors=False,
        )
        points, next_offset = result if isinstance(result, tuple) else (result, None)
        return PrimaryPage(
            items=[_point_to_payload(point) for point in points or []],
            next_cursor=str(next_offset) if next_offset is not None else None,
        )
    if layer == "cold":
        qdrant = runtime_state.get_qdrant()
        if qdrant is None or not hasattr(qdrant, "scroll"):
            raise PrimaryUnavailable("cold primary unavailable")
        layout = _scope_layout(scope)

        result = qdrant.scroll(
            collection_name=layout.cold_collection,
            with_payload=True,
            with_vectors=False,
            limit=int(limit),
            offset=cursor or None,
        )
        points, next_offset = result if isinstance(result, tuple) else (result, None)
        return PrimaryPage(
            items=[_point_to_payload(point) for point in points or []],
            next_cursor=str(next_offset) if next_offset is not None else None,
        )
    raise ProjectionError(f"unknown layer: {layer}")


def _normalize_page(result: PrimaryPageResult) -> PrimaryPage:
    if isinstance(result, PrimaryPage):
        return result
    if len(result) == 2:
        items, next_cursor = result
        return PrimaryPage(items=list(items), next_cursor=next_cursor)
    items, next_cursor, remaining = result
    return PrimaryPage(items=list(items), next_cursor=next_cursor, remaining=remaining)


def _call_page(
    context: TenantContext,
    layer: str,
    cursor: str,
    limit: int,
    provider: PrimaryPageProvider | None,
) -> PrimaryPage:
    if provider is None:
        return _default_primary_page(context, layer, cursor, limit)
    return _normalize_page(provider(layer, cursor, limit))


def _load_default_primary(
    scope: TenantContext, layer: str, source_id: str
) -> dict[str, Any] | None:
    if layer == "hot":
        hot = runtime_state.get_hot_memory()
        if hot is None:
            raise PrimaryUnavailable("hot primary unavailable")
        row = hot.get(source_id)
        if not row:
            from agent_gateway.services.memory import archive as memory_archive

            try:
                archived = memory_archive.get_archived_payload(
                    hot, source_id, raise_on_error=True
                )
            except Exception as exc:  # noqa: BLE001 - ambiguous primary presence
                raise PrimaryUnavailable("hot archive read failed") from exc
            if archived is not None:
                row = memory_archive.row_from_payload(source_id, archived)
        if not row:
            return None
        payload = dict(row) if isinstance(row, dict) else {}
        payload.setdefault("id", source_id)
        return payload
    if layer == "cold":
        qdrant = runtime_state.get_qdrant()
        if qdrant is None:
            raise PrimaryUnavailable("cold primary unavailable")
        layout = _scope_layout(scope)

        points = qdrant.retrieve(
            collection_name=layout.cold_collection,
            ids=[source_id],
            with_payload=True,
            with_vectors=False,
        )
        if not points:
            return None
        return _point_to_payload(points[0])
    raise ProjectionError(f"unknown layer: {layer}")


def _primary_presence(
    scope: TenantContext,
    layer: str,
    source_id: str,
    payload_provider: PayloadProvider | None,
) -> bool:
    if payload_provider is not None:
        return payload_provider(layer, source_id) is not None
    return _load_default_primary(scope, layer, source_id) is not None


def _resolve_payload(
    scope: TenantContext,
    layer: str,
    source_id: str,
    payload_provider: PayloadProvider | None,
) -> dict[str, Any] | None:
    if payload_provider is not None:
        return payload_provider(layer, source_id)
    return _load_default_primary(scope, layer, source_id)


def _delete_graph_node(
    scope: TenantContext,
    db_path: str | None,
    tombstone: dict[str, Any],
    scope_id: str = "",
) -> bool:
    path = _graph_db_path(scope, db_path)
    source_id = str(tombstone.get("source_id") or "")
    node_id = str(tombstone.get("node_id") or "") or source_id
    point_id = str(tombstone.get("point_id") or "")
    with store.connect(path) as connection:
        exists = connection.execute(
            "SELECT node_id FROM memory_nodes WHERE node_id=?", (node_id,)
        ).fetchone()
        if exists is None and point_id:
            row = connection.execute(
                "SELECT node_id FROM memory_nodes WHERE json_valid(metadata) AND "
                "(json_extract(metadata, '$.point_id')=? OR EXISTS "
                "(SELECT 1 FROM json_each(memory_nodes.metadata, '$.legacy_ids') "
                "WHERE json_each.value=?)) LIMIT 1",
                (point_id, point_id),
            ).fetchone()
            if row is not None:
                node_id = str(row[0])
        if not node_id:
            return False
        owner_row = connection.execute(
            "SELECT owner_scope_id, visibility_scope_id FROM memory_nodes "
            "WHERE node_id=?",
            (node_id,),
        ).fetchone()
        if owner_row is not None:
            owner = str(owner_row[0] or "")
            visibility = str(owner_row[1] or "")
            if owner or visibility:
                if not scope_id or scope_id not in (owner, visibility):
                    return False
            elif scope.tenant_id != "local":
                return False
        connection.execute(
            "DELETE FROM fact_embeddings WHERE edge_id IN ("
            "SELECT edge_id FROM memory_edges WHERE from_id=? OR to_id=?)",
            (node_id, node_id),
        )
        connection.execute(
            "DELETE FROM memory_edges WHERE from_id=? OR to_id=?",
            (node_id, node_id),
        )
        neuron_rows = connection.execute(
            "SELECT neuron_id FROM neuron_members WHERE memory_id=?", (node_id,)
        ).fetchall()
        neuron_ids = [str(row[0]) for row in neuron_rows]
        connection.execute("DELETE FROM neuron_members WHERE memory_id=?", (node_id,))
        for neuron_id in neuron_ids:
            connection.execute(
                "UPDATE neurons SET member_count=("
                "SELECT COUNT(*) FROM neuron_members "
                "WHERE neuron_members.neuron_id=neurons.neuron_id) "
                "WHERE neuron_id=?",
                (neuron_id,),
            )
        connection.execute("DELETE FROM entity_mentions WHERE memory_id=?", (node_id,))
        connection.execute("DELETE FROM memory_nodes WHERE node_id=?", (node_id,))
        connection.execute("DELETE FROM memory_activation WHERE node_id=?", (node_id,))
        return True


class _LeaseHeartbeat:
    def __init__(
        self,
        store_obj: SyncStore,
        job_id: int,
        owner: str,
        lease_s: float,
        interval_s: float,
    ) -> None:
        self.store_obj = store_obj
        self.job_id = job_id
        self.owner = owner
        self.lease_s = float(lease_s)
        self.interval_s = max(0.01, float(interval_s))
        self._stop = threading.Event()
        self.lost = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                if not self.store_obj.renew(
                    self.job_id, self.owner, lease_s=self.lease_s
                ):
                    self.lost.set()
                    return
            except Exception as exc:  # noqa: BLE001 - heartbeat retries next tick
                logger.warning(
                    f"[projection] lease renew error for job {self.job_id}: "
                    f"{type(exc).__name__}"
                )

    def __enter__(self) -> _LeaseHeartbeat:
        try:
            if not self.store_obj.renew(self.job_id, self.owner, lease_s=self.lease_s):
                self.lost.set()
        except Exception as exc:  # noqa: BLE001 - heartbeat starts on next tick
            logger.warning(
                f"[projection] lease renew error for job {self.job_id}: "
                f"{type(exc).__name__}"
            )
        self._thread = threading.Thread(
            target=self._run,
            name=f"projection-lease-{self.job_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_s + 1.0)


def _job_identity(
    base: TenantContext, job: dict[str, Any]
) -> tuple[TenantContext, Any, Any, Any]:
    from agent_gateway.core.principal import Principal, ScopeRef
    from agent_gateway.core.scope import scope_filter_for

    scope_id_value = str(job.get("scope_id") or "")
    user_id = str(job.get("user_id") or base.user_id)
    tenant_id = str(job.get("tenant_id") or base.tenant_id)
    if tenant_id != base.tenant_id:
        tenant_id = base.tenant_id
    if not scope_id_value:
        scope_id_value = personal_scope_id(tenant_id, user_id)
    scope_id_value = str(scope_id_value)
    principal = Principal(
        tenant_id=tenant_id,
        user_id=user_id or "unknown",
        readable_scope_ids=(scope_id_value,),
        writable_scope_ids=(scope_id_value,),
        active_scope_id=scope_id_value,
        mode="local" if tenant_id == "local" else "jwt",
    )
    scope_ref = ScopeRef(
        tenant_id=tenant_id, scope_id=scope_id_value, user_id=principal.user_id
    )
    job_scope = TenantContext(
        tenant_id=tenant_id,
        user_id=principal.user_id,
        root=base.root,
    )
    return (
        job_scope,
        principal,
        scope_ref,
        scope_filter_for(principal, "authorized", None),
    )


def _process_job(
    job: dict[str, Any],
    scope: TenantContext,
    store_obj: SyncStore,
    owner: str,
    connection: sqlite3.Connection,
    payload_provider: PayloadProvider | None,
    db_path: str | None,
    lease_s: float,
) -> str:
    job_id = int(job["job_id"])
    layer = str(job["layer"])
    source_id = str(job["source_id"])
    operation = str(job["operation"]).lower()
    job_scope_id = str(job.get("scope_id") or "") or personal_scope_id(
        scope.tenant_id, scope.user_id
    )
    if not store_obj.renew(job_id, owner, lease_s=lease_s):
        return "failed"
    try:
        tombstone = store_obj.pending_tombstone(layer, source_id, scope_id=job_scope_id)
        if operation in DELETE_OPERATIONS:
            if tombstone is None:
                confirmed = store_obj.latest_tombstone(
                    layer, source_id, scope_id=job_scope_id
                )
                if confirmed is None or confirmed.get("status") != "confirmed":
                    store_obj.fail(job_id, "tombstone missing", owner=owner)
                    return "failed"
                if _primary_presence(scope, layer, source_id, payload_provider):
                    store_obj.fail(job_id, "primary still present", owner=owner)
                    return "failed"
                if not _delete_graph_node(scope, db_path, confirmed, job_scope_id):
                    store_obj.fail(job_id, "graph delete rejected", owner=owner)
                    return "failed"
                if not store_obj.ack(job_id, owner=owner):
                    logger.warning(
                        f"[projection] ack rejected for job {job_id}: lease lost"
                    )
                    return "failed"
                return "succeeded"
            present = _primary_presence(scope, layer, source_id, payload_provider)
            if present:
                store_obj.fail(job_id, "primary still present", owner=owner)
                return "failed"
            if not _delete_graph_node(scope, db_path, tombstone, job_scope_id):
                store_obj.fail(job_id, "graph delete rejected", owner=owner)
                return "failed"
            store_obj.mark_primary_deleted(int(tombstone["tombstone_id"]))
            store_obj.confirm_tombstone(int(tombstone["tombstone_id"]))
            if not store_obj.ack(job_id, owner=owner):
                logger.warning(
                    f"[projection] ack rejected for job {job_id}: lease lost"
                )
                return "failed"
            store_obj.ack_delete_jobs(
                layer,
                source_id,
                max_generation=int(tombstone.get("generation") or 0),
            )
            return "succeeded"
        payload = _resolve_payload(scope, layer, source_id, payload_provider)
        if payload is None:
            store_obj.fail(job_id, "primary payload missing", owner=owner)
            return "failed"
        record = project_payload(
            scope, layer, payload, generation=int(job["generation"])
        )
        apply_record(scope, record, connection=connection)
        if not store_obj.ack(job_id, owner=owner):
            logger.warning(f"[projection] ack rejected for job {job_id}: lease lost")
            return "failed"
        return "succeeded"
    except PrimaryUnavailable as exc:
        store_obj.fail(job_id, str(exc), owner=owner)
        return "failed"
    except Exception as exc:  # noqa: BLE001 - one job must not stop the batch
        logger.warning(f"[projection] job {job_id} failed: {exc}")
        store_obj.fail(job_id, str(exc), owner=owner)
        return "failed"


def drain_queue(
    context: TenantContext | None = None,
    limit: int = 100,
    *,
    sync_store: SyncStore | None = None,
    payload_provider: PayloadProvider | None = None,
    db_path: str | None = None,
    lease_s: float = DRAIN_LEASE_SECONDS,
    renew_interval_s: float | None = None,
) -> dict[str, Any]:
    scope = _resolve_scope(context)
    store_obj = sync_store or SyncStore(scope)
    owner = f"drain:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    jobs = store_obj.claim(limit, lease_s=lease_s, owner=owner)
    interval = (
        float(renew_interval_s)
        if renew_interval_s is not None
        else max(0.05, min(float(lease_s) / 3.0, 30.0))
    )
    processed = 0
    succeeded = 0
    failed = 0
    connection_cm = (
        store.connect(_graph_db_path(scope, db_path)) if jobs else nullcontext(None)
    )
    with connection_cm as connection:
        for job in jobs:
            assert connection is not None
            job_id = int(job["job_id"])
            processed += 1
            try:
                job_scope, principal, scope_ref, scope_filter = _job_identity(
                    scope, job
                )
            except Exception as exc:  # noqa: BLE001 - poison job must not stall batch
                logger.warning(f"[projection] job {job_id} invalid identity: {exc}")
                store_obj.fail(job_id, f"invalid job identity: {exc}", owner=owner)
                failed += 1
                continue
            from agent_gateway.core.scope import bind_identity
            from agent_gateway.core.tenant import bind_tenant_context

            heartbeat = _LeaseHeartbeat(store_obj, job_id, owner, lease_s, interval)
            with (
                bind_tenant_context(job_scope),
                bind_identity(principal, scope_ref, scope_filter),
                heartbeat,
            ):
                outcome = _process_job(
                    job,
                    job_scope,
                    store_obj,
                    owner,
                    connection,
                    payload_provider,
                    db_path,
                    lease_s,
                )
            if outcome == "succeeded":
                succeeded += 1
            else:
                failed += 1
    stats = store_obj.queue_stats()
    remaining = int(stats["remaining"])
    return {
        "processed": processed,
        "succeeded": succeeded,
        "failed": failed,
        "remaining": remaining,
        "truncated": remaining > 0,
        "quarantined": int(stats["quarantined"]),
        "queue": stats,
        "status": "ok",
        "jobs": len(jobs),
    }


def _encode_cursor(layer_index: int, offset: str) -> str:
    return json.dumps(
        {"layer_index": int(layer_index), "offset": offset},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(raw: str, layer_count: int) -> tuple[int, str]:
    if not raw:
        return 0, ""
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return 0, raw
    if not isinstance(loaded, dict):
        return 0, raw
    index = _int(loaded.get("layer_index"), 0)
    index = max(0, min(index, layer_count))
    return index, str(loaded.get("offset") or "")


def _empty_orphan_report() -> dict[str, int]:
    return {"candidates": 0, "isolated": 0, "resolved": 0, "total": 0}


def _default_point_present(scope: TenantContext, layer: str, source_id: str) -> bool:
    try:
        return _load_default_primary(scope, layer, source_id) is not None
    except Exception:  # noqa: BLE001 - unverifiable primary must not isolate orphans
        return True


def _finalize_orphans(
    scope: TenantContext,
    store_obj: SyncStore,
    scan_id: str,
    layers: tuple[str, ...],
    db_path: str | None,
    point_checker: PointChecker | None,
) -> dict[str, int]:
    checker = point_checker or (
        lambda layer, source_id: _default_point_present(scope, layer, source_id)
    )
    seen = store_obj.scan_seen(scan_id)
    graph_path = _graph_db_path(scope, db_path)
    layer_placeholders = ",".join("?" for _ in layers)
    from agent_gateway.core.scope import current_scope_filter

    filt = current_scope_filter()
    graph_nodes: list[tuple[str, str]] = []
    with store.connect(graph_path) as connection:
        if filt is not None:
            allowed_scopes = tuple(filt.readable_scope_ids)
            scope_marks = ",".join("?" for _ in allowed_scopes)
            rows = connection.execute(
                f"SELECT layer, node_id FROM memory_nodes "
                f"WHERE layer IN ({layer_placeholders}) "
                f"AND (owner_scope_id IN ({scope_marks}) "
                f"OR visibility_scope_id IN ({scope_marks}))",
                [*layers, *allowed_scopes, *allowed_scopes],
            ).fetchall()
        else:
            rows = connection.execute(
                f"SELECT layer, node_id FROM memory_nodes "
                f"WHERE layer IN ({layer_placeholders})",
                list(layers),
            ).fetchall()
        graph_nodes = [(str(row[0]), str(row[1])) for row in rows]
    candidates = 0
    isolated = 0
    resolved = 0
    graph_keys = {(layer, node_id) for layer, node_id in graph_nodes}
    existing_orphans = {
        (str(row["layer"]), str(row["source_id"])): row
        for row in store_obj.list_orphans(limit=10000)
    }
    status_by_key = {
        key: str(row.get("status") or "") for key, row in existing_orphans.items()
    }
    resolve_actions: list[tuple[str, str]] = []
    upsert_actions: list[tuple[str, str, str, int]] = []
    for key in existing_orphans:
        if key[0] not in layers:
            continue
        if key in seen or key not in graph_keys:
            resolve_actions.append(key)
            status_by_key.pop(key, None)
            resolved += 1
    for layer, node_id in graph_nodes:
        key = (layer, node_id)
        if key in seen:
            continue
        if store_obj.has_pending_tombstone(layer, node_id):
            continue
        orphan = existing_orphans.get(key)
        if orphan is None:
            upsert_actions.append((layer, node_id, "candidate", 1))
            status_by_key[key] = "candidate"
            candidates += 1
            continue
        rounds = int(orphan.get("rounds") or 0) + 1
        if checker(layer, node_id):
            resolve_actions.append(key)
            status_by_key.pop(key, None)
            resolved += 1
            continue
        status = "isolated" if rounds >= 2 else "candidate"
        upsert_actions.append((layer, node_id, status, rounds))
        status_by_key[key] = status
        if status == "isolated":
            isolated += 1
            logger.warning(
                f"[projection] orphan isolated without tombstone: {layer}:{node_id}"
            )
        else:
            candidates += 1
    total = len(status_by_key)
    candidate_total = sum(1 for value in status_by_key.values() if value == "candidate")
    isolated_total = sum(1 for value in status_by_key.values() if value == "isolated")
    store_obj.finalize_scan(
        scan_id,
        resolve=resolve_actions,
        upsert=upsert_actions,
        orphan_candidates=candidate_total,
        isolated_orphans=isolated_total,
    )
    return {
        "candidates": candidates,
        "isolated": isolated,
        "resolved": resolved,
        "total": total,
        "candidate_total": candidate_total,
        "isolated_total": isolated_total,
    }


def _scan_busy(scan_id: str, cursor: str, holder: dict[str, Any]) -> dict[str, Any]:
    return {
        "scan_id": scan_id,
        "status": "busy",
        "truncated": True,
        "remaining": None,
        "next_cursor": cursor,
        "processed": 0,
        "total_processed": 0,
        "pages": 0,
        "layer": "",
        "orphans": _empty_orphan_report(),
        "dry_run": False,
        "error": "projection scan lease held by another worker",
        "lease_holder": {
            "owner": str(holder.get("owner") or ""),
            "scan_id": str(holder.get("scan_id") or ""),
            "until": float(holder.get("until") or 0.0),
        },
    }


def scan_pages(
    context: TenantContext | None = None,
    *,
    limit: int | None = None,
    pages: int = 5,
    page_size: int = 512,
    layers: Sequence[str] | None = None,
    primary_provider: PrimaryPageProvider | None = None,
    sync_store: SyncStore | None = None,
    db_path: str | None = None,
    point_checker: PointChecker | None = None,
    lease_s: float = SCAN_LEASE_SECONDS,
) -> dict[str, Any]:
    scope = _resolve_scope(context)
    store_obj = sync_store or SyncStore(scope)
    owner = f"scan:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    if not store_obj.acquire_scan_lease(owner, "", lease_s=lease_s):
        busy_report = _scan_busy("", "", store_obj.scan_lease_holder() or {})
        busy_report["pages_run"] = 0
        return busy_report
    effective_page = int(limit) if limit is not None else int(page_size)
    report: dict[str, Any] = {}
    cursor = ""
    pages_run = 0
    try:
        for _ in range(max(1, int(pages))):
            report = scan_primary(
                scope,
                cursor=cursor or None,
                limit=effective_page,
                layers=layers,
                primary_provider=primary_provider,
                sync_store=store_obj,
                db_path=db_path,
                point_checker=point_checker,
                owner=owner,
                lease_s=lease_s,
                hold_lease=True,
            )
            pages_run += 1
            if report.get("status") != "running":
                break
            cursor = str(report.get("next_cursor") or "")
            if not cursor:
                break
    finally:
        store_obj.release_scan_lease(owner)
    report["pages_run"] = pages_run
    return report


def scan_primary(
    context: TenantContext | None = None,
    scan_id: str | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
    *,
    limit: int | None = None,
    layers: Sequence[str] | None = None,
    primary_provider: PrimaryPageProvider | None = None,
    sync_store: SyncStore | None = None,
    db_path: str | None = None,
    dry_run: bool = False,
    point_checker: PointChecker | None = None,
    owner: str = "",
    lease_s: float = SCAN_LEASE_SECONDS,
    hold_lease: bool = False,
) -> dict[str, Any]:
    scope = _resolve_scope(context)
    if dry_run:
        return _scan_primary_locked(
            scope,
            scan_id,
            page_size,
            cursor,
            limit=limit,
            layers=layers,
            primary_provider=primary_provider,
            sync_store=sync_store,
            db_path=db_path,
            dry_run=True,
            point_checker=point_checker,
        )
    store_obj = sync_store or SyncStore(scope)
    lease_owner = owner or f"scan:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    if not store_obj.acquire_scan_lease(lease_owner, scan_id or "", lease_s=lease_s):
        return _scan_busy(
            scan_id or "", cursor or "", store_obj.scan_lease_holder() or {}
        )
    try:
        return _scan_primary_locked(
            scope,
            scan_id,
            page_size,
            cursor,
            limit=limit,
            layers=layers,
            primary_provider=primary_provider,
            sync_store=store_obj,
            db_path=db_path,
            dry_run=False,
            point_checker=point_checker,
            _lease_owner=lease_owner,
            _lease_s=lease_s,
        )
    finally:
        if not hold_lease:
            store_obj.release_scan_lease(lease_owner)


def _scan_primary_locked(
    context: TenantContext | None = None,
    scan_id: str | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
    *,
    limit: int | None = None,
    layers: Sequence[str] | None = None,
    primary_provider: PrimaryPageProvider | None = None,
    sync_store: SyncStore | None = None,
    db_path: str | None = None,
    dry_run: bool = False,
    point_checker: PointChecker | None = None,
    _lease_owner: str = "",
    _lease_s: float = SCAN_LEASE_SECONDS,
) -> dict[str, Any]:
    scope = _resolve_scope(context)
    effective_page = max(
        1,
        int(limit)
        if limit is not None and int(limit) > 0
        else int(page_size or DEFAULT_PAGE_SIZE),
    )
    requested_layers = tuple(layers) if layers else SCAN_DEFAULT_LAYERS
    if dry_run:
        return _scan_dry_run(
            scope,
            scan_id,
            effective_page,
            cursor or "",
            requested_layers,
            primary_provider,
        )
    store_obj = sync_store or SyncStore(scope)
    existing: dict[str, Any] | None = None
    if scan_id:
        existing = store_obj.get_scan(scan_id)
        if existing is None:
            existing = store_obj.create_scan(
                scan_id, layers=requested_layers, page_size=effective_page
            )
    else:
        existing = store_obj.get_active_scan()
        if existing is None:
            generated = f"scan-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
            existing = store_obj.create_scan(
                generated, layers=requested_layers, page_size=effective_page
            )
    active_id = str(existing["scan_id"])
    if _lease_owner and not store_obj.renew_scan_lease(
        _lease_owner, active_id, lease_s=_lease_s
    ):
        return _scan_busy(active_id, cursor or "", store_obj.scan_lease_holder() or {})
    if str(existing.get("status")) == "complete":
        return {
            "scan_id": active_id,
            "status": "complete",
            "truncated": False,
            "remaining": 0,
            "next_cursor": "",
            "processed": 0,
            "total_processed": int(existing.get("processed") or 0),
            "pages": int(existing.get("pages") or 0),
            "layer": "",
            "orphans": _empty_orphan_report(),
            "dry_run": False,
            "error": "",
        }
    scan_layers = tuple(existing.get("layers") or requested_layers)
    raw_cursor = (
        cursor
        if cursor is not None and cursor != ""
        else str(existing.get("cursor") or "")
    )
    layer_index, offset = _decode_cursor(raw_cursor, len(scan_layers))
    processed_total = int(existing.get("processed") or 0)
    pages_total = int(existing.get("pages") or 0)
    remaining: int | None = 0
    if layer_index >= len(scan_layers):
        final = _finish_scan(
            scope,
            store_obj,
            active_id,
            scan_layers,
            db_path,
            point_checker,
            processed_total,
            pages_total,
        )
        return final
    layer = scan_layers[layer_index]
    try:
        page = _call_page(scope, layer, offset, effective_page, primary_provider)
    except Exception as exc:  # noqa: BLE001 - scan errors stay observable
        return _scan_error(
            store_obj, active_id, raw_cursor, str(exc), processed_total, pages_total
        )
    layer_records: list[ProjectedRecord] = []
    from agent_gateway.core.scope import current_scope_filter

    item_filter = current_scope_filter()
    try:
        with store.connect(_graph_db_path(scope, db_path)) as connection:
            for item in page.items:
                if item_filter is not None and not _item_scope_visible(
                    item, item_filter
                ):
                    continue
                record = project_payload(
                    scope, layer, item, generation=next_generation()
                )
                apply_record(scope, record, connection=connection)
                layer_records.append(record)
    except Exception as exc:  # noqa: BLE001 - keep cursor on the failed page
        logger.warning(f"[projection] scan {active_id} failed on {layer}: {exc}")
        return _scan_error(
            store_obj,
            active_id,
            _encode_cursor(layer_index, offset),
            str(exc),
            processed_total,
            pages_total,
        )
    store_obj.record_scan_seen_batch(
        active_id,
        layer,
        [(record.node_id, record.digest) for record in layer_records],
    )
    processed_now = len(layer_records)
    processed_total += processed_now
    pages_total += 1
    next_offset = page.next_cursor
    if next_offset:
        next_index, next_message = layer_index, next_offset
        complete = False
    else:
        next_index, next_message = layer_index + 1, ""
        complete = next_index >= len(scan_layers)
    next_cursor = "" if complete else _encode_cursor(next_index, next_message)
    store_obj.update_scan(
        active_id,
        cursor=next_cursor,
        processed=processed_total,
        pages=pages_total,
        status="running",
    )
    if complete:
        orphan_report = _finalize_orphans(
            scope, store_obj, active_id, scan_layers, db_path, point_checker
        )
        store_obj.prune_history()
        remaining = 0
    else:
        orphan_report = _empty_orphan_report()
        remaining = page.remaining
    return {
        "scan_id": active_id,
        "status": "complete" if complete else "running",
        "truncated": not complete,
        "remaining": remaining,
        "next_cursor": next_cursor,
        "processed": processed_now,
        "total_processed": processed_total,
        "pages": pages_total,
        "layer": layer,
        "orphans": orphan_report,
        "dry_run": False,
        "error": "",
    }


def _finish_scan(
    scope: TenantContext,
    store_obj: SyncStore,
    scan_id: str,
    layers: tuple[str, ...],
    db_path: str | None,
    point_checker: PointChecker | None,
    processed: int,
    pages: int,
) -> dict[str, Any]:
    store_obj.update_scan(
        scan_id, cursor="", processed=processed, pages=pages, status="running"
    )
    orphan_report = _finalize_orphans(
        scope, store_obj, scan_id, layers, db_path, point_checker
    )
    store_obj.prune_history()
    return {
        "scan_id": scan_id,
        "status": "complete",
        "truncated": False,
        "remaining": 0,
        "next_cursor": "",
        "processed": 0,
        "total_processed": processed,
        "pages": pages,
        "layer": "",
        "orphans": orphan_report,
        "dry_run": False,
        "error": "",
    }


def _scan_error(
    store_obj: SyncStore,
    scan_id: str,
    cursor: str,
    error: str,
    processed: int,
    pages: int,
) -> dict[str, Any]:
    store_obj.update_scan(scan_id, error=error, cursor=cursor)
    return {
        "scan_id": scan_id,
        "status": "error",
        "truncated": True,
        "remaining": None,
        "next_cursor": cursor,
        "processed": 0,
        "total_processed": processed,
        "pages": pages,
        "layer": "",
        "orphans": _empty_orphan_report(),
        "dry_run": False,
        "error": error,
    }


def _scan_dry_run(
    scope: TenantContext,
    scan_id: str | None,
    page_size: int,
    cursor: str,
    layers: tuple[str, ...],
    provider: PrimaryPageProvider | None,
) -> dict[str, Any]:
    resolved_id = scan_id or f"dry-{uuid.uuid4().hex[:12]}"
    if not layers:
        return {
            "scan_id": resolved_id,
            "status": "dry_run",
            "truncated": False,
            "remaining": 0,
            "next_cursor": "",
            "processed": 0,
            "total_processed": 0,
            "pages": 0,
            "layer": "",
            "orphans": _empty_orphan_report(),
            "dry_run": True,
            "error": "",
        }
    layer_index, offset = _decode_cursor(cursor, len(layers))
    if layer_index >= len(layers):
        return {
            "scan_id": resolved_id,
            "status": "dry_run",
            "truncated": False,
            "remaining": 0,
            "next_cursor": "",
            "processed": 0,
            "total_processed": 0,
            "pages": 0,
            "layer": "",
            "orphans": _empty_orphan_report(),
            "dry_run": True,
            "error": "",
        }
    layer = layers[layer_index]
    try:
        page = _call_page(scope, layer, offset, page_size, provider)
    except Exception as exc:  # noqa: BLE001 - dry-run reports observable errors
        return {
            "scan_id": resolved_id,
            "status": "error",
            "truncated": False,
            "remaining": None,
            "next_cursor": cursor,
            "processed": 0,
            "total_processed": 0,
            "pages": 0,
            "layer": layer,
            "orphans": _empty_orphan_report(),
            "dry_run": True,
            "error": str(exc),
        }
    processed = 0
    from agent_gateway.core.scope import current_scope_filter

    item_filter = current_scope_filter()
    for item in page.items:
        if item_filter is not None and not _item_scope_visible(item, item_filter):
            continue
        try:
            project_payload(scope, layer, item, generation=0)
        except ProjectionError:
            continue
        processed += 1
    if page.next_cursor:
        next_index, next_message = layer_index, page.next_cursor
        complete = False
    else:
        next_index, next_message = layer_index + 1, ""
        complete = next_index >= len(layers)
    return {
        "scan_id": resolved_id,
        "status": "dry_run",
        "truncated": not complete,
        "remaining": 0 if complete else page.remaining,
        "next_cursor": "" if complete else _encode_cursor(next_index, next_message),
        "processed": processed,
        "total_processed": processed,
        "pages": 1,
        "layer": layer,
        "orphans": _empty_orphan_report(),
        "dry_run": True,
        "error": "",
    }


def reconcile_once(
    context: TenantContext | None = None,
    *,
    limit: int = 100,
    sync_store: SyncStore | None = None,
    payload_provider: PayloadProvider | None = None,
    db_path: str | None = None,
    point_checker: PointChecker | None = None,
) -> dict[str, Any]:
    del point_checker
    scope = _resolve_scope(context)
    store_obj = sync_store or SyncStore(scope)
    drain = drain_queue(
        scope,
        limit=limit,
        sync_store=store_obj,
        payload_provider=payload_provider,
        db_path=db_path,
    )
    tombstone_rows = store_obj.list_tombstones(status="pending", limit=10000)
    confirmed = 0
    pending = 0
    errors = 0
    for row in tombstone_rows:
        layer = str(row["layer"])
        source_id = str(row["source_id"])
        try:
            present = _primary_presence(scope, layer, source_id, payload_provider)
        except PrimaryUnavailable as exc:
            errors += 1
            logger.warning(f"[projection] tombstone check failed: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - keep each tombstone isolated
            errors += 1
            logger.warning(f"[projection] tombstone check error: {type(exc).__name__}")
            continue
        if present:
            pending += 1
            continue
        try:
            if not _delete_graph_node(
                scope, db_path, row, str(row.get("scope_id") or "")
            ):
                errors += 1
                logger.warning("[projection] tombstone graph delete rejected")
                continue
            store_obj.mark_primary_deleted(int(row["tombstone_id"]))
            store_obj.confirm_tombstone(int(row["tombstone_id"]))
            store_obj.ack_delete_jobs(
                layer,
                source_id,
                max_generation=int(row.get("generation") or 0),
            )
            confirmed += 1
        except Exception as exc:  # noqa: BLE001 - keep each tombstone isolated
            errors += 1
            logger.warning(f"[projection] tombstone apply failed: {exc}")
    queue = store_obj.queue_stats()
    remaining = int(queue["remaining"])
    quarantine_count = int(queue["quarantined"])
    return {
        "status": "ok",
        "tombstones": {
            "examined": len(tombstone_rows),
            "confirmed": confirmed,
            "pending": pending,
            "errors": errors,
        },
        "drain": drain,
        "processed": drain["processed"],
        "succeeded": drain["succeeded"],
        "failed": drain["failed"],
        "remaining": remaining,
        "truncated": remaining > 0,
        "quarantined": quarantine_count,
        "queue": queue,
        "scan_id": "",
        "next_cursor": "",
        "dry_run": False,
    }
