#!/usr/bin/env python3
"""增量建边覆盖诊断：只读统计孤立率与候选缺口。"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]


def _parse(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _components(adjacency: dict[str, set[str]]) -> list[int]:
    sizes: list[int] = []
    seen: set[str] = set()
    for start in sorted(adjacency):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        count = 0
        while stack:
            current = stack.pop()
            count += 1
            for neighbor in adjacency[current]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    stack.append(neighbor)
        sizes.append(count)
    return sorted(sizes, reverse=True)


def _ratio(part: int, total: int) -> float:
    return round(part / total, 4) if total else 0.0


def _neighbor_gap(
    rows: list[tuple[Any, ...]],
    neurons: set[str],
    linked: set[str],
    sample: int,
    *,
    seed: int | None = None,
    floor: float | None = None,
    high_floor: float | None = None,
) -> dict[str, Any]:
    import numpy as np

    from agent_gateway.services.memory import network

    ids: list[str] = []
    vectors: list[list[float]] = []
    for node_id, raw in rows:
        values = network.decode_centroid(raw)
        if values:
            ids.append(str(node_id))
            vectors.append(values)
    if not vectors or not sample:
        return {"sample": 0}
    raw_matrix = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(raw_matrix, axis=1, keepdims=True)
    matrix = raw_matrix / np.maximum(norms, 1e-9)
    index = {node_id: position for position, node_id in enumerate(ids)}
    isolated = sorted(neurons - linked)
    if seed is None:
        seed = random.SystemRandom().randrange(1 << 32)
    rng = random.Random(seed)
    picks = rng.sample(isolated, min(sample, len(isolated)))
    tops: list[float] = []
    for node_id in picks:
        position = index.get(node_id)
        if position is None:
            continue
        sims = matrix @ matrix[position]
        sims[position] = -1.0
        tops.append(float(sims.max()))
    if not tops:
        return {"sample": 0}
    tops.sort()
    result = {
        "sample": len(tops),
        "top1_p50": round(tops[len(tops) // 2], 4),
        "top1_p90": round(tops[int(len(tops) * 0.9)], 4),
        "floor": floor,
        "high_floor": high_floor,
        "seed": seed,
    }
    if floor is not None:
        result["top1_ge_floor"] = _ratio(
            sum(1 for value in tops if value >= floor), len(tops)
        )
        result["top1_lt_floor"] = _ratio(
            sum(1 for value in tops if value < floor), len(tops)
        )
    if high_floor is not None:
        result["top1_ge_high"] = _ratio(
            sum(1 for value in tops if value >= high_floor), len(tops)
        )
    return result


def diagnose(
    db: str,
    now: datetime,
    neighbor_sample: int = 200,
    *,
    seed: int | None = None,
    floor: float | None = None,
    high_floor: float | None = None,
) -> dict[str, Any]:
    from agent_gateway.services.memory import network, store

    with store.readonly_connect(db) as connection:
        neurons = {
            str(row[0])
            for row in connection.execute(
                "SELECT neuron_id FROM neurons WHERE status='active'"
            )
        }
        edges = [
            (str(left), str(right))
            for left, right in connection.execute(
                "SELECT from_neuron, to_neuron FROM synapses WHERE status='active'"
            )
            if str(left) in neurons and str(right) in neurons
        ]
        members: dict[str, int] = dict(
            connection.execute(
                "SELECT neuron_id, COUNT(*) FROM neuron_members GROUP BY neuron_id"
            )
        )
        oldest = {
            str(node_id): _parse(created)
            for node_id, created in connection.execute(
                "SELECT m.neuron_id, MIN(n.created_at) FROM neuron_members m "
                "JOIN memory_nodes n ON n.node_id = m.memory_id "
                "WHERE n.status='active' GROUP BY m.neuron_id"
            )
        }
        sparse = connection.execute(
            "SELECT COUNT(*) FROM neurons WHERE sparse_code IS NOT NULL"
        ).fetchone()[0]
        centroids = connection.execute(
            "SELECT COUNT(*) FROM neurons WHERE centroid IS NOT NULL"
        ).fetchone()[0]
        node_total = connection.execute(
            "SELECT COUNT(*) FROM memory_nodes WHERE status='active'"
        ).fetchone()[0]
        node_linked = connection.execute(
            "SELECT COUNT(*) FROM memory_nodes n WHERE n.status='active' "
            "AND EXISTS (SELECT 1 FROM neuron_members m WHERE m.memory_id=n.node_id)"
        ).fetchone()[0]
        centroid_rows = connection.execute(
            "SELECT neuron_id, centroid FROM neurons WHERE centroid IS NOT NULL"
        ).fetchall()
    dims: Counter[int] = Counter()
    for _, raw in centroid_rows:
        values = network.decode_centroid(raw)
        if values:
            dims[len(values)] += 1
    adjacency: dict[str, set[str]] = defaultdict(set)
    for left, right in edges:
        adjacency[left].add(right)
        adjacency[right].add(left)
    linked = set(adjacency)
    isolated = neurons - linked
    gap = _neighbor_gap(
        centroid_rows,
        neurons,
        linked,
        neighbor_sample,
        seed=seed,
        floor=floor,
        high_floor=high_floor,
    )
    by_state = Counter(
        "linked" if node_id in linked else "isolated" for node_id in neurons
    )
    by_month: dict[str, dict[str, int]] = defaultdict(
        lambda: {"linked": 0, "isolated": 0}
    )
    for node_id in neurons:
        created = oldest.get(node_id)
        month = created.strftime("%Y-%m") if created else "unknown"
        by_month[month]["linked" if node_id in linked else "isolated"] += 1
    now_aware = now if now.tzinfo else now.astimezone()
    recent: dict[str, dict[str, int]] = {}
    for days in (7, 30):
        cutoff = now_aware - timedelta(days=days)
        sample = [
            node_id
            for node_id in neurons
            if (created := oldest.get(node_id)) is not None and created >= cutoff
        ]
        recent[f"{days}d"] = {
            "total": len(sample),
            "linked": sum(1 for node_id in sample if node_id in linked),
            "isolated": sum(1 for node_id in sample if node_id not in linked),
        }
    buckets: Counter[str] = Counter(
        "1" if count <= 1 else ("2-8" if count <= 8 else "9+")
        for count in members.values()
    )
    return {
        "neurons": len(neurons),
        "edges": len(edges),
        "isolated": len(isolated),
        "isolated_ratio": _ratio(len(isolated), len(neurons)),
        "linked_ratio": _ratio(len(linked), len(neurons)),
        "by_state": dict(by_state),
        "avg_degree": round(2 * len(edges) / len(neurons), 2) if neurons else 0.0,
        "components": len(_components(adjacency)),
        "largest_component": (_components(adjacency) or [0])[0],
        "by_month": {month: dict(value) for month, value in sorted(by_month.items())},
        "recent": recent,
        "member_buckets": dict(buckets),
        "sparse_coverage": _ratio(sparse, len(neurons)),
        "centroid_coverage": _ratio(centroids, len(neurons)),
        "node_total": node_total,
        "node_linked": node_linked,
        "node_linked_ratio": _ratio(node_linked, node_total),
        "neighbor_gap": gap,
        "centroid_dims": dict(dims),
    }


def _render(result: dict[str, Any], path: Path) -> None:
    lines = [
        "# 增量建边覆盖诊断",
        "",
        f"- 神经元：{result['neurons']}，活跃突触：{result['edges']}",
        f"- 孤立：{result['isolated']}（{result['isolated_ratio']}）",
        f"- 平均度：{result['avg_degree']}，连通分量：{result['components']}",
        f"- 稀疏码覆盖：{result['sparse_coverage']}，质心覆盖：{result['centroid_coverage']}",
        "",
        "## 按创建月",
        "",
        "| 月份 | 有边 | 孤立 | 孤立率 |",
        "| --- | --- | --- | --- |",
    ]
    for month, value in result["by_month"].items():
        total = value["linked"] + value["isolated"]
        lines.append(
            f"| {month} | {value['linked']} | {value['isolated']} | {_ratio(value['isolated'], total)} |"
        )
    lines += [
        "",
        "## 最近新增",
        "",
        "| 窗口 | 总数 | 有边 | 孤立 | 有边率 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for window, value in result["recent"].items():
        lines.append(
            f"| {window} | {value['total']} | {value['linked']} | {value['isolated']} | {_ratio(value['linked'], value['total'])} |"
        )
    lines += [
        "",
        "## 附加",
        "",
        f"- 成员分布：`{json.dumps(result['member_buckets'], ensure_ascii=False)}`",
        f"- 记忆节点：{result['node_total']}，已归组：{result['node_linked']}（{result['node_linked_ratio']}）",
        f"- 孤立神经元 top1 余弦：`{json.dumps(result['neighbor_gap'], ensure_ascii=False)}`",
        f"- 质心维度分布：`{json.dumps(result['centroid_dims'], ensure_ascii=False)}`",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--now", default="")
    parser.add_argument("--neighbors", type=int, default=200)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--floor", type=float, default=None)
    parser.add_argument("--high-floor", type=float, default=None)
    args = parser.parse_args()
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    result = diagnose(
        args.db,
        now,
        args.neighbors,
        seed=args.seed,
        floor=args.floor,
        high_floor=args.high_floor,
    )
    (out / "diagnose.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _render(result, out / "report.md")
    print(json.dumps(result, ensure_ascii=False)[:2000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
