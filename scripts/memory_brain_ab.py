#!/usr/bin/env python3
"""关联臂同版本 A/B：按 arm 采样 recall，再合并对比。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _set_env(home: str, qdrant: str, arm: str) -> None:
    os.environ.update(
        {
            "GATEWAY_HOME": home,
            "GATEWAY_CACHE": str(Path(home).parent / "cache"),
            "GATEWAY_CONFIG": str(Path(home) / "agent-gateway.yaml"),
            "QDRANT_PATH": qdrant,
            "PYTHONPATH": str(REPO / "src"),
            "MEMORY_NEURON_ENABLED": "true" if arm == "on" else "false",
            "RECALL_RERANK": "0",
            "GATEWAY_LANG": "zh-Hans",
            "GATEWAY_USER_ID": "memory-ab",
        }
    )


def _queries(db: str, limit: int) -> list[str]:
    from agent_gateway.services.memory import store

    with store.readonly_connect(db) as connection:
        rows = connection.execute(
            "SELECT json_extract(metadata,'$.fact') FROM memory_nodes "
            "WHERE layer='hot' AND status='active' "
            "AND json_extract(metadata,'$.fact') IS NOT NULL "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [str(row[0]).strip()[:40] for row in rows if str(row[0] or "").strip()]


def _load_queries(path: str) -> list[str]:
    queries: list[str] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line).get("query")
        except ValueError:
            value = line
        if value:
            queries.append(str(value))
    return queries


async def _sample(args) -> dict:
    _set_env(args.home, args.qdrant, args.arm)
    from agent_gateway.services.mcp import server_memory

    available = await server_memory.ensure_hot_memory()
    queries = (
        _load_queries(args.queries_file)
        if args.queries_file
        else _queries(args.db, args.limit)
    )
    rows = []
    for query in queries:
        started = time.perf_counter()
        try:
            out = await server_memory._handle_recall(
                {"keywords": [query], "limit": args.result_limit}
            )
            data = json.loads(out[0].text)
            error = ""
        except Exception as exc:  # noqa: BLE001 - one query must not stop the arm
            data, error = {}, str(exc)[:200]
        rows.append(
            {
                "query": query,
                "arm": args.arm,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "status": data.get("status"),
                "results": data.get("results") or [],
                "related": data.get("related") or [],
                "error": error,
            }
        )
    return {"hot_memory": available, "rows": rows}


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1))))
    return round(float(ordered[index]), 2)


def _load(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _compare(args) -> int:
    out = Path(args.out)
    off = _load(out / "arm_off.jsonl")
    on = _load(out / "arm_on.jsonl")
    by_query_off = {row["query"]: row for row in off}
    added: list[dict] = []
    for row in on:
        base = by_query_off.get(row["query"]) or {}
        seen = {item.get("id") for item in base.get("related") or []}
        seen |= {item.get("id") for item in base.get("results") or []}
        for item in row.get("related") or []:
            if item.get("id") not in seen:
                added.append(
                    {
                        "query": row["query"],
                        "id": item.get("id"),
                        "score": item.get("score"),
                        "content": str(item.get("content") or "")[:300],
                    }
                )
    latencies_on = [row["latency_ms"] for row in on]
    latencies_off = [row["latency_ms"] for row in off]
    report = {
        "queries": len(on),
        "errors": sum(1 for row in on + off if row.get("error")),
        "related_off": sum(len(row.get("related") or []) for row in off),
        "related_on": sum(len(row.get("related") or []) for row in on),
        "added": len(added),
        "latency_p50_on": _percentile(latencies_on, 0.5),
        "latency_p95_on": _percentile(latencies_on, 0.95),
        "latency_p50_off": _percentile(latencies_off, 0.5),
        "latency_p95_off": _percentile(latencies_off, 0.95),
    }
    lines = [
        "# 关联臂 A/B 报告",
        "",
        f"- 查询数：{report['queries']}，错误：{report['errors']}",
        f"- related 条数：关闭 {report['related_off']} / 开启 {report['related_on']}",
        f"- 关联臂新增：{report['added']} 条",
        f"- 延迟 p50/p95：关闭 {report['latency_p50_off']}/{report['latency_p95_off']} ms，"
        f"开启 {report['latency_p50_on']}/{report['latency_p95_on']} ms",
        "",
        "## 待人工判读（关联臂新增）",
        "",
        "| 查询 | 新增记忆 | 分数 | 判定 |",
        "| --- | --- | --- | --- |",
    ]
    for item in added[:60]:
        content = item["content"].replace("|", "\\|").replace("\n", " ")[:80]
        lines.append(f"| {item['query'][:20]} | {content} | {item['score']} |  |")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "compare.json").write_text(
        json.dumps({"summary": report, "added": added}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True)
    parser.add_argument("--qdrant", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--arm", choices=("on", "off"), default="")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--queries-file", default="")
    parser.add_argument("--result-limit", type=int, default=8)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.compare:
        return _compare(args)
    if not args.arm:
        parser.error("--arm or --compare is required")
    result = asyncio.run(_sample(args))
    with (out / f"arm_{args.arm}.jsonl").open("w", encoding="utf-8") as handle:
        for row in result["rows"]:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(
        json.dumps(
            {
                "arm": args.arm,
                "rows": len(result["rows"]),
                "hot_memory": result["hot_memory"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
