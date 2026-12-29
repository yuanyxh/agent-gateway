"""Backfill scope identity on legacy cold-layer points."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import personal_scope_id
from agent_gateway.services.memory import store

logger = setup_logging("server")

PAGE_SIZE = 256


@dataclass(frozen=True)
class ColdPointPlan:
    old_id: str
    new_id: str
    payload: dict[str, Any]
    changed: bool
    skipped: bool = False


def _combined_scope(payload: dict[str, Any]) -> str:
    nested = payload.get("metadata")
    meta = nested if isinstance(nested, dict) else {}
    return str(
        payload.get("scope_id")
        or payload.get("owner_scope_id")
        or meta.get("scope_id")
        or meta.get("owner_scope_id")
        or ""
    )


def _point_owner_user(payload: dict[str, Any], default_user_id: str) -> str:
    nested = payload.get("metadata")
    meta = nested if isinstance(nested, dict) else {}
    return str(
        payload.get("user_id")
        or payload.get("owner_user_id")
        or meta.get("user_id")
        or meta.get("owner_user_id")
        or default_user_id
    )


def _remember_legacy_ids(meta: dict[str, Any], identifiers: list[str]) -> None:
    """Keep ids previously exposed to callers and traces resolvable."""
    existing: list[str] = []
    raw = meta.get("legacy_ids")
    if isinstance(raw, list):
        existing = [str(item) for item in raw if str(item or "")]
    elif isinstance(raw, str) and raw:
        existing = [raw]
    legacy_id = str(meta.get("legacy_id") or "")
    if legacy_id:
        existing.append(legacy_id)
    changed = False
    for value in identifiers:
        text = str(value or "")
        if text and text not in existing:
            existing.append(text)
            changed = True
    if changed or existing:
        meta["legacy_ids"] = sorted(dict.fromkeys(existing))


def _with_scope(
    payload: dict[str, Any], scope_id: str, user_id: str, tenant_id: str
) -> dict[str, Any]:
    updated = dict(payload)
    scope = _combined_scope(updated) or scope_id
    updated["tenant_id"] = str(updated.get("tenant_id") or tenant_id)
    updated["scope_id"] = scope
    updated["owner_scope_id"] = str(
        updated.get("owner_scope_id") or updated.get("scope_id") or scope
    )
    updated["visibility_scope_id"] = str(
        updated.get("visibility_scope_id") or updated.get("owner_scope_id") or scope
    )
    updated["owner_user_id"] = str(
        updated.get("owner_user_id") or updated.get("user_id") or user_id
    )
    nested = updated.get("metadata")
    nested_protected = False
    if isinstance(nested, dict):
        meta = dict(nested)
        meta["scope_id"] = scope
        meta["owner_scope_id"] = str(updated["owner_scope_id"])
        meta["visibility_scope_id"] = str(updated["visibility_scope_id"])
        nested_protected = bool(meta.get("protected"))
        updated["metadata"] = meta
    updated["protected"] = bool(updated.get("protected") or nested_protected)
    return updated


def plan_point(point: Any, *, tenant_id: str, default_user_id: str) -> ColdPointPlan:
    old_id = str(getattr(point, "id", ""))
    payload = dict(getattr(point, "payload", None) or {})
    combined = _combined_scope(payload)
    if combined:
        user_id = _point_owner_user(payload, default_user_id)
        updated = _with_scope(payload, combined, user_id, tenant_id)
        return ColdPointPlan(old_id, old_id, updated, updated != payload)
    explicit_user = _point_owner_user(payload, "")
    user_id = explicit_user or default_user_id
    if not user_id:
        return ColdPointPlan(old_id, old_id, payload, False, skipped=True)
    scope_id = personal_scope_id(tenant_id, user_id)
    updated = _with_scope(payload, scope_id, user_id, tenant_id)
    source_file = str(updated.get("source_file") or "")
    content = str(updated.get("content") or "")
    new_id = (
        store.cold_point_id(scope_id, source_file, content)
        if source_file and content
        else old_id
    )
    if new_id != old_id:
        nested = updated.get("metadata")
        if not isinstance(nested, dict):
            nested = {}
            updated["metadata"] = nested
        _remember_legacy_ids(nested, [old_id])
    return ColdPointPlan(old_id, new_id, updated, True)


def _log(event: Event, **fields: object) -> None:
    from agent_gateway.core.conventions import format_utc_timestamp

    payload: dict[str, object] = {
        "ts": format_utc_timestamp(),
        "msg": str(event),
        "event": str(event),
    }
    payload.update(fields)
    logger.info(json.dumps(payload, ensure_ascii=False))


def migrate_collection(
    client: Any,
    collection: str,
    *,
    tenant_id: str,
    default_user_id: str,
    apply: bool = False,
    limit: int = 0,
    cursor: Any = None,
    db_path: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    scanned = changed = moved = skipped = 0
    mapping: dict[str, str] = {}
    scope_map: dict[str, str] = {}
    payload_map: dict[str, dict[str, Any]] = {}
    pending_plans: list[tuple[ColdPointPlan, Any]] = []
    offset = _parse_cursor(cursor)
    next_cursor: str | None = None
    while True:
        page = PAGE_SIZE if not limit else min(PAGE_SIZE, max(1, limit - scanned))
        points, offset = client.scroll(
            collection_name=collection,
            limit=page,
            offset=offset,
            with_payload=True,
            with_vectors=apply,
        )
        if not points:
            break
        for point in points:
            raw_payload = dict(getattr(point, "payload", None) or {})
            point_tenant = str(raw_payload.get("tenant_id") or "")
            if point_tenant and point_tenant != tenant_id:
                continue
            plan = plan_point(
                point, tenant_id=tenant_id, default_user_id=default_user_id
            )
            scanned += 1
            if plan.skipped:
                skipped += 1
                continue
            if plan.changed:
                changed += 1
                scope_map[plan.old_id] = str(plan.payload.get("scope_id") or "")
                payload_map[plan.old_id] = plan.payload
                if apply:
                    pending_plans.append((plan, point))
        if progress is not None:
            progress(scanned, changed)
        if limit and scanned >= limit:
            next_cursor = _format_cursor(offset)
            break
        if offset is None:
            break
    if apply and pending_plans:
        new_points: list[Any] = []
        delete_ids: list[Any] = []
        for plan, source in pending_plans:
            vector = getattr(source, "vector", None)
            new_points.append(_point_struct(plan.new_id, vector, plan.payload))
            if plan.new_id != plan.old_id:
                delete_ids.append(plan.old_id)
                moved += 1
            mapping[plan.old_id] = plan.new_id
        if new_points:
            client.upsert(collection_name=collection, points=new_points)
        if delete_ids:
            client.delete(collection_name=collection, points_selector=delete_ids)
        _log(
            Event.LEGACY_SCOPE_BACKFILL,
            tenant_id=tenant_id,
            scope_id=next(iter(scope_map.values()), ""),
            updated=len(pending_plans),
        )
    if apply and db_path and mapping:
        _rewrite_graph(
            mapping,
            scope_map,
            tenant_id,
            default_user_id,
            db_path,
            payload_map=payload_map,
        )
    if apply:
        _log(
            Event.SCOPE_REBUILD,
            tenant_id=tenant_id,
            scope_id=personal_scope_id(tenant_id, default_user_id),
        )
    return {
        "scanned": scanned,
        "changed": changed,
        "moved": moved,
        "skipped": skipped,
        "mapping": mapping,
        "next_cursor": next_cursor,
        "done": next_cursor is None,
    }


def _parse_cursor(cursor: Any) -> Any:
    if cursor is None or cursor == "":
        return None
    if isinstance(cursor, int):
        return cursor
    text = str(cursor).strip()
    return int(text) if text.lstrip("-").isdigit() else text


def _format_cursor(offset: Any) -> str | None:
    if offset is None:
        return None
    return str(offset)


def _point_struct(point_id: str, vector: Any, payload: dict[str, Any]) -> Any:
    from qdrant_client.models import PointStruct

    return PointStruct(id=point_id, vector=vector, payload=payload)


def _rewrite_graph(
    mapping: dict[str, str],
    scope_map: dict[str, str],
    tenant_id: str,
    default_user_id: str,
    db_path: str,
    payload_map: dict[str, dict[str, Any]] | None = None,
) -> int:
    updated = 0
    with store.connect(db_path) as connection:
        for old_point, new_point in mapping.items():
            row = connection.execute(
                "SELECT node_id, metadata, source_file, content_hash, "
                "owner_scope_id FROM memory_nodes WHERE json_valid(metadata) AND "
                "(json_extract(metadata, '$.point_id')=? "
                "OR json_extract(metadata, '$.legacy_id')=?) LIMIT 1",
                (old_point, old_point),
            ).fetchone()
            if row is None:
                continue
            old_node = str(row[0])
            try:
                raw_meta = json.loads(str(row[1] or "{}") or "{}")
            except (TypeError, ValueError):
                raw_meta = {}
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            old_scope = str(row[4] or "") or _combined_scope(meta)
            scope = scope_map.get(old_point) or _combined_scope(meta)
            if not scope:
                user = _point_owner_user(meta, default_user_id)
                scope = personal_scope_id(tenant_id, user)
            meta["point_id"] = new_point
            meta["scope_id"] = scope
            payload = (payload_map or {}).get(old_point)
            owner_scope = scope
            visibility_scope = scope
            if payload is not None:
                owner_scope = str(
                    payload.get("owner_scope_id") or payload.get("scope_id") or scope
                )
                visibility_scope = str(
                    payload.get("visibility_scope_id") or owner_scope
                )
                meta["protected"] = bool(payload.get("protected"))
            else:
                owner_scope = str(meta.get("owner_scope_id") or scope)
                visibility_scope = str(meta.get("visibility_scope_id") or owner_scope)
            meta["owner_scope_id"] = owner_scope
            meta["visibility_scope_id"] = visibility_scope
            source_file = str(row[2] or meta.get("source_file") or "")
            content_hash = str(row[3] or "") or store.content_hash(
                str(meta.get("fact") or meta.get("content") or "")
            )
            new_node = old_node
            if old_node.startswith("cold:") and source_file and content_hash:
                new_node = store.cold_node_id(source_file, content_hash, scope)
            conflict = (
                new_node != old_node
                and connection.execute(
                    "SELECT 1 FROM memory_nodes WHERE node_id=?", (new_node,)
                ).fetchone()
                is not None
            )
            if conflict:
                new_node = old_node
            if new_point != old_point or new_node != old_node:
                _remember_legacy_ids(
                    meta,
                    [
                        old_point if new_point != old_point else "",
                        old_node if new_node != old_node else "",
                    ],
                )
            connection.execute(
                "UPDATE memory_nodes SET node_id=?, metadata=?, owner_scope_id=?, "
                "visibility_scope_id=?, source_file=? WHERE node_id=?",
                (
                    new_node,
                    json.dumps(meta, ensure_ascii=False, sort_keys=True),
                    owner_scope,
                    visibility_scope,
                    source_file,
                    old_node,
                ),
            )
            if new_node != old_node:
                for table, column in (
                    ("memory_edges", "from_id"),
                    ("memory_edges", "to_id"),
                    ("entity_mentions", "memory_id"),
                    ("neuron_members", "memory_id"),
                    ("memory_activation", "node_id"),
                ):
                    connection.execute(
                        f"UPDATE {table} SET {column}=? WHERE {column}=?",
                        (new_node, old_node),
                    )
            connection.execute(
                "UPDATE memory_edges SET scope_id=? WHERE (from_id=? OR to_id=?) "
                "AND COALESCE(cross_scope, 0)=0 AND (scope_id='' OR scope_id=?)",
                (scope, new_node, new_node, old_scope),
            )
            updated += 1
        connection.commit()
    return updated
