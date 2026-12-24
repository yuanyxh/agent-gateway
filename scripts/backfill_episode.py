#!/usr/bin/env python3
"""Backfill episode_id over historical hot-layer memories.

Replays the live write path in created_at order: top-1 cosine at or above the
dedupe threshold means the fact would not have been stored twice, a score at or
above the inherit threshold joins the target group while it still has room, and
anything else opens a new group. Keys are written with set_payload, which keeps
the payload flat exactly like mem0's own writes.

Qdrant local mode takes an exclusive file lock, so run this against a copy and
swap the directory while the MCP server is stopped.

Usage:
    python scripts/backfill_episode.py --path <mem0 dir> --dry-run
    python scripts/backfill_episode.py --path <mem0 dir> --manifest out.json
    python scripts/backfill_episode.py --path <mem0 dir> --revert out.json
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

import numpy as np
from numpy.typing import NDArray
from qdrant_client import QdrantClient
from qdrant_client.http import models

from agent_gateway.core.settings import MemoryTuning
from agent_gateway.core.tenant import TenantContext

COLLECTION = "mem0"
BATCH_SIZE = 200


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", required=True, help="Qdrant mem0 directory")
    parser.add_argument("--threshold", type=float, default=None)
    parser.add_argument("--cap", type=int, default=None)
    parser.add_argument("--manifest", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--revert", metavar="MANIFEST")
    args = parser.parse_args()
    tuning = MemoryTuning.from_config(TenantContext.default_local())
    if args.threshold is None:
        args.threshold = tuning.episode_inherit_similarity
    if args.cap is None:
        args.cap = tuning.episode_max_group_size
    args.dedupe_similarity = tuning.dedupe_exact_similarity
    if not args.revert and not args.manifest:
        parser.error("--manifest is required unless --revert is used")
    return args


def dense(raw: Any) -> Any:
    if isinstance(raw, dict):
        raw = raw.get("") or raw.get("dense")
    return raw


def load_points(client: QdrantClient) -> list[models.Record]:
    points: list[models.Record] = []
    offset = None
    while True:
        batch, offset = client.scroll(
            COLLECTION,
            limit=1000,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        points.extend(batch)
        if offset is None:
            return points


def is_active(payload: dict[str, Any]) -> bool:
    return (payload.get("status") or "active") == "active" and not payload.get(
        "archived"
    )


def build_records(points: list[models.Record]) -> list[dict[str, Any]]:
    """Active points without a group key, oldest first; already-keyed rows are skipped."""
    records: list[dict[str, Any]] = []
    for point in points:
        payload = point.payload or {}
        if not is_active(payload) or (payload.get("episode_id") or "").strip():
            continue
        vector = dense(point.vector)
        if not vector:
            continue
        array = np.asarray(vector, dtype=np.float32)
        norm = np.linalg.norm(array)
        if norm == 0:
            continue
        records.append(
            {
                "id": point.id,
                "vec": array / norm,
                "created": payload.get("created_at", ""),
            }
        )
    records.sort(key=lambda r: r["created"])
    return records


def assign_groups(
    records: list[dict[str, Any]],
    threshold: float,
    cap: int,
    dedupe_similarity: float | None = None,
) -> tuple[NDArray[np.int_], NDArray[np.bool_], Counter[int]]:
    """Replay the write path. Duplicate rows share a group but do not fill the cap."""
    if dedupe_similarity is None:
        dedupe_similarity = MemoryTuning.from_config(
            TenantContext.default_local()
        ).dedupe_exact_similarity
    n = len(records)
    vecs = np.stack([r["vec"] for r in records]) if n else np.zeros((0, 1))
    group = np.full(n, -1, dtype=int)
    counted = np.zeros(n, dtype=bool)
    sizes: Counter[int] = Counter()
    next_id = 0
    for i in range(n):
        if i == 0:
            group[i], sizes[next_id], counted[i] = next_id, 1, True
            next_id += 1
            continue
        sims = vecs[:i] @ vecs[i]
        sims[~counted[:i]] = -9.0
        k = min(3, i)
        idx = np.argpartition(-sims, k - 1)[:k]
        idx = idx[np.argsort(-sims[idx])]
        best, score = int(idx[0]), float(sims[idx[0]])
        target = int(group[best])
        if score >= dedupe_similarity:
            group[i] = target
        elif score >= threshold and sizes[target] < cap:
            group[i], counted[i] = target, True
            sizes[target] += 1
        else:
            group[i], sizes[next_id], counted[i] = next_id, 1, True
            next_id += 1
    return group, counted, sizes


def group_name(first_created: str, seq: int) -> str:
    day = (first_created or "").replace("-", "")[:8]
    if not day:
        day = datetime.now().strftime("%Y%m%d")
    return f"ep_{day}_{seq:04d}"


def write_groups(
    client: QdrantClient,
    records: list[dict[str, Any]],
    group: NDArray[np.int_],
    dry_run: bool,
    manifest_path: str,
) -> dict[str, str]:
    by_group: defaultdict[int, list[int]] = defaultdict(list)
    for i in range(len(records)):
        by_group[int(group[i])].append(i)

    manifest: dict[str, str] = {}
    for gid, idxs in by_group.items():
        first = min(records[i]["created"] for i in idxs)
        name = group_name(first, gid)
        ids = [records[i]["id"] for i in idxs]
        for i in idxs:
            manifest[str(records[i]["id"])] = name
        if dry_run:
            continue
        for start in range(0, len(ids), BATCH_SIZE):
            client.set_payload(
                COLLECTION,
                payload={"episode_id": name},
                points=ids[start : start + BATCH_SIZE],
            )
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    return manifest


def revert(client: QdrantClient, manifest_path: str, dry_run: bool) -> int:
    with open(manifest_path, encoding="utf-8") as handle:
        ids = list(json.load(handle))
    if not dry_run:
        for start in range(0, len(ids), BATCH_SIZE):
            client.set_payload(
                COLLECTION,
                payload={"episode_id": ""},
                points=ids[start : start + BATCH_SIZE],
            )
    return len(ids)


def summarize(
    records: list[dict[str, Any]],
    counted: NDArray[np.bool_],
    sizes: Counter[int],
) -> dict[str, Any]:
    counts = np.array(list(sizes.values())) if sizes else np.array([0])
    return {
        "backfilled": len(records),
        "counted": int(counted.sum()),
        "groups": int(len(counts)),
        "single_ratio": round(float((counts == 1).mean()), 3),
        "max_size": int(counts.max()),
        "groups_ge_10": int((counts >= 10).sum()),
    }


def main() -> int:
    args = parse_args()
    client = QdrantClient(path=args.path)
    try:
        if args.revert:
            total = revert(client, args.revert, args.dry_run)
            print(json.dumps({"reverted": total, "dry_run": args.dry_run}))
            return 0
        records = build_records(load_points(client))
        group, counted, sizes = assign_groups(
            records,
            args.threshold,
            args.cap,
            dedupe_similarity=args.dedupe_similarity,
        )
        write_groups(client, records, group, args.dry_run, args.manifest)
        stats = summarize(records, counted, sizes)
        stats.update({"dry_run": args.dry_run, "manifest": args.manifest})
        print(json.dumps(stats, ensure_ascii=False))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
