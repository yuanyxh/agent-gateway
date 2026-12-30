#!/usr/bin/env python3
"""One-shot repair for dangling edges, metadata provenance and conflicts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TITLE_CHARS = 120
RETIRE_STATUS = "superseded"


def connect(db_path: str, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        quoted = Path(db_path).as_posix()
        connection = sqlite3.connect(
            f"file:{quoted}?mode=ro&immutable=1", uri=True, timeout=10.0
        )
    else:
        connection = sqlite3.connect(db_path, timeout=10.0)
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def ensure_tables(connection: sqlite3.Connection) -> None:
    names = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing = {"memory_nodes", "entities", "memory_edges"} - names
    if missing:
        raise SystemExit(f"not a memory graph database: missing {sorted(missing)}")


def default_db() -> str:
    home = os.environ.get("GATEWAY_HOME")
    if not home:
        raise SystemExit("GATEWAY_HOME is not set; pass --db explicitly")
    return str(Path(home).expanduser() / "memory_graph.sqlite")


def default_projects() -> str:
    home = ""
    try:
        from agent_gateway.core.tenant import tenant_from_env

        home = tenant_from_env().root
    except Exception:  # noqa: BLE001 - standalone fallback
        home = os.environ.get("GATEWAY_HOME") or ""
    if not home:
        return ""
    return str(Path(home).expanduser() / "projects.json")


def _meta(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _meta_or_none(raw: Any) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _node_scope_map(connection: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    columns = _table_columns(connection, "memory_nodes")
    owner_expr = "owner_scope_id" if "owner_scope_id" in columns else "''"
    visibility_expr = (
        "visibility_scope_id" if "visibility_scope_id" in columns else "''"
    )
    scopes: dict[str, tuple[str, str]] = {}
    for node_id, owner, visibility, raw in connection.execute(
        f"SELECT node_id, {owner_expr}, {visibility_expr}, metadata FROM memory_nodes"
    ):
        meta = _meta(raw)
        owner_scope = str(
            owner or meta.get("owner_scope_id") or meta.get("scope_id") or ""
        )
        visibility_scope = str(
            visibility
            or meta.get("visibility_scope_id")
            or meta.get("owner_scope_id")
            or meta.get("scope_id")
            or ""
        )
        scopes[str(node_id)] = (owner_scope, visibility_scope)
    return scopes


def _edge_scope(
    scopes: dict[str, tuple[str, str]], from_id: str, to_id: str
) -> str | None:
    left = {scope for scope in scopes.get(from_id, ("", "")) if scope}
    right = {scope for scope in scopes.get(to_id, ("", "")) if scope}
    if left and right:
        common = left & right
        return sorted(common)[0] if common else None
    if left:
        return sorted(left)[0]
    if right:
        return sorted(right)[0]
    return ""


def _configured_protect_importance() -> int | None:
    from agent_gateway.core import config
    from agent_gateway.core.tenant import tenant_from_env

    return config.memory_protect_importance(tenant_from_env())


def _created_value(value: str) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _importance_value(meta: dict[str, Any]) -> int | None:
    value = meta.get("importance")
    if value is None:
        return 5
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _update_node(
    connection: sqlite3.Connection,
    node_id: str,
    *,
    metadata: dict[str, Any] | None = None,
    status: str | None = None,
) -> int:
    columns = _table_columns(connection, "memory_nodes")
    sets: list[str] = []
    params: list[Any] = []
    if metadata is not None:
        sets.append("metadata=?")
        params.append(json.dumps(metadata, ensure_ascii=False))
    if status is not None and "status" in columns:
        sets.append("status=?")
        params.append(status)
    if "updated_at" in columns:
        sets.append("updated_at=?")
        params.append(datetime.now().isoformat())
    if not sets:
        return 0
    params.append(node_id)
    cursor = connection.execute(
        f"UPDATE memory_nodes SET {', '.join(sets)} WHERE node_id=?", params
    )
    return int(cursor.rowcount)


def _derived_importance_source(meta: dict[str, Any]) -> str:
    if str(meta.get("importance_source") or "").strip() == "scored":
        return "scored"
    try:
        importance = int(meta.get("importance") or 5)
    except (TypeError, ValueError):
        importance = 5
    return "scored" if importance != 5 else "default"


def _valid_ids(connection: sqlite3.Connection) -> set[str]:
    ids = {
        str(row[0]) for row in connection.execute("SELECT node_id FROM memory_nodes")
    }
    ids.update(
        str(row[0]) for row in connection.execute("SELECT entity_id FROM entities")
    )
    return ids


def _legacy_map(connection: sqlite3.Connection) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for node_id, raw in connection.execute(
        "SELECT node_id, metadata FROM memory_nodes"
    ):
        meta = _meta(raw)
        for key in ("legacy_ids", "old_ids", "legacy_id", "point_id"):
            value = meta.get(key)
            values = value if isinstance(value, list) else [value]
            for item in values:
                if item and str(item) != str(node_id):
                    mapping[str(item)] = str(node_id)
    return mapping


def dangling_edges(
    connection: sqlite3.Connection,
) -> list[tuple[int, str, str, str, str]]:
    valid = _valid_ids(connection)
    rows = connection.execute(
        "SELECT edge_id, type, from_id, to_id, predicate FROM memory_edges"
    ).fetchall()
    return [
        (int(edge_id), str(kind), str(source), str(target), str(predicate or ""))
        for edge_id, kind, source, target, predicate in rows
        if str(source) not in valid or str(target) not in valid
    ]


def dangling_count(connection: sqlite3.Connection) -> int:
    return len(dangling_edges(connection))


def plan_edge_repairs(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    rows = dangling_edges(connection)
    legacy = _legacy_map(connection)
    valid = _valid_ids(connection)
    existing = {
        (str(a), str(b), str(kind), str(pred or ""))
        for a, b, kind, pred in connection.execute(
            "SELECT from_id, to_id, type, predicate FROM memory_edges"
        )
    }
    resolve: list[tuple[int, str, str, str]] = []
    delete: list[tuple[int, str]] = []
    scopes = _node_scope_map(connection)
    for edge_id, kind, source, target, predicate in rows:
        if kind == "supersedes":
            new_source = source if source in valid else legacy.get(source, "")
            new_target = target if target in valid else legacy.get(target, "")
            if new_source in valid and new_target in valid and new_source != new_target:
                key = (new_source, new_target, kind, predicate)
                if key in existing:
                    delete.append((edge_id, kind))
                    continue
                scope_id = _edge_scope(scopes, new_source, new_target)
                if scope_id is None:
                    delete.append((edge_id, kind))
                    continue
                existing.add(key)
                resolve.append((edge_id, new_source, new_target, scope_id))
                continue
        delete.append((edge_id, kind))
    return {
        "resolve": resolve,
        "delete": delete,
        "by_type": Counter(k for _, k in delete),
    }


def plan_missing_supersedes(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, str]]:
    columns = _table_columns(connection, "memory_nodes")
    status_expr = "status" if "status" in columns else "''"
    nodes = {
        str(node_id): str(status or "")
        for node_id, status in connection.execute(
            f"SELECT node_id, {status_expr} FROM memory_nodes"
        )
    }
    scopes = _node_scope_map(connection)
    edges = {
        (str(a), str(b))
        for a, b in connection.execute(
            "SELECT from_id, to_id FROM memory_edges WHERE type='supersedes'"
        )
    }
    additions: list[tuple[str, str, str]] = []
    for node_id, raw in connection.execute(
        "SELECT node_id, metadata FROM memory_nodes WHERE status='active'"
    ):
        meta = _meta(raw)
        for target in meta.get("supersedes") or []:
            target_id = str(target or "")
            if not target_id or target_id == str(node_id):
                continue
            if target_id not in nodes or (str(node_id), target_id) in edges:
                continue
            scope_id = _edge_scope(scopes, str(node_id), target_id)
            if scope_id is None:
                continue
            edges.add((str(node_id), target_id))
            additions.append((str(node_id), target_id, scope_id))
    return additions


def plan_disputes(
    connection: sqlite3.Connection, *, protect_importance: int | None = None
) -> dict[str, Any]:
    columns = _table_columns(connection, "memory_nodes")
    created_expr = "created_at" if "created_at" in columns else "''"
    layer_expr = "layer" if "layer" in columns else "''"
    active: dict[str, tuple[str, dict[str, Any], str]] = {}
    for node_id, created_at, raw, layer in connection.execute(
        f"SELECT node_id, {created_expr}, metadata, {layer_expr} "
        "FROM memory_nodes WHERE status='active'"
    ):
        active[str(node_id)] = (str(created_at or ""), _meta(raw), str(layer or ""))
    pairs: set[tuple[str, str]] = set()
    for source, target in connection.execute(
        "SELECT from_id, to_id FROM memory_edges WHERE type='disputes'"
    ):
        left, right = str(source), str(target)
        if left in active and right in active and left != right:
            pair = (left, right) if left < right else (right, left)
            pairs.add(pair)
    retire: dict[str, str] = {}
    cold_retire: dict[str, str] = {}
    skipped: Counter[str] = Counter()
    scopes = _node_scope_map(connection)
    for left, right in sorted(pairs):
        if _edge_scope(scopes, left, right) is None:
            skipped["cross_scope"] += 1
            continue
        left_at, left_meta, _left_layer = active[left]
        right_at, right_meta, _right_layer = active[right]
        if left_meta.get("protected") or right_meta.get("protected"):
            skipped["protected"] += 1
            continue
        if protect_importance is not None:
            high = any(
                importance is not None and importance >= protect_importance
                for importance in (
                    _importance_value(left_meta),
                    _importance_value(right_meta),
                )
            )
            if high:
                skipped["high_importance"] += 1
                continue
        if not left_at or not right_at:
            skipped["missing_created_at"] += 1
            continue
        left_ts = _created_value(left_at)
        right_ts = _created_value(right_at)
        if left_ts is None or right_ts is None:
            skipped["missing_created_at"] += 1
            continue
        if left_ts == right_ts:
            skipped["same_created_at"] += 1
            continue
        older, newer = (left, right) if left_ts < right_ts else (right, left)
        older_layer = active[older][2]
        if older_layer == "hot":
            target = retire
        elif older_layer == "cold":
            if not str(active[older][1].get("point_id") or ""):
                skipped["missing_point_id"] += 1
                continue
            target = cold_retire
        else:
            skipped["unknown_layer"] += 1
            continue
        current = target.get(older)
        current = target.get(older)
        if current is None or active[newer][0] > active[current][0]:
            target[older] = newer
    return {
        "retire": retire,
        "cold_retire": cold_retire,
        "skipped": dict(skipped),
        "pairs": len(pairs),
    }


def plan_metadata(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    missing_importance = 0
    missing_title = 0
    mismatch = 0
    cleared_disputes = 0
    entries: dict[str, list[Any]] = {}
    node_ids: set[str] = set()
    for node_id, layer, status, title_value, raw in connection.execute(
        "SELECT node_id, layer, status, title, metadata FROM memory_nodes"
    ):
        node_id = str(node_id)
        node_ids.add(node_id)
        meta = _meta_or_none(raw)
        if meta is None:
            continue
        changed = False
        patch: dict[str, Any] = {}
        if "importance_source" not in meta:
            missing_importance += 1
            derived = _derived_importance_source(meta)
            meta["importance_source"] = derived
            if str(status or "") == "active":
                patch["importance_source"] = derived
            changed = True
        elif meta.get("importance_source") == "default":
            try:
                importance = int(meta.get("importance") or 5)
            except (TypeError, ValueError):
                importance = 5
            if importance != 5:
                mismatch += 1
                meta["importance_source"] = "scored"
                if str(status or "") == "active":
                    patch["importance_source"] = "scored"
                changed = True
        if "title_truncated" not in meta:
            missing_title += 1
            content = str(meta.get("fact") or title_value or "")
            truncated = len(" ".join(content.split())) > TITLE_CHARS
            meta["title_truncated"] = truncated
            if str(status or "") == "active":
                patch["title_truncated"] = truncated
            changed = True
        if changed:
            entries[node_id] = [meta, str(layer or ""), str(status or ""), patch]
    valid_disputes: set[str] = set()
    for source, target in connection.execute(
        "SELECT from_id, to_id FROM memory_edges WHERE type='disputes'"
    ):
        left, right = str(source), str(target)
        if left in node_ids and right in node_ids:
            valid_disputes.add(left)
            valid_disputes.add(right)
    for node_id, layer, status, raw in connection.execute(
        "SELECT node_id, layer, status, metadata FROM memory_nodes "
        "WHERE status='active'"
    ):
        node_id = str(node_id)
        meta = _meta(raw)
        if not meta.get("disputed") or node_id in valid_disputes:
            continue
        if str(meta.get("disputed_by") or "") in node_ids:
            continue
        cleared_disputes += 1
        meta["disputed"] = False
        meta["disputed_by"] = ""
        meta["dispute_reason"] = ""
        meta["disputed_at"] = ""
        patch = {
            "disputed": False,
            "disputed_by": "",
            "dispute_reason": "",
            "disputed_at": "",
        }
        entry = entries.get(node_id)
        if entry is None:
            entries[node_id] = [meta, str(layer or ""), str(status or ""), patch]
        else:
            entry[0].update(
                {
                    "disputed": False,
                    "disputed_by": "",
                    "dispute_reason": "",
                    "disputed_at": "",
                }
            )
            entry[3].update(patch)
    updates = [
        (node_id, value[0], value[1], value[2], value[3])
        for node_id, value in entries.items()
    ]
    return {
        "missing_importance": missing_importance,
        "missing_title": missing_title,
        "mismatch": mismatch,
        "cleared_disputes": cleared_disputes,
        "updates": updates,
    }


def load_project_roots(projects_file: str) -> list[tuple[str, str]]:
    if not projects_file:
        return []
    path = Path(projects_file).expanduser()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    top_tenant = str(data.get("tenant_id") or "") if isinstance(data, dict) else ""
    raw = data.get("projects") if isinstance(data, dict) else data
    if isinstance(raw, dict):
        entries = [
            {**value, "project_id": key}
            for key, value in raw.items()
            if isinstance(value, dict)
        ]
    elif isinstance(raw, list):
        entries = raw
    else:
        return []
    roots: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_tenant = str(entry.get("tenant_id") or top_tenant or "")
        if top_tenant and entry_tenant and entry_tenant != top_tenant:
            continue
        raw_root = entry.get("root") or entry.get("path")
        if not raw_root:
            continue
        project_id = str(entry.get("project_id") or entry.get("id") or "").strip()
        root = os.path.realpath(str(Path(str(raw_root)).expanduser()))
        roots.append((root, project_id or Path(root).name))
    return roots


def _paths_of(source_file: str, meta: dict[str, Any]) -> list[str]:
    paths = [
        str(item)
        for item in (meta.get("source_files") or [])
        if str(item or "").strip()
    ]
    if source_file:
        paths.append(str(source_file))
    return paths


def _project_for_path(path: str, roots: list[tuple[str, str]]) -> str:
    expanded = os.path.expanduser(str(path).strip())
    if not os.path.isabs(expanded):
        return ""
    candidate = os.path.realpath(expanded)
    best = ""
    best_root = ""
    for root, name in roots:
        if candidate == root or candidate.startswith(root + os.sep):
            if len(root) > len(best_root):
                best, best_root = name, root
    return best


def plan_projects(
    connection: sqlite3.Connection, roots: list[tuple[str, str]]
) -> list[tuple[str, dict[str, Any]]]:
    if not roots:
        return []
    known = {name for _root, name in roots}
    columns = _table_columns(connection, "memory_nodes")
    source_expr = "source_file" if "source_file" in columns else "''"
    updates: list[tuple[str, dict[str, Any]]] = []
    for node_id, source_file, raw in connection.execute(
        f"SELECT node_id, {source_expr}, metadata FROM memory_nodes WHERE status='active'"
    ):
        meta = _meta(raw)
        current = str(meta.get("project") or "").strip()
        if not current or current not in known:
            continue
        paths = _paths_of(str(source_file or ""), meta)
        if not paths:
            continue
        inferred = {_project_for_path(path, roots) for path in paths}
        if "" in inferred or len(inferred) != 1:
            continue
        target = next(iter(inferred))
        if target and target != current:
            updated = dict(meta)
            updated["project"] = target
            updates.append((str(node_id), updated))
    return updates


def _cold_retire_items(
    connection: sqlite3.Connection, retire: dict[str, str]
) -> list[dict[str, Any]]:
    now = datetime.now().isoformat()
    items: list[dict[str, Any]] = []
    for older, newer in retire.items():
        row = connection.execute(
            "SELECT layer, status, metadata FROM memory_nodes WHERE node_id=?",
            (older,),
        ).fetchone()
        if row is None or str(row[0] or "") != "cold" or str(row[1] or "") != "active":
            continue
        meta = _meta(row[2])
        point_id = str(meta.get("point_id") or "")
        if not point_id:
            continue
        items.append(
            {
                "layer": "cold",
                "point_id": point_id,
                "payload": {
                    "status": RETIRE_STATUS,
                    "superseded_by": newer,
                    "superseded_at": now,
                },
            }
        )
    return items


def _payload_items(
    connection: sqlite3.Connection,
    metadata_plan: dict[str, Any],
    project_plan: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    layers = {
        str(row[0]): (str(row[1] or ""), str(row[2] or ""), _meta(row[3]))
        for row in connection.execute(
            "SELECT node_id, layer, status, metadata FROM memory_nodes"
        )
    }
    items: dict[str, dict[str, Any]] = {}
    project_by_id = dict(project_plan)
    for node_id, meta, _layer, status, patch in metadata_plan["updates"]:
        if status != "active":
            continue
        layer, _status, raw_meta = layers.get(node_id, ("", "", {}))
        if layer not in ("hot", "cold"):
            continue
        if layer == "cold" and not str(raw_meta.get("point_id") or ""):
            continue
        point_id = str(raw_meta.get("point_id") or node_id)
        item = items.setdefault(
            node_id,
            {"layer": layer, "point_id": point_id, "payload": {}},
        )
        for key in (
            "importance_source",
            "title_truncated",
            "disputed",
            "disputed_by",
            "dispute_reason",
            "disputed_at",
        ):
            if key in patch and raw_meta.get(key) != patch[key]:
                item["payload"][key] = patch[key]
    for node_id, updated in project_by_id.items():
        layer, _status, raw_meta = layers.get(node_id, ("", "", {}))
        if layer not in ("hot", "cold"):
            continue
        if layer == "cold" and not str(raw_meta.get("point_id") or ""):
            continue
        point_id = str(raw_meta.get("point_id") or node_id)
        item = items.setdefault(
            node_id,
            {"layer": layer, "point_id": point_id, "payload": {}},
        )
        if raw_meta.get("project") != updated.get("project"):
            item["payload"]["project"] = updated["project"]
    return [item for item in items.values() if item["payload"]]


async def _worker_call(
    socket_path: str, db_path: str, method: str, params: dict[str, Any]
) -> Any:
    from agent_gateway.core.tenant import tenant_from_env
    from agent_gateway.services.ipc.client import IpcClient

    context = tenant_from_env()
    expected = (Path(context.root) / "memory_graph.sqlite").resolve()
    if Path(db_path).resolve() != expected:
        raise RuntimeError(
            f"--db {Path(db_path).resolve()} does not match worker tenant graph "
            f"{expected}; refusing to sync external state"
        )
    client = IpcClient(socket_path=socket_path, default_timeout_s=120.0)
    try:
        return await client.call(method, params, context)
    finally:
        await client.close()


def _merge_payload_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        key = (str(item.get("layer") or ""), str(item.get("point_id") or ""))
        current = merged.setdefault(
            key,
            {"layer": key[0], "point_id": key[1], "payload": {}},
        )
        current["payload"].update(item.get("payload") or {})
    return [item for item in merged.values() if item["payload"]]


def apply_payload_patches(
    socket_path: str,
    db_path: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    if not items:
        return {"updated": 0, "failed": []}
    updated = 0
    failed: list[Any] = []
    for start in range(0, len(items), 25):
        chunk = items[start : start + 25]
        result = asyncio.run(
            _worker_call(
                socket_path,
                db_path,
                "maintenance.patch_memory_payload",
                {"items": chunk},
            )
        )
        if not isinstance(result, dict) or result.get("error"):
            return {
                "updated": updated,
                "failed": failed,
                "error": str(
                    result.get("error") if isinstance(result, dict) else result
                ),
            }
        updated += int(result.get("updated") or 0)
        failed.extend(result.get("failed") or [])
    return {"updated": updated, "failed": failed}


def apply_worker_retire(
    socket_path: str,
    db_path: str,
    retire: dict[str, str],
) -> dict[str, Any]:
    grouped: dict[str, list[str]] = {}
    for older, newer in retire.items():
        grouped.setdefault(newer, []).append(older)
    retired: list[str] = []
    failed: list[dict[str, Any]] = []
    for newer, older_ids in grouped.items():
        result = asyncio.run(
            _worker_call(
                socket_path,
                db_path,
                "rest.memories.status",
                {
                    "body": {
                        "memory_ids": older_ids,
                        "status": RETIRE_STATUS,
                        "superseded_by": newer,
                    }
                },
            )
        )
        body = result.get("body") if isinstance(result, dict) else {}
        body = body if isinstance(body, dict) else {}
        if not isinstance(result, dict) or int(result.get("status_code") or 0) != 200:
            failed.append({"superseded_by": newer, "result": result})
            continue
        updated = int(body.get("updated") or 0)
        retired.extend(older_ids[:updated])
        if body.get("failed"):
            failed.append({"superseded_by": newer, "body": body})
    return {"retired": retired, "failed": failed}


def apply_retire_local(connection: sqlite3.Connection, retire: dict[str, str]) -> int:
    now = datetime.now().isoformat()
    count = 0
    scopes = _node_scope_map(connection)
    for older, newer in retire.items():
        row = connection.execute(
            "SELECT metadata FROM memory_nodes WHERE node_id=? AND status='active'",
            (older,),
        ).fetchone()
        if row is None:
            continue
        meta = _meta(row[0])
        meta["status"] = RETIRE_STATUS
        meta["superseded_by"] = newer
        meta["superseded_at"] = now
        cursor_count = _update_node(
            connection, older, metadata=meta, status=RETIRE_STATUS
        )
        scope_id = _edge_scope(scopes, newer, older)
        if scope_id is not None:
            connection.execute(
                "INSERT OR IGNORE INTO memory_edges "
                "(from_id, to_id, type, predicate, created_at, scope_id) "
                "VALUES (?, ?, 'supersedes', '', ?, ?)",
                (newer, older, now, scope_id),
            )
        count += cursor_count
    return count


def apply_edge_plan(
    connection: sqlite3.Connection, plan: dict[str, Any]
) -> tuple[int, Counter[str]]:
    resolved = 0
    for edge_id, new_source, new_target, scope_id in plan["resolve"]:
        connection.execute(
            "UPDATE memory_edges SET from_id=?, to_id=?, scope_id=? WHERE edge_id=?",
            (new_source, new_target, scope_id, edge_id),
        )
        resolved += 1
    deleted: Counter[str] = Counter()
    for edge_id, kind in plan["delete"]:
        connection.execute("DELETE FROM memory_edges WHERE edge_id=?", (edge_id,))
        deleted[kind] += 1
    return resolved, deleted


def apply_missing_supersedes(
    connection: sqlite3.Connection, additions: list[tuple[str, str, str]]
) -> int:
    now = datetime.now().isoformat()
    for source, target, scope_id in additions:
        connection.execute(
            "INSERT OR IGNORE INTO memory_edges "
            "(from_id, to_id, type, predicate, created_at, scope_id) "
            "VALUES (?, ?, 'supersedes', '', ?, ?)",
            (source, target, now, scope_id),
        )
    return len(additions)


def apply_metadata_updates(
    connection: sqlite3.Connection,
    updates: list[tuple[str, dict[str, Any], str, str, dict[str, Any]]],
) -> int:
    for node_id, meta, _layer, _status, _patch in updates:
        _update_node(connection, node_id, metadata=meta)
    return len(updates)


def backup_path(db_path: Path, trash_dir: Path) -> Path:
    trash_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = trash_dir / f"{db_path.stem}-{stamp}.sqlite"
    suffix = 1
    while target.exists():
        target = trash_dir / f"{db_path.stem}-{stamp}-{suffix}.sqlite"
        suffix += 1
    return target


def _preview(
    connection: sqlite3.Connection,
    edge_plan: dict[str, Any],
    missing_supersedes: list[tuple[str, str, str]],
    disputes: dict[str, Any],
    projects: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    missing_import = 0
    mismatch = 0
    for _node_id, _layer, _status, _title, raw in connection.execute(
        "SELECT node_id, layer, status, title, metadata FROM memory_nodes"
    ):
        meta = _meta_or_none(raw)
        if meta is None:
            continue
        if "importance_source" not in meta:
            missing_import += 1
        elif meta.get("importance_source") == "default":
            try:
                importance = int(meta.get("importance") or 5)
            except (TypeError, ValueError):
                importance = 5
            if importance != 5:
                mismatch += 1
    rows = dangling_edges(connection)
    by_type = Counter(row[1] for row in rows)
    meta_plan = plan_metadata(connection)
    return {
        "dangling_edges": len(edge_plan["resolve"]) + len(edge_plan["delete"]),
        "dangling_by_type": dict(by_type),
        "resolvable_supersedes": len(edge_plan["resolve"]),
        "deletable_edges": len(edge_plan["delete"]),
        "supersedes_edges_to_restore": len(missing_supersedes),
        "dispute_pairs": disputes["pairs"],
        "dispute_retire": len(disputes["retire"]) + len(disputes["cold_retire"]),
        "dispute_retire_hot": len(disputes["retire"]),
        "dispute_retire_cold": len(disputes["cold_retire"]),
        "dispute_skipped": disputes["skipped"],
        "metadata_importance_missing": missing_import,
        "importance_source_mismatch": mismatch,
        "disputed_flags_to_clear": meta_plan["cleared_disputes"],
        "project_updates": len(projects),
    }


def run(
    db_path: Path,
    *,
    apply: bool,
    trash_dir: Path,
    worker_socket: str = "",
    projects_file: str = "",
    skip_metadata: bool = False,
) -> dict[str, Any]:
    connection = connect(str(db_path))
    try:
        ensure_tables(connection)
        db_path = Path(db_path).resolve()
        edge_plan = plan_edge_repairs(connection)
        missing_supersedes = plan_missing_supersedes(connection)
        disputes = plan_disputes(
            connection, protect_importance=_configured_protect_importance()
        )
        metadata_plan = plan_metadata(connection)
        roots = load_project_roots(projects_file)
        project_plan = plan_projects(connection, roots)
        report: dict[str, Any] = {
            "db": str(db_path),
            "apply": apply,
            **_preview(
                connection,
                edge_plan,
                missing_supersedes,
                disputes,
                project_plan,
            ),
            "metadata_title_missing": metadata_plan["missing_title"],
        }
        if not apply:
            return report
        if disputes["retire"] and not worker_socket:
            report["error"] = "hot dispute retirement requires --worker-socket"
            return report
        cold_plan = (
            disputes["cold_retire"] if worker_socket and not skip_metadata else {}
        )
        cold_items = _cold_retire_items(connection, cold_plan)
        payload_items: list[dict[str, Any]] = list(cold_items)
        if not skip_metadata:
            payload_items.extend(
                _payload_items(connection, metadata_plan, project_plan)
            )
            if payload_items and not worker_socket:
                report["error"] = (
                    "payload sync requires --worker-socket or --skip-metadata"
                )
                return report
        backup = backup_path(db_path, trash_dir)
        connection.execute("VACUUM INTO ?", (str(backup),))
        report["backup"] = str(backup)
        if payload_items and worker_socket:
            try:
                patched = apply_payload_patches(
                    worker_socket, str(db_path), _merge_payload_items(payload_items)
                )
            except Exception as exc:  # noqa: BLE001 - report IPC failure
                report["error"] = (
                    f"payload sync failed: {exc}; graph changes not applied"
                )
                report["dangling_after"] = dangling_count(connection)
                return report
            report["payload_sync"] = patched
            if patched.get("error") or patched.get("failed"):
                report["error"] = (
                    "payload sync partially failed "
                    f"(updated={patched.get('updated', 0)}); "
                    "external payloads may have changed; graph changes not applied"
                )
                report["partial_state"] = True
                report["dangling_after"] = dangling_count(connection)
                return report
        if disputes["retire"]:
            try:
                retired = apply_worker_retire(
                    worker_socket, str(db_path), disputes["retire"]
                )
            except Exception as exc:  # noqa: BLE001 - report IPC failure
                report["error"] = (
                    f"dispute retirement failed after payload sync: {exc}; "
                    "cold payloads were patched; graph changes not applied"
                )
                report["partial_state"] = bool(payload_items)
                return report
            report["retired_disputes"] = len(retired["retired"])
            report["retire_failed"] = retired["failed"]
            if retired["failed"]:
                report["error"] = (
                    "dispute retirement partially failed after payload sync; "
                    "cold payloads were patched; graph changes not applied"
                )
                report["partial_state"] = True
                return report
        pending_cold = len(disputes["cold_retire"]) - len(cold_plan)
        if pending_cold > 0:
            report["cold_disputes_pending"] = pending_cold
        if not skip_metadata:
            metadata_plan = plan_metadata(connection)
            project_plan = plan_projects(connection, roots)
        connection.execute("BEGIN IMMEDIATE")
        resolved, deleted = apply_edge_plan(connection, edge_plan)
        restored = apply_missing_supersedes(connection, missing_supersedes)
        meta_count = 0
        if skip_metadata:
            for node_id, _meta_value, _layer, _status, _patch in metadata_plan[
                "updates"
            ]:
                row = connection.execute(
                    "SELECT title, metadata FROM memory_nodes WHERE node_id=?",
                    (node_id,),
                ).fetchone()
                if row is None:
                    continue
                current = _meta(row[1])
                if "title_truncated" in current:
                    continue
                content = str(current.get("fact") or row[0] or "")
                current["title_truncated"] = (
                    len(" ".join(content.split())) > TITLE_CHARS
                )
                _update_node(connection, node_id, metadata=current)
                meta_count += 1
        else:
            meta_count = apply_metadata_updates(connection, metadata_plan["updates"])
            for node_id, updated in project_plan:
                row = connection.execute(
                    "SELECT metadata FROM memory_nodes WHERE node_id=?", (node_id,)
                ).fetchone()
                if row is None:
                    continue
                current = _meta(row[0])
                current["project"] = updated["project"]
                _update_node(connection, node_id, metadata=current)
        if cold_plan:
            report["retired_disputes_cold"] = apply_retire_local(connection, cold_plan)
        connection.commit()
        report.update(
            {
                "resolved_edges": resolved,
                "deleted_edges": sum(deleted.values()),
                "deleted_edges_by_type": dict(deleted),
                "restored_supersedes_edges": restored,
                "backfilled_importance_source": (
                    0 if skip_metadata else metadata_plan["missing_importance"]
                ),
                "backfilled_importance_source_mismatch": (
                    0 if skip_metadata else metadata_plan["mismatch"]
                ),
                "backfilled_title_truncated": metadata_plan["missing_title"],
                "updated_metadata_nodes": meta_count,
                "cleared_disputed_flags": (
                    0 if skip_metadata else metadata_plan["cleared_disputes"]
                ),
                "updated_projects": 0 if skip_metadata else len(project_plan),
                "dangling_after": dangling_count(connection),
            }
        )
        if skip_metadata:
            report["metadata_skipped"] = True
            report["skipped_importance_source_mismatch"] = metadata_plan["mismatch"]
            report["skipped_disputed_flags"] = metadata_plan["cleared_disputes"]
            report["skipped_project_updates"] = len(project_plan)
        return report
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=None)
    parser.add_argument("--trash-dir", default=None)
    parser.add_argument("--projects-file", default=None)
    parser.add_argument("--worker-socket", default="")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-metadata", action="store_true")
    from agent_gateway.core.platform import trash_dir as _platform_trash_dir

    args = parser.parse_args()
    report = run(
        Path(args.db or default_db()).expanduser(),
        apply=args.apply and not args.dry_run,
        trash_dir=Path(args.trash_dir).expanduser()
        if args.trash_dir
        else _platform_trash_dir(),
        worker_socket=args.worker_socket,
        projects_file=(
            args.projects_file if args.projects_file is not None else default_projects()
        ),
        skip_metadata=args.skip_metadata,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
