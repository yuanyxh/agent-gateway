#!/usr/bin/env python3
"""Seed and inspect an isolated episode-grouping sandbox."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any

SANDBOX = Path(
    os.environ.get(
        "EPISODE_SANDBOX",
        str(Path(tempfile.gettempdir()) / "agent-gateway-episode-sandbox"),
    )
)
GRAPH_DB = SANDBOX / "home/memory_graph.sqlite"
IDS_FILE = SANDBOX / "ids.jsonl"
COUNTER = count(1)

DEFAULT_CHAINS = Path(__file__).with_name("episode_sandbox_chains.json")


def load_chains(path: str) -> list[dict[str, Any]]:
    data: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise SystemExit("chains fixture must be a JSON array")
    chains: list[dict[str, Any]] = data
    return chains


def call(tool: str, arguments: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    endpoint = os.environ.get("EPISODE_MCP", "http://127.0.0.1:9011/mcp")
    body = {
        "jsonrpc": "2.0",
        "id": next(COUNTER),
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload: dict[str, Any] = json.loads(response.read().decode())
    result: dict[str, Any] = payload.get("result") or {}
    content = result.get("content") or [{}]
    text: str = content[0].get("text", "")
    if result.get("isError"):
        raise RuntimeError(text[:300])
    parsed: dict[str, Any] = json.loads(text)
    return parsed


def seed(chains: list[dict[str, Any]]) -> int:
    ids: list[dict[str, Any]] = []
    for index, chain in enumerate(chains, 1):
        memories = [
            {
                "content": content,
                "context": context,
                "type": "fact",
                "project": chain["project"],
                "task": chain["task"],
            }
            for content, context in chain["items"]
        ]
        result = call(
            "remember_batch",
            {
                "memories": memories,
                "project": chain["project"],
                "task": chain["task"],
            },
        )
        rows = result.get("results", []) if isinstance(result, dict) else result
        written = [row.get("memory_id") or "" for row in rows]
        errors = [row.get("error") for row in rows if not row.get("memory_id")]
        ids.append(
            {
                "chain": index,
                "project": chain["project"],
                "task": chain["task"],
                "offset": chain["offset"],
                "memories": written,
            }
        )
        print(f"[seed] chain {index} {chain['task']}: {len(written)} written")
        if errors:
            print(f"[seed] chain {index} errors: {errors[:2]}")
    IDS_FILE.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in ids) + "\n",
        encoding="utf-8",
    )
    print(f"[seed] wrote {IDS_FILE}")
    return 0


def retime() -> int:
    from qdrant_client import QdrantClient

    rows = [
        json.loads(line)
        for line in IDS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    base = datetime.now() - timedelta(days=28)
    qdrant = QdrantClient(path=str(SANDBOX / "qdrant/mem0"))
    conn = sqlite3.connect(str(GRAPH_DB))
    nodes = points = 0
    for row in rows:
        stamp = (base + timedelta(days=row["offset"])).isoformat()
        ids = [memory_id for memory_id in row["memories"] if memory_id]
        cursor = conn.executemany(
            "UPDATE memory_nodes SET created_at=? WHERE node_id=?",
            [(stamp, memory_id) for memory_id in ids],
        )
        nodes += cursor.rowcount
        qdrant.set_payload(
            collection_name="mem0",
            payload={"created_at": stamp},
            points=ids,
        )
        points += len(ids)
    conn.commit()
    conn.close()
    qdrant.close()
    print(f"[retime] graph nodes {nodes}, qdrant points {points}")
    return 0


def report() -> int:
    rows = [
        json.loads(line)
        for line in IDS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    chain_of: dict[str, Any] = {}
    nodes: dict[str, dict[str, Any]] = {}
    for row in rows:
        for memory_id in row["memories"]:
            if not memory_id:
                continue
            chain_of[memory_id] = row["chain"]
            payload = call(
                "memory_graph",
                {"node_id": memory_id, "edge": "episode", "limit": 1},
            )
            node: dict[str, Any] = next(
                (
                    item
                    for item in payload.get("nodes") or []
                    if item["node_id"] == memory_id
                ),
                {},
            )
            nodes[memory_id] = node
    items = list(nodes)
    pairs = [
        (nodes[items[i]], nodes[items[j]], chain_of[items[i]] == chain_of[items[j]])
        for i in range(len(items))
        for j in range(i + 1, len(items))
    ]
    rules: dict[str, Callable[[dict[str, Any], dict[str, Any]], bool]] = {
        "project 相同": lambda a, b: (
            a["metadata"].get("project") == b["metadata"].get("project")
        ),
        "task 相同": lambda a, b: (
            a["metadata"].get("task") == b["metadata"].get("task")
        ),
        "project 且 task 相同": lambda a, b: (
            a["metadata"].get("project") == b["metadata"].get("project")
            and a["metadata"].get("task") == b["metadata"].get("task")
        ),
    }
    recall_rows: list[tuple[Any, int, int, int]] = []
    for row in rows:
        seed = row["memories"][0]
        title = str(nodes[seed].get("title") or "")
        result = call("recall", {"query": title[:120], "keywords": [], "limit": 10})
        returned = {item.get("id") for item in result.get("results") or []}
        related = {item.get("id") for item in result.get("related") or []}
        siblings = set(row["memories"]) - {seed}
        recall_rows.append(
            (
                row["task"],
                len(returned & siblings),
                len(related & siblings),
                len(siblings),
            )
        )
    lines = [
        "# 沙箱维度测试报告",
        "",
        f"节点 {len(nodes)}，配对 {len(pairs)}，同链对 "
        f"{sum(1 for pair in pairs if pair[2])}。",
        "",
        "## 配对判别（真值=同链）",
        "",
        "| 规则 | 命中 | 误合并 |",
        "| --- | --- | --- |",
    ]
    for name, rule in rules.items():
        hit = sum(1 for a, b, same in pairs if same and rule(a, b))
        false = sum(1 for a, b, same in pairs if not same and rule(a, b))
        lines.append(f"| {name} | {hit} | {false} |")
    lines += [
        "",
        "## recall 同链召回",
        "",
        "| 事件链 | results 命中 | related 命中 | 链内其他条数 |",
        "| --- | --- | --- | --- |",
    ]
    for task, hit, rel, total in recall_rows:
        lines.append(f"| {task} | {hit} | {rel} | {total} |")
    lines.append("")
    path = SANDBOX / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"[report] wrote {path}")
    return 0


def _cosine(left: Iterable[float], right: Iterable[float]) -> float:
    dot = sum(float(a) * float(b) for a, b in zip(left, right))
    scale = sum(float(a) * float(a) for a in left) ** 0.5
    scale *= sum(float(b) * float(b) for b in right) ** 0.5
    return dot / scale if scale else 0.0


def noise(
    model_name: str, floors: tuple[float, ...], chains: list[dict[str, Any]]
) -> int:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault(
        "FASTEMBED_CACHE_PATH",
        str(Path(tempfile.gettempdir()) / "fastembed_cache"),
    )
    from fastembed import TextEmbedding

    rows = [
        json.loads(line)
        for line in IDS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    contents: dict[str, str] = {}
    chain_of: dict[str, int] = {}
    for row, chain in zip(rows, chains):
        for memory_id, item in zip(row["memories"], chain["items"]):
            contents[memory_id] = item[0]
            chain_of[memory_id] = row["chain"]
    episodes: dict[str, str] = {}
    for memory_id in contents:
        payload = call(
            "memory_graph", {"node_id": memory_id, "edge": "episode", "limit": 1}
        )
        node: dict[str, Any] = next(
            (
                item
                for item in payload.get("nodes") or []
                if item["node_id"] == memory_id
            ),
            {},
        )
        episodes[memory_id] = str(node.get("metadata", {}).get("episode_id") or "")
    groups: dict[str, list[str]] = {}
    for memory_id, episode in episodes.items():
        if episode:
            groups.setdefault(episode, []).append(memory_id)
    model = TextEmbedding(model_name)
    vectors = dict(zip(contents, model.embed(list(contents.values()))))
    totals = {floor: [0, 0] for floor in floors}
    for row, chain in zip(rows, chains):
        query = chain["items"][0][0]
        query_vec = next(iter(model.embed([query])))
        result = call("recall", {"query": query, "keywords": [], "limit": 10})
        results = result.get("results") or []
        known = {item.get("id") for item in results}
        seeds = [item for item in results if item.get("episode_id")][:3]
        for floor in floors:
            seen = set(known)
            for seed in seeds:
                for memory_id in groups.get(seed.get("episode_id"), []):
                    if memory_id in seen:
                        continue
                    seen.add(memory_id)
                    if _cosine(query_vec, vectors[memory_id]) < floor:
                        continue
                    totals[floor][0] += 1
                    if chain_of[memory_id] == row["chain"]:
                        totals[floor][1] += 1
    lines = [
        "# episode 扩展地板噪声评估",
        "",
        "| 地板 | 带出条数 | 同链 | 噪声 | 精度 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for floor in floors:
        total, same = totals[floor]
        noise_count = total - same
        precision = same / total if total else 0.0
        lines.append(
            f"| {floor:.2f} | {total} | {same} | {noise_count} | {precision:.0%} |"
        )
    lines.append("")
    path = SANDBOX / "noise_report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"[noise] wrote {path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["seed", "retime", "report", "noise"])
    parser.add_argument(
        "--chains-file",
        default=os.environ.get("EPISODE_SANDBOX_CHAINS", str(DEFAULT_CHAINS)),
    )
    parser.add_argument("--model", default=os.environ.get("EPISODE_EMBED_MODEL", ""))
    parser.add_argument("--floors", default=os.environ.get("EPISODE_NOISE_FLOORS", ""))
    args = parser.parse_args()
    chains = load_chains(args.chains_file) if args.command in ("seed", "noise") else []
    if args.command == "seed":
        return seed(chains)
    if args.command == "retime":
        return retime()
    if args.command == "report":
        return report()
    if not args.model:
        print("noise requires --model or EPISODE_EMBED_MODEL", file=sys.stderr)
        return 2
    if not args.floors.strip():
        print("noise requires --floors or EPISODE_NOISE_FLOORS", file=sys.stderr)
        return 2
    floors = tuple(
        float(part.strip()) for part in args.floors.split(",") if part.strip()
    )
    if not floors:
        print("--floors cannot be empty", file=sys.stderr)
        return 2
    return noise(args.model, floors, chains)


if __name__ == "__main__":
    raise SystemExit(main())
