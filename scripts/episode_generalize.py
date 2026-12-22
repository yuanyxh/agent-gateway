#!/usr/bin/env python3
"""Generalized episode-grouping evaluation built from hot-layer titles.

Every dataset-specific value (project tokens, graph path, endpoint, seed,
thresholds, chain/group limits and task noise) comes from explicit arguments or
the environment; nothing personal is baked into defaults.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import Any

GRAPH_DB = os.environ.get("MEMORY_GRAPH_DB", "")
OUT_DIR = Path(
    os.environ.get(
        "EPISODE_GENERALIZE_OUT",
        Path.home() / ".cache/agent-gateway/episode-generalize",
    )
)
MCP_ENDPOINT = os.environ.get("EPISODE_MCP", "http://127.0.0.1:9013/mcp")
COUNTER = count(1)
DEFAULT_CUTS = (8, 10, 12, 16)
DEFAULT_NOISE = ("", "处理", "调整", "补充")


def _parse_tokens(raw: str) -> tuple[str, ...]:
    return tuple(
        token.strip().lower()
        for token in re.split(r"[\s,，]+", raw or "")
        if token.strip()
    )


def project_of(text: str, tokens: tuple[str, ...]) -> str:
    lowered = text.lower()
    return next((token for token in tokens if token in lowered), "")


def grams(text: str) -> set[str]:
    clean = re.sub(r"\s+", "", text.lower())
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def jaccard(left: set[str], right: set[str]) -> float:
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def load_nodes(
    tokens: tuple[str, ...], per_project: int = 80, graph_db: str = ""
) -> list[dict[str, Any]]:
    db = graph_db or GRAPH_DB
    if not db:
        raise SystemExit(
            "graph database is required: pass --graph-db or set MEMORY_GRAPH_DB"
        )
    if not tokens:
        raise SystemExit(
            "project tokens are required for scan: pass --project-tokens or --project-tokens-file"
        )
    query = (
        "SELECT node_id, created_at, title FROM memory_nodes "
        "WHERE layer='hot' AND status='active' AND title != ''"
    )
    conn = None
    for mode in ("mode=ro", "mode=ro&immutable=1"):
        conn = sqlite3.connect(f"file:{db}?{mode}", uri=True)
        try:
            rows = conn.execute(query).fetchall()
            break
        except sqlite3.OperationalError:
            conn.close()
            conn = None
    if conn is None:
        raise RuntimeError(f"cannot open {db}")
    conn.close()
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for node_id, created_at, title in rows:
        project = project_of(title, tokens)
        if not project or not created_at:
            continue
        buckets[project].append(
            {"id": node_id, "created": created_at, "title": title, "project": project}
        )
    picked: list[dict[str, Any]] = []
    for project, items in sorted(buckets.items()):
        items.sort(key=lambda item: item["created"])
        step = max(1, len(items) // per_project) if per_project > 0 else 1
        picked.extend(items[::step][:per_project] if per_project > 0 else items)
    return picked


def build_chains(
    nodes: list[dict[str, Any]],
    rng: random.Random,
    *,
    chain_similarity: float,
    max_chain_len: int,
    min_chain_len: int,
) -> list[dict[str, Any]]:
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for node in nodes:
        try:
            stamp = datetime.fromisoformat(node["created"])
        except ValueError:
            continue
        iso = stamp.isocalendar()
        node["week"] = f"{iso.year}-{iso.week // 2}"
        buckets[(node["project"], node["week"])].append(node)
    chains: list[dict[str, Any]] = []
    for (project, week), items in sorted(buckets.items()):
        items = list(items)
        rng.shuffle(items)
        while items:
            seed = items.pop()
            chain = [seed]
            rest = []
            for node in items:
                if (
                    len(chain) < max_chain_len
                    and jaccard(grams(seed["title"]), grams(node["title"]))
                    >= chain_similarity
                ):
                    chain.append(node)
                else:
                    rest.append(node)
            items = rest
            if len(chain) >= min_chain_len:
                chains.append({"project": project, "week": week, "nodes": chain})
    return chains


def task_of(
    title: str,
    rng: random.Random,
    *,
    cuts: tuple[int, ...] = DEFAULT_CUTS,
    noise: tuple[str, ...] = DEFAULT_NOISE,
    noise_probability: float = 0.0,
) -> str:
    cut = rng.choice(cuts)
    task = title[:cut].strip("，。：: ")
    token = rng.choice(noise) if noise else ""
    return f"{task}{token}" if token and rng.random() < noise_probability else task


def _naive(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.replace(tzinfo=None) if stamp.tzinfo else stamp


def _days(left: str, right: str) -> int:
    try:
        return abs((_naive(right) - _naive(left)).days)
    except ValueError:
        return 10**9


def simulate(
    chains: list[dict[str, Any]],
    threshold: float,
    *,
    group_max_members: int = 8,
    group_max_days: int = 14,
    cuts: tuple[int, ...] = DEFAULT_CUTS,
    noise: tuple[str, ...] = DEFAULT_NOISE,
    noise_probability: float = 0.0,
) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    assignments: dict[str, int] = {}
    for chain in chains:
        for node in chain["nodes"]:
            node["task"] = task_of(
                node["title"],
                random.Random(node["id"]),
                cuts=cuts,
                noise=noise,
                noise_probability=noise_probability,
            )
            chosen = None
            for index, group in enumerate(groups):
                if group["project"] != node["project"]:
                    continue
                if group_max_members > 0 and len(group["members"]) >= group_max_members:
                    continue
                if (
                    group_max_days > 0
                    and _days(node["created"], group["created"]) > group_max_days
                ):
                    continue
                if any(
                    jaccard(grams(node["task"]), grams(task)) >= threshold
                    for task in group["tasks"]
                ):
                    chosen = index
                    break
            if chosen is None:
                groups.append(
                    {
                        "project": node["project"],
                        "created": node["created"],
                        "tasks": [node["task"]],
                        "members": [node["id"]],
                    }
                )
                assignments[node["id"]] = len(groups) - 1
            else:
                groups[chosen]["tasks"].append(node["task"])
                groups[chosen]["members"].append(node["id"])
                assignments[node["id"]] = chosen
    chain_of: dict[str, int] = {}
    for index, chain in enumerate(chains):
        for node in chain["nodes"]:
            chain_of[node["id"]] = index
    same_hit = same_total = false = cross_total = 0
    ids = list(chain_of)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            left, right = ids[i], ids[j]
            same = chain_of[left] == chain_of[right]
            grouped = assignments[left] == assignments[right]
            if same:
                same_total += 1
                same_hit += grouped
            else:
                cross_total += 1
                false += grouped
    purity_sum = purity_weight = 0
    for group in groups:
        counts = Counter(chain_of[memory_id] for memory_id in group["members"])
        purity_sum += max(counts.values())
        purity_weight += len(group["members"])
    covered = 0
    for chain in chains:
        ids_in_chain = [node["id"] for node in chain["nodes"]]
        counts = Counter(assignments[memory_id] for memory_id in ids_in_chain)
        covered += max(counts.values())
    title_of: dict[str, str] = {
        node["id"]: node["title"] for chain in chains for node in chain["nodes"]
    }
    details = [
        {
            "project": group["project"],
            "members": [
                {"chain": chain_of[memory_id], "title": title_of[memory_id][:50]}
                for memory_id in group["members"]
            ],
        }
        for group in groups
        if len({chain_of[memory_id] for memory_id in group["members"]}) > 1
    ]
    return {
        "threshold": threshold,
        "nodes": len(ids),
        "chains": len(chains),
        "groups": len(groups),
        "same_hit": same_hit,
        "same_total": same_total,
        "false": false,
        "cross_total": cross_total,
        "purity": purity_sum / purity_weight if purity_weight else 0.0,
        "coverage": covered / len(ids) if ids else 0.0,
        "details": details,
    }


def call(tool: str, arguments: dict[str, Any], timeout: float = 120) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": next(COUNTER),
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    request = urllib.request.Request(
        MCP_ENDPOINT,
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


def seed(config: dict[str, Any]) -> int:
    out_dir = Path(config["out_dir"])
    payload = [
        json.loads(line)
        for line in (out_dir / "chains.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ids: list[dict[str, Any]] = []
    for chain in payload:
        memories = [
            {
                "content": f"{node['title']} [泛化评估]",
                "context": "泛化评估样本",
                "type": "fact",
                "project": chain["project"],
                "task": task_of(
                    node["title"],
                    random.Random(node["id"]),
                    cuts=config["cuts"],
                    noise=config["noise"],
                    noise_probability=config["noise_probability"],
                ),
            }
            for node in chain["nodes"]
        ]
        result = call(
            "remember_batch", {"memories": memories, "project": chain["project"]}
        )
        rows = result.get("results", []) if isinstance(result, dict) else result
        ids.append(
            {
                "chain": chain["chain"],
                "project": chain["project"],
                "memories": [row.get("memory_id") or "" for row in rows],
            }
        )
        print(f"[seed] chain {chain['chain']}: {len(rows)} written")
    (out_dir / "ids.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in ids) + "\n",
        encoding="utf-8",
    )
    print(f"[seed] wrote {out_dir / 'ids.jsonl'}")
    return 0


def evaluate(config: dict[str, Any]) -> int:
    out_dir = Path(config["out_dir"])
    ids = [
        json.loads(line)
        for line in (out_dir / "ids.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    payload = [
        json.loads(line)
        for line in (out_dir / "chains.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    titles = {chain["chain"]: chain["nodes"][0]["title"] for chain in payload}
    chain_of: dict[str, Any] = {}
    episodes: dict[str, str] = {}
    for row in ids:
        for memory_id in row["memories"]:
            if not memory_id:
                continue
            chain_of[memory_id] = row["chain"]
            graph = call(
                "memory_graph",
                {"node_id": memory_id, "edge": "episode", "limit": 1},
            )
            node: dict[str, Any] = next(
                (
                    item
                    for item in graph.get("nodes") or []
                    if item["node_id"] == memory_id
                ),
                {},
            )
            episodes[memory_id] = str(node.get("metadata", {}).get("episode_id") or "")
    by_episode: dict[str, Counter[str]] = defaultdict(Counter)
    for memory_id, episode in episodes.items():
        by_episode[episode][chain_of[memory_id]] += 1
    purity = sum(max(counter.values()) for counter in by_episode.values()) / len(
        episodes
    )
    by_chain: dict[int, list[str]] = defaultdict(list)
    for memory_id, episode in episodes.items():
        by_chain[chain_of[memory_id]].append(episode)
    covered = sum(Counter(values).most_common(1)[0][1] for values in by_chain.values())
    coverage = covered / len(episodes)
    same_results = same_related = siblings_total = 0
    for row in ids:
        query = titles.get(row["chain"], "")
        if not query:
            continue
        result = call("recall", {"query": query, "keywords": [], "limit": 10})
        returned = {item.get("id") for item in result.get("results") or []}
        related = {item.get("id") for item in result.get("related") or []}
        siblings = set(row["memories"]) - {row["memories"][0]}
        same_results += len(returned & siblings)
        same_related += len(related & siblings)
        siblings_total += len(siblings)
    lines = [
        "# 泛化端到端评估（沙箱）",
        "",
        f"节点 {len(episodes)}，链 {len(ids)}。",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 组数 | {len(by_episode)} |",
        f"| 组纯度 | {purity:.1%} |",
        f"| 链覆盖 | {coverage:.1%} |",
        f"| 同链 results 命中 | {same_results}/{siblings_total} |",
        f"| 同链 related 命中 | {same_related}/{siblings_total} |",
        "",
    ]
    path = out_dir / "sandbox_e2e_report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"[eval] wrote {path}")
    return 0


def scan(config: dict[str, Any]) -> int:
    out_dir = Path(config["out_dir"])
    rng = random.Random(config["seed"])
    nodes = load_nodes(config["tokens"], config["per_project"], config["graph_db"])
    chains = build_chains(
        nodes,
        rng,
        chain_similarity=config["chain_similarity"],
        max_chain_len=config["max_chain_len"],
        min_chain_len=config["min_chain_len"],
    )
    if not chains:
        print("no chains produced; check project tokens and input data")
        return 1
    rows = [
        simulate(
            chains,
            threshold,
            group_max_members=config["group_max_members"],
            group_max_days=config["group_max_days"],
            cuts=config["cuts"],
            noise=config["noise"],
            noise_probability=config["noise_probability"],
        )
        for threshold in config["thresholds"]
    ]
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = [
        {
            "chain": index,
            "project": chain["project"],
            "week": chain["week"],
            "nodes": [
                {"id": node["id"], "title": node["title"], "created": node["created"]}
                for node in chain["nodes"]
            ],
        }
        for index, chain in enumerate(chains)
    ]
    (out_dir / "chains.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in payload) + "\n",
        encoding="utf-8",
    )
    lines = [
        "# 泛化分组评估",
        "",
        f"节点 {rows[0]['nodes']}，链 {rows[0]['chains']}。"
        f"链真值=同项目同周且标题 2-gram ≥{config['chain_similarity']}。",
        "",
        "| task 阈值 | 组数 | 链覆盖 | 同链同组 | 组纯度 | 跨链误合并 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            f"| {row['threshold']:.2f} | {row['groups']} | "
            f"{row['coverage']:.1%} | {row['same_hit']}/{row['same_total']} "
            f"({row['same_hit'] / row['same_total']:.1%}) | "
            f"{row['purity']:.1%} | {row['false']}/{row['cross_total']} |"
        )
    lines.append("")
    path = out_dir / "generalize_report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    target = next(
        (
            row
            for row in rows
            if abs(row["threshold"] - config["sample_threshold"]) < 1e-9
        ),
        rows[0],
    )
    sample_lines = [f"# 阈值 {target['threshold']:.2f} 混合组样例", ""]
    for index, detail in enumerate(target["details"][:8], 1):
        sample_lines.append(f"## 组 {index}（{detail['project']}）")
        for member in detail["members"]:
            sample_lines.append(f"- 链 {member['chain']}: {member['title']}")
        sample_lines.append("")
    sample_path = out_dir / "generalize_samples.md"
    sample_path.write_text("\n".join(sample_lines) + "\n", encoding="utf-8")
    print(f"[generalize] wrote {sample_path}")
    return 0


def _parse_thresholds(raw: str) -> tuple[float, ...]:
    values = tuple(float(part.strip()) for part in raw.split(",") if part.strip())
    if not values:
        raise SystemExit("--thresholds cannot be empty")
    return values


def main() -> int:
    global GRAPH_DB, OUT_DIR, MCP_ENDPOINT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs="?", default="scan", choices=["scan", "seed", "eval"]
    )
    parser.add_argument("--graph-db", default=os.environ.get("MEMORY_GRAPH_DB", ""))
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    parser.add_argument(
        "--endpoint", default=os.environ.get("EPISODE_MCP", MCP_ENDPOINT)
    )
    parser.add_argument(
        "--project-tokens", default=os.environ.get("EPISODE_PROJECT_TOKENS", "")
    )
    parser.add_argument("--project-tokens-file", default="")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--thresholds", default="0.1,0.2,0.3,0.4,0.5,1.0")
    parser.add_argument("--sample-threshold", type=float, default=None)
    parser.add_argument("--per-project", type=int, default=80)
    parser.add_argument("--chain-similarity", type=float, default=0.15)
    parser.add_argument("--max-chain-len", type=int, default=6)
    parser.add_argument("--min-chain-len", type=int, default=3)
    parser.add_argument("--group-max-members", type=int, default=8)
    parser.add_argument("--group-max-days", type=int, default=14)
    parser.add_argument("--task-cuts", default="8,10,12,16")
    parser.add_argument("--noise-words", default=",处理,调整,补充")
    parser.add_argument("--noise-probability", type=float, default=0.0)
    args = parser.parse_args()

    tokens = _parse_tokens(args.project_tokens)
    if args.project_tokens_file:
        file_text = Path(args.project_tokens_file).read_text(encoding="utf-8")
        tokens = tokens + _parse_tokens(file_text)
    thresholds = _parse_thresholds(args.thresholds)
    sample_threshold = (
        args.sample_threshold if args.sample_threshold is not None else thresholds[0]
    )
    cuts = tuple(
        int(part.strip()) for part in args.task_cuts.split(",") if part.strip()
    )
    noise = tuple(part.strip() for part in args.noise_words.split(","))
    GRAPH_DB = args.graph_db
    OUT_DIR = Path(args.out_dir)
    MCP_ENDPOINT = args.endpoint
    config = {
        "out_dir": str(OUT_DIR),
        "graph_db": GRAPH_DB,
        "tokens": tokens,
        "seed": args.seed,
        "thresholds": thresholds,
        "sample_threshold": sample_threshold,
        "per_project": args.per_project,
        "chain_similarity": args.chain_similarity,
        "max_chain_len": args.max_chain_len,
        "min_chain_len": args.min_chain_len,
        "group_max_members": args.group_max_members,
        "group_max_days": args.group_max_days,
        "cuts": cuts,
        "noise": noise,
        "noise_probability": args.noise_probability,
    }
    if args.command == "seed":
        return seed(config)
    if args.command == "eval":
        return evaluate(config)
    return scan(config)


if __name__ == "__main__":
    raise SystemExit(main())
