#!/usr/bin/env python3
"""归档迁出评估：只读统计归档占比与收益，不做迁出。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _ratio(part: int, total: int) -> float:
    return round(part / total, 4) if total else 0.0


def assess(db: str, *, threshold: float | None = None) -> dict[str, Any]:
    from agent_gateway.services.memory import store

    with store.readonly_connect(db) as connection:
        total = connection.execute("SELECT COUNT(*) FROM memory_nodes").fetchone()[0]
        hot_active = connection.execute(
            "SELECT COUNT(*) FROM memory_nodes WHERE layer='hot' AND status='active'"
        ).fetchone()[0]
        archived = connection.execute(
            "SELECT COUNT(*) FROM memory_nodes WHERE status='archived'"
        ).fetchone()[0]
        archived_hot = connection.execute(
            "SELECT COUNT(*) FROM memory_nodes WHERE layer='hot' AND status='archived'"
        ).fetchone()[0]
        hot_total = connection.execute(
            "SELECT COUNT(*) FROM memory_nodes WHERE layer='hot'"
        ).fetchone()[0]
    hot_ratio = _ratio(archived_hot, hot_total)
    return {
        "nodes_total": total,
        "hot_active": hot_active,
        "hot_total": hot_total,
        "archived_total": archived,
        "archived_hot": archived_hot,
        "archived_hot_ratio": hot_ratio,
        "active_ratio": _ratio(hot_active, hot_total),
        "recommended_threshold": threshold,
        "estimated_candidate_reduction": hot_ratio,
    }


def _render(result: dict[str, Any], path: Path) -> None:
    lines = [
        "# 归档迁出评估",
        "",
        f"- 图库节点：{result['nodes_total']}，热层 {result['hot_total']}（活跃 {result['hot_active']}）",
        f"- 已归档：{result['archived_total']}，其中热层 {result['archived_hot']}",
        f"- 热层归档占比：{result['archived_hot_ratio']}",
        f"- 迁出后热层候选池可减少：约 {result['estimated_candidate_reduction']}",
        f"- 触发阈值（调用方提供）：{result['recommended_threshold']}",
        "",
        "## 说明",
        "",
        "- 口径：以图库 `memory_nodes.status='archived'` 统计；热层 mem0 payload 的 `archived` 字段未单独读取。",
        "- 本轮只评估，不复制、不删除、不修改热层。",
        "- 是否迁出由调用方结合阈值与恢复成本决定。",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--threshold", type=float, required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    result = assess(args.db, threshold=args.threshold)
    (out / "assess.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _render(result, out / "report.md")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
