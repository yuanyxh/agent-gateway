#!/usr/bin/env python3
"""关联臂同版本 A/B：按 arm 采样 recall，再合并对比。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]

JUDGE_BATCH = 10
JUDGE_MAX_CALLS = 20
JUDGE_CONCURRENCY = 5
JUDGE_PROMPT = """你是记忆检索相关性评审。根据查询判断每条新增记忆是否相关。
strong = 直接回答查询；weak = 同主题但只提供背景；none = 无关。
只输出 JSON：{"decisions":[{"key":"...","relevance":"strong|weak|none"}]}
禁止输出解释。"""


def _config_model(home: str) -> str:
    from agent_gateway.core import config_loader

    path = str(Path(home) / "agent-gateway.yaml")
    previous = os.environ.get("GATEWAY_CONFIG")
    os.environ["GATEWAY_CONFIG"] = path
    try:
        return str(config_loader.value("memory.embedder.model") or "")
    finally:
        if previous is None:
            os.environ.pop("GATEWAY_CONFIG", None)
        else:
            os.environ["GATEWAY_CONFIG"] = previous


def _set_env(home: str, qdrant: str, arm: str, user_id: str = "") -> None:
    os.environ.update(
        {
            "GATEWAY_HOME": home,
            "GATEWAY_CACHE": str(Path(home).parent / "cache"),
            "GATEWAY_CONFIG": str(Path(home) / "agent-gateway.yaml"),
            "QDRANT_PATH": qdrant,
            "PYTHONPATH": str(REPO / "src"),
            "MEMORY_NEURON_ENABLED": "true" if arm == "on" else "false",
            "MEMORY_NEURON_EVAL_FREEZE": "1",
            "RECALL_RERANK": "0",
            "GATEWAY_LANG": "zh-Hans",
            "GATEWAY_USER_ID": user_id
            or os.environ.get("GATEWAY_USER_ID", "default_user"),
        }
    )
    model = _config_model(home)
    if model:
        os.environ["EMBEDDER_MODEL"] = model


def _queries(db: str, limit: int) -> list[dict[str, Any]]:
    from agent_gateway.services.memory import store

    with store.readonly_connect(db) as connection:
        rows = connection.execute(
            "SELECT json_extract(metadata,'$.fact') FROM memory_nodes "
            "WHERE layer='hot' AND status='active' "
            "AND json_extract(metadata,'$.fact') IS NOT NULL "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"query": str(row[0]).strip()[:40], "gold": []}
        for row in rows
        if str(row[0] or "").strip()
    ]


def _load_queries(path: str) -> list[dict[str, Any]]:
    queries: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            data = {"query": line}
        if not isinstance(data, dict):
            data = {"query": line}
        query = str(data.get("query") or "").strip()
        if not query:
            continue
        gold = [str(item) for item in (data.get("gold") or []) if item]
        queries.append({"query": query, "gold": gold})
    return queries


def _context_chars(row: dict[str, Any]) -> int:
    return sum(
        len(str(item.get("content") or ""))
        for key in ("results", "related")
        for item in row.get(key) or []
    )


async def _sample(args: argparse.Namespace) -> dict[str, Any]:
    _set_env(args.home, args.qdrant, args.arm, args.user_id)
    from agent_gateway.services.mcp import server_memory, server_recall_tools

    available = await server_memory.ensure_hot_memory()
    queries = (
        _load_queries(args.queries_file)
        if args.queries_file
        else _queries(args.db, args.limit)
    )
    rows: list[dict[str, Any]] = []
    for query in queries:
        started = time.perf_counter()
        try:
            out = await server_recall_tools._handle_recall(
                {"keywords": [query["query"]], "limit": args.result_limit}
            )
            data = json.loads(out[0].text)
            error = ""
        except Exception as exc:  # noqa: BLE001 - one query must not stop the arm
            data, error = {}, str(exc)[:200]
        rows.append(
            {
                "query": query["query"],
                "gold": query["gold"],
                "arm": args.arm,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "status": data.get("status"),
                "results": data.get("results") or [],
                "related": data.get("related") or [],
                "context_chars": _context_chars(data),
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


def _load(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _best_rank(results: list[dict[str, Any]], gold: list[str]) -> int | None:
    ids = {
        str(item.get("id")): position + 1
        for position, item in enumerate(results)
        if item.get("id")
    }
    ranks = [ids[target] for target in gold if target in ids]
    return min(ranks) if ranks else None


def _metrics(results: list[dict[str, Any]], gold: list[str]) -> dict[str, float]:
    if not gold:
        return {}
    rank = _best_rank(results, gold)
    return {
        "hit@1": 1.0 if rank and rank <= 1 else 0.0,
        "hit@3": 1.0 if rank and rank <= 3 else 0.0,
        "hit@5": 1.0 if rank and rank <= 5 else 0.0,
        "hit@10": 1.0 if rank and rank <= 10 else 0.0,
        "mrr": 1.0 / rank if rank else 0.0,
    }


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [row for row in rows if row.get("gold")]
    if not scored:
        return {"queries": 0}
    keys = ("hit@1", "hit@3", "hit@5", "hit@10", "mrr")
    totals: dict[str, float] = {key: 0.0 for key in keys}
    for row in scored:
        metrics = _metrics(row.get("results") or [], row.get("gold") or [])
        for key in keys:
            totals[key] += metrics[key]
    return {
        "queries": len(scored),
        **{key: round(value / len(scored), 4) for key, value in totals.items()},
    }


def _added_items(base: dict[str, Any], row: dict[str, Any]) -> list[dict[str, Any]]:
    seen = {item.get("id") for item in base.get("related") or []}
    seen |= {item.get("id") for item in base.get("results") or []}
    added: list[dict[str, Any]] = []
    for item in row.get("related") or []:
        if item.get("id") in seen:
            continue
        added.append(
            {
                "query": row["query"],
                "id": item.get("id"),
                "score": item.get("score"),
                "content": str(item.get("content") or ""),
            }
        )
    return added


def _parse_json(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _judge_key(item: dict[str, Any]) -> str:
    return f"{item['query']}\x1f{item['id']}"


def _judge_text(batch: list[dict[str, Any]]) -> str:
    payload = [
        {
            "key": _judge_key(item),
            "query": item["query"],
            "content": item["content"],
        }
        for item in batch
    ]
    return JUDGE_PROMPT + "\n\n" + json.dumps(payload, ensure_ascii=False)


async def _judge(
    added: list[dict[str, Any]],
    *,
    batch_size: int = JUDGE_BATCH,
    max_calls: int = JUDGE_MAX_CALLS,
    concurrency: int = JUDGE_CONCURRENCY,
    timeout: float = 60.0,
) -> dict[str, Any]:
    from agent_gateway.llm import client as llm

    if not added:
        return {"items": 0}
    if not llm.is_configured():
        return {"items": len(added), "skipped": "llm_unavailable"}
    batch_size = max(1, int(batch_size))
    max_calls = max(1, int(max_calls))
    selected = added[: batch_size * max_calls]
    batches = [
        selected[start : start + batch_size]
        for start in range(0, len(selected), batch_size)
    ][:max_calls]
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))

    async def run(
        batch: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], str | None]:
        async with semaphore:
            try:
                raw = await llm.achat(
                    _judge_text(batch),
                    temperature=0.0,
                    timeout=timeout,
                    disable_thinking=True,
                    retry=llm.BACKGROUND_RETRY,
                )
            except Exception:  # noqa: BLE001 - one failed batch must not stop judge
                return batch, None
            return batch, raw

    results = await asyncio.gather(*[run(batch) for batch in batches])
    verdicts: dict[str, str] = {}
    failed_batches = 0
    for batch, raw in results:
        parsed = _parse_json(raw)
        if parsed is None or not isinstance(parsed.get("decisions"), list):
            failed_batches += 1
            continue
        for decision in parsed["decisions"]:
            if not isinstance(decision, dict):
                continue
            key = str(decision.get("key") or "")
            relevance = str(decision.get("relevance") or "")
            if key and relevance in {"strong", "weak", "none"}:
                verdicts[key] = relevance
    counts: dict[str, int] = {"strong": 0, "weak": 0, "none": 0}
    unjudged = 0
    for item in selected:
        verdict = verdicts.get(_judge_key(item))
        if verdict is not None and verdict in counts:
            counts[verdict] += 1
        else:
            unjudged += 1
    judged = sum(counts.values())
    total = len(selected)
    return {
        "items": total,
        **counts,
        "unjudged": unjudged,
        "coverage": round(judged / total, 4) if total else 0.0,
        "failed_batches": failed_batches,
        "strong_rate": round(counts["strong"] / total, 4) if total else 0.0,
        "truncated": len(added) > total,
        "remaining": max(0, len(added) - total),
    }


async def _compare(args: argparse.Namespace) -> int:
    _set_env(args.home, args.qdrant, "on", args.user_id)
    out = Path(args.out)
    off = _load(out / "arm_off.jsonl")
    on = _load(out / "arm_on.jsonl")
    by_query_off: dict[str, dict[str, Any]] = {row["query"]: row for row in off}
    added: list[dict[str, Any]] = []
    for row in on:
        base = by_query_off.get(row["query"]) or {}
        added.extend(_added_items(base, row))
    latencies_on = [row["latency_ms"] for row in on]
    latencies_off = [row["latency_ms"] for row in off]
    report: dict[str, Any] = {
        "queries": len(on),
        "order": args.order,
        "errors": sum(1 for row in on + off if row.get("error")),
        "related_off": sum(len(row.get("related") or []) for row in off),
        "related_on": sum(len(row.get("related") or []) for row in on),
        "added": len(added),
        "primary_off": _aggregate(off),
        "primary_on": _aggregate(on),
        "context_chars_off": sum(int(row.get("context_chars") or 0) for row in off),
        "context_chars_on": sum(int(row.get("context_chars") or 0) for row in on),
        "latency_p50_on": _percentile(latencies_on, 0.5),
        "latency_p95_on": _percentile(latencies_on, 0.95),
        "latency_p50_off": _percentile(latencies_off, 0.5),
        "latency_p95_off": _percentile(latencies_off, 0.95),
    }
    if args.judge:
        report["judge"] = await _judge(
            added,
            batch_size=args.judge_batch,
            max_calls=args.judge_max_calls,
            concurrency=args.judge_concurrency,
            timeout=args.judge_timeout,
        )
    lines = [
        "# 关联臂 A/B 报告",
        "",
        f"- 顺序：{args.order or '未标注'}；查询数：{report['queries']}，错误：{report['errors']}",
        f"- 主结果关闭：{json.dumps(report['primary_off'], ensure_ascii=False)}",
        f"- 主结果开启：{json.dumps(report['primary_on'], ensure_ascii=False)}",
        f"- related 条数：关闭 {report['related_off']} / 开启 {report['related_on']}",
        f"- 关联臂新增：{report['added']} 条",
        f"- 上下文字符：关闭 {report['context_chars_off']} / 开启 {report['context_chars_on']}",
        f"- 延迟 p50/p95：关闭 {report['latency_p50_off']}/{report['latency_p95_off']} ms，"
        f"开启 {report['latency_p50_on']}/{report['latency_p95_on']} ms",
    ]
    if "judge" in report:
        lines.append(f"- 盲审判读：{json.dumps(report['judge'], ensure_ascii=False)}")
    lines += [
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
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--order", default="")
    parser.add_argument("--user-id", default="")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--queries-file", default="")
    parser.add_argument("--result-limit", type=int, default=8)
    parser.add_argument("--judge-batch", type=int, default=JUDGE_BATCH)
    parser.add_argument("--judge-max-calls", type=int, default=JUDGE_MAX_CALLS)
    parser.add_argument("--judge-concurrency", type=int, default=JUDGE_CONCURRENCY)
    parser.add_argument("--judge-timeout", type=float, default=60.0)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.compare:
        return asyncio.run(_compare(args))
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
