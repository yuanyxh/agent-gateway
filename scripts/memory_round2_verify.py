#!/usr/bin/env python3
"""第二轮改进复验：隔离副本上的四项断言。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _set_env(home: str, cache: str, qdrant: str) -> None:
    os.environ.update(
        {
            "GATEWAY_HOME": home,
            "GATEWAY_CACHE": cache,
            "GATEWAY_CONFIG": str(Path(home) / "agent-gateway.yaml"),
            "QDRANT_PATH": qdrant,
            "PYTHONPATH": str(REPO / "src"),
            "MEMORY_NEURON_ENABLED": "true",
            "RECALL_RERANK": "0",
            "GATEWAY_LANG": "zh-Hans",
            "GATEWAY_USER_ID": "memory-round2-verify",
        }
    )


async def _dry_run_check(
    db: str, qdrant: str, now: datetime, budget_ms: int
) -> dict[str, Any]:
    from agent_gateway.services.memory import consolidate

    graph_before = _sha(Path(db))
    qdrant_before = _manifest(Path(qdrant))
    started = time.perf_counter()
    result = await consolidate.run_weekly(
        now=now, db_path=db, dry_run=True, sample_size=5
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    graph_after = _sha(Path(db))
    qdrant_after = _manifest(Path(qdrant))
    return {
        "ok": graph_before == graph_after and qdrant_before == qdrant_after,
        "elapsed_ms": elapsed_ms,
        "within_budget": elapsed_ms <= budget_ms,
        "graph_before": graph_before,
        "graph_after": graph_after,
        "qdrant_same": qdrant_before == qdrant_after,
        "result": result,
    }


async def _contradiction_check(
    db: str, now: datetime, budget_ms: int
) -> dict[str, Any]:
    from agent_gateway.services.memory import consolidate

    started = time.perf_counter()
    result = await consolidate.detect_contradictions(
        db_path=db, now=now, sample_size=5, dry_run=True
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    if "dry_run" not in result:
        return {
            "ok": False,
            "skipped": True,
            "elapsed_ms": elapsed_ms,
            "result": result,
        }
    return {
        "ok": bool(result.get("dry_run")) and elapsed_ms <= budget_ms,
        "elapsed_ms": elapsed_ms,
        "within_budget": elapsed_ms <= budget_ms,
        "pairs": result.get("pairs"),
        "review_count": len(result.get("review") or []),
    }


async def _archived_check(server_memory: Any) -> dict[str, Any]:
    from agent_gateway.core.runtime_state import get_hot_memory

    hot = get_hot_memory()
    if hot is None:
        return {"ok": False, "skipped": True, "reason": "hot memory unavailable"}
    client = hot.vector_store.client
    collection = hot.vector_store.collection_name
    points, _ = client.scroll(collection_name=collection, limit=200, with_payload=True)
    candidate = next(
        (
            point
            for point in points
            if str((point.payload or {}).get("data") or "").strip()
        ),
        None,
    )
    if candidate is None:
        return {"ok": False, "skipped": True, "reason": "no payload data in hot"}
    node_id = str(candidate.id)
    fact = str(candidate.payload["data"]).strip()
    client.set_payload(
        collection_name=collection, payload={"archived": True}, points=[node_id]
    )
    try:
        from agent_gateway.services.mcp import server_recall_tools

        out = await server_recall_tools._handle_recall(
            {"keywords": [fact[:30]], "limit": 10}
        )
        data = json.loads(out[0].text)
        ids = {item.get("id") for item in data.get("results") or []}
        ids |= {item.get("id") for item in data.get("related") or []}
        return {
            "ok": node_id not in ids,
            "node_id": node_id,
            "returned": sorted(str(value) for value in ids if value),
            "status": data.get("status"),
        }
    finally:
        client.set_payload(
            collection_name=collection, payload={"archived": False}, points=[node_id]
        )


async def _fold_check(
    server_memory: Any, db: str, now: datetime, probe_episode: str = "ep_fold_probe"
) -> dict[str, Any]:
    from agent_gateway.services.memory import consolidate, store

    probe_texts = [
        f"折叠探针 {now.isoformat()} 构建缓存按周清理，避免产物膨胀",
        f"折叠探针 {now.isoformat()} 终端会话恢复依赖 tmux 布局快照",
        f"折叠探针 {now.isoformat()} 检索阈值按嵌入模型自动标定",
    ]
    for text in probe_texts:
        server_memory._write_memory(
            {
                "content": text,
                "context": "第二轮改进复验，验证超预算折叠与 derived_from",
                "generated_by": "consolidation",
                "tags": ["consolidated"],
                "importance": 6,
                "episode_id": probe_episode,
            },
            now.isoformat(),
            db_path=db,
        )
    os.environ["MEMORY_MAX_SUMMARIES"] = "2"
    os.environ["MEMORY_MAX_SUMMARIES_PER_EPISODE"] = "2"
    merged = await consolidate.merge_summaries(db_path=db, now=now)
    with store.connect(db) as connection:
        row = connection.execute(
            "SELECT node_id, json_extract(metadata,'$.level') FROM memory_nodes "
            "WHERE json_extract(metadata,'$.generated_by')='consolidation' "
            "AND json_extract(metadata,'$.level') >= 1 "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not row:
            return {"ok": False, "merged": merged, "reason": "no summaries"}
        node_id, level = str(row[0]), row[1]
        edges = connection.execute(
            "SELECT COUNT(*) FROM memory_edges WHERE from_id=? AND type='derived_from'",
            (node_id,),
        ).fetchone()[0]
        archived = connection.execute(
            "SELECT COUNT(*) FROM memory_edges e JOIN memory_nodes n "
            "ON n.node_id=e.to_id WHERE e.from_id=? AND e.type='derived_from' "
            "AND n.status='archived'",
            (node_id,),
        ).fetchone()[0]
    level_value = int(level) if level is not None else 0
    return {
        "ok": merged > 0 and level_value <= 3 and edges > 0 and archived > 0,
        "merged": merged,
        "node_id": node_id,
        "level": level_value,
        "derived_from": edges,
        "archived_victims": archived,
    }


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    production = Path(
        os.path.expanduser(os.environ.get("GATEWAY_HOME", "~/.config/agent-gateway"))
    ).resolve()
    if Path(args.home).resolve() == production and not args.allow_production:
        raise SystemExit(
            "refusing to write the production home; pass --allow-production"
        )
    _set_env(args.home, args.cache, args.qdrant)
    from agent_gateway.services.mcp import server_memory

    now = datetime.fromisoformat(args.now) if args.now else datetime.now()
    available = await server_memory.ensure_hot_memory()
    report: dict[str, Any] = {
        "sandbox": str(Path(args.home).parent),
        "hot_memory": available,
        "started_at": now.isoformat(),
        "checks": {},
    }
    if not available:
        report["error"] = "hot memory unavailable in sandbox"
        return report
    wanted = {part.strip() for part in args.only.split(",") if part.strip()}

    def want(name: str) -> bool:
        return not wanted or name in wanted

    if want("dry_run_no_write"):
        report["checks"]["dry_run_no_write"] = await _dry_run_check(
            args.db, args.qdrant, now, args.budget_ms
        )
    if want("contradiction_latency"):
        report["checks"]["contradiction_latency"] = await _contradiction_check(
            args.db, now, args.budget_ms
        )
    if want("archived_filtered"):
        report["checks"]["archived_filtered"] = await _archived_check(server_memory)
    if want("summary_fold"):
        report["checks"]["summary_fold"] = await _fold_check(
            server_memory, args.db, now, args.probe_episode
        )
    report["all_ok"] = all(bool(item.get("ok")) for item in report["checks"].values())
    return report


def _render(report: dict[str, Any], path: Path) -> None:
    lines = [
        "# 第二轮改进复验报告",
        "",
        f"- 沙箱：`{report.get('sandbox')}`",
        f"- 开始：{report.get('started_at')}",
        f"- 总体：{'PASS' if report.get('all_ok') else 'FAIL'}",
        "",
        "## 检查项",
        "",
        "| 检查 | 结果 | 关键数据 |",
        "| --- | --- | --- |",
    ]
    for name, item in (report.get("checks") or {}).items():
        detail = json.dumps(item, ensure_ascii=False)[:220]
        lines.append(
            f"| {name} | {'PASS' if item.get('ok') else 'FAIL'} | `{detail}` |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True)
    parser.add_argument("--cache", default="")
    parser.add_argument("--qdrant", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--now", default="")
    parser.add_argument("--only", default="", help="comma separated check names")
    parser.add_argument("--allow-production", action="store_true")
    parser.add_argument("--probe-episode", default="ep_fold_probe")
    parser.add_argument("--budget-ms", type=int, default=60000)
    args = parser.parse_args()
    args.cache = args.cache or str(Path(args.home).parent / "cache")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(_run(args))
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _render(report, out / "report.md")
    print(
        json.dumps(
            {"all_ok": report.get("all_ok"), "checks": report.get("checks")},
            ensure_ascii=False,
        )[:4000]
    )
    return 0 if report.get("all_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
