#!/usr/bin/env python3
"""Backfill cold-layer graph metadata.fact from Qdrant payload content."""

from __future__ import annotations

# ruff: noqa: E402 - cache isolation must run before agent_gateway imports

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from scripts._eval_env import isolate_cache

isolate_cache(__file__)

import argparse
import shutil
import tempfile
from typing import Any

from qdrant_client import QdrantClient

from agent_gateway.services.memory import backup as memory_backup
from agent_gateway.services.memory import store

PAGE_SIZE = 5000


def _copy_collection(source: str, collection: str, target: str) -> None:
    """Copy the collection sqlite so Qdrant local's lock does not block the gateway."""
    root = Path(source).expanduser()
    storage = root / "collection" / collection / "storage.sqlite"
    if not storage.is_file():
        candidates = sorted(
            (root / "collection").glob(f"{collection}_*/storage.sqlite")
        )
        if not candidates:
            raise SystemExit(f"collection storage not found: {storage}")
        storage = max(candidates, key=lambda path: path.stat().st_size)
    target_root = Path(target)
    target_shard = target_root / "collection" / collection
    target_shard.mkdir(parents=True)
    shutil.copy2(storage, target_shard / "storage.sqlite")
    meta = root / "meta.json"
    if meta.is_file():
        shutil.copy2(meta, target_root / "meta.json")


def _scroll_payloads(qdrant_path: str, collection: str) -> dict[str, str]:
    client = QdrantClient(path=qdrant_path)
    out: dict[str, str] = {}
    offset = None
    try:
        while True:
            points, offset = client.scroll(
                collection_name=collection,
                limit=1000,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                content = str((point.payload or {}).get("content") or "")
                if content.strip():
                    out[str(point.id)] = content
            if offset is None:
                break
    finally:
        client.close()
    return out


def _all_cold_nodes(db_path: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = store.list_nodes(
            layer="cold",
            limit=PAGE_SIZE,
            offset=offset,
            readonly=True,
            db_path=db_path,
        )
        nodes.extend(page)
        if len(page) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    return nodes


def _resolve_content(metadata: dict[str, Any], payloads: dict[str, str]) -> str:
    point_id = str(metadata.get("point_id") or "")
    if point_id:
        content = payloads.get(point_id)
        if content:
            return content
    legacy_ids = metadata.get("legacy_ids")
    if isinstance(legacy_ids, list):
        for legacy in legacy_ids:
            content = payloads.get(str(legacy))
            if content:
                return content
    return ""


def run(
    qdrant: str,
    collection: str,
    db_path: str,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="qdrant-cold-copy-") as copy:
        _copy_collection(qdrant, collection, copy)
        payloads = _scroll_payloads(copy, collection)
    nodes = _all_cold_nodes(db_path)
    updates: list[tuple[str, dict[str, Any]]] = []
    already_complete = 0
    missing_in_qdrant = 0
    for node in nodes:
        node_id = str(node.get("node_id") or "")
        raw_metadata = node.get("metadata")
        metadata: dict[str, Any] = (
            raw_metadata if isinstance(raw_metadata, dict) else {}
        )
        existing = str(metadata.get("fact") or "")
        if existing.strip():
            already_complete += 1
            continue
        content = _resolve_content(metadata, payloads)
        if not content:
            missing_in_qdrant += 1
            continue
        updates.append((node_id, {"fact": content}))

    summary: dict[str, Any] = {
        "collection": collection,
        "qdrant_points": len(payloads),
        "graph_cold_nodes": len(nodes),
        "already_complete": already_complete,
        "to_update": len(updates),
        "missing_in_qdrant": missing_in_qdrant,
        "apply": apply,
        "backup": None,
        "updated": 0,
    }
    if not apply or not updates:
        return summary

    path = Path(db_path)
    backup = memory_backup.backup_database(
        str(path), "bak", timeout=10.0, full_name=True
    )
    written = 0
    for start in range(0, len(updates), 500):
        written += store.batch_update_metadata(
            updates[start : start + 500], db_path=str(path)
        )
    summary["backup"] = str(backup)
    summary["updated"] = written
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qdrant", required=True, help="cold-layer Qdrant root")
    parser.add_argument("--collection", default="knowledge_base_jinazh768")
    parser.add_argument("--db", required=True, help="memory graph sqlite path")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(run(args.qdrant, args.collection, args.db, apply=args.apply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
