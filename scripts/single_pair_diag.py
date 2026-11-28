#!/usr/bin/env python3
"""Classify where a single group's nearest neighbours get dropped; read-only."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections import Counter
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--qdrant", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()

    os.environ["QDRANT_PATH"] = str(Path(args.qdrant).resolve())
    from qdrant_client import models

    from agent_gateway.services.memory import group_governance as gov
    from agent_gateway.services.mcp import server_memory

    if not asyncio.run(server_memory.ensure_hot_memory()):
        raise SystemExit("hot layer unavailable; neighbour search needs it")
    hot = server_memory.get_hot_memory()

    loaded = gov.load_groups(args.db, readonly=True)
    singles = loaded["singles"]
    members = [member for group in loaded["groups"] for member in group["members"]]
    allowed = {item["id"]: item for item in singles + members}
    nodes = {
        node["node_id"]: node
        for node in gov._load_active_nodes(db_path=args.db, readonly=True)
    }
    oversized = set(loaded["oversized"])
    explicit = set(loaded["explicit_suspect"])
    floor = gov._expanded_floor()
    vectors = gov._load_vectors(hot, [item["id"] for item in singles])

    def classify(source: str, target: str, score: float) -> str:
        if target == source:
            return "self"
        node = nodes.get(target)
        if node is None:
            return "outside:inactive"
        meta = gov._meta(node)
        if meta.get("protected") or meta.get("generated_by"):
            return "outside:protected"
        episode = gov._episode(node)
        if not episode:
            return "outside:no_episode"
        if episode in oversized:
            return "outside:oversized"
        if episode in explicit:
            return "outside:explicit"
        if target not in allowed:
            return "outside:other"
        if allowed[target]["episode_id"] == allowed[source]["episode_id"]:
            return "same_episode"
        if score < floor:
            return "inside:below_floor"
        return "qualify"

    vector_store = hot.vector_store
    ids = [item["id"] for item in singles if item["id"] in vectors]
    totals: Counter = Counter()
    top1: Counter = Counter()
    potential: Counter = Counter()
    for start in range(0, len(ids), 100):
        batch = ids[start : start + 100]
        hits = vector_store.client.query_batch_points(
            collection_name=vector_store.collection_name,
            requests=[
                models.QueryRequest(
                    query=vectors[node_id], limit=args.top_k, with_payload=False
                )
                for node_id in batch
            ],
        )
        for source, result in zip(batch, hits):
            points = getattr(result, "points", result)
            labels = [classify(source, str(p.id), float(p.score)) for p in points]
            others = [label for label in labels if label != "self"]
            if others:
                top1[others[0]] += 1
            totals.update(labels)
            if any(
                label not in ("self", "same_episode") and p.score >= floor
                for label, p in zip(labels, points)
            ):
                potential["different_episode_ge_floor"] += 1

    report = {
        "singles": len(singles),
        "singles_with_vector": len(ids),
        "groups": len(loaded["groups"]),
        "allowed_nodes": len(allowed),
        "floor": floor,
        "top_k": args.top_k,
        "top1": dict(top1),
        "hits": dict(totals),
        "singles_with_potential": dict(potential),
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "pair_diag.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
