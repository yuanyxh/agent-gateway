#!/usr/bin/env python3
"""Probe a running MCP endpoint with a recall shape matrix.

Each sample runs in several caller shapes (query only, keywords only, both, and
with a project scope) so a regression in one shape is visible in the report.
Samples and their expectations come from a JSON/JSONL fixture, not from code.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import _common  # noqa: E402

DEFAULT_ENDPOINT = "http://127.0.0.1:9011/mcp"
DEFAULT_SAMPLES = Path(__file__).with_name("e2e_recall_shapes_samples.json")


def load_samples(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SystemExit(f"samples fixture not found: {path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        data = json.loads(text)
        rows: list[Any] = data if isinstance(data, list) else data.get("samples", [])
    else:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    samples: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SystemExit(f"sample #{index} must be an object")
        name = str(row.get("name") or f"sample-{index + 1}")
        query = str(row.get("query") or "")
        keywords = [str(item) for item in row.get("keywords") or []]
        project = row.get("project")
        expect = row.get("expect_hit")
        if expect is not None and not isinstance(expect, bool):
            raise SystemExit(f"sample {name}: expect_hit must be true, false or null")
        samples.append(
            {
                "name": name,
                "query": query,
                "keywords": keywords,
                "project": project,
                "expect_hit": expect,
            }
        )
    return samples


def call(endpoint: str, arguments: dict[str, Any], retries: int = 1) -> dict[str, Any]:
    return _common.call_tool(
        endpoint,
        "recall",
        arguments,
        timeout=60,
        retries=retries,
        retry_delay=2.0,
    )


def shapes(sample: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    query = sample["query"]
    keywords = sample["keywords"]
    project = sample["project"]
    # keywords is required by the schema; an empty list is the query-only form.
    out = [
        ("query", {"keywords": [], "query": query, "limit": 5}),
        ("keywords", {"keywords": keywords, "limit": 5}),
        ("both", {"query": query, "keywords": keywords, "limit": 5}),
        ("single", {"keywords": keywords[:1], "limit": 5}),
    ]
    if project:
        out.append(
            (
                "both+project",
                {"query": query, "keywords": keywords, "project": project, "limit": 5},
            )
        )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--samples", type=Path, default=DEFAULT_SAMPLES)
    parser.add_argument("--out", default="")
    parser.add_argument("--label", default="run")
    args = parser.parse_args()

    samples = load_samples(args.samples)
    if not samples:
        raise SystemExit("samples fixture is empty")
    rows: list[dict[str, Any]] = []
    for sample in samples:
        name = sample["name"]
        expect = sample["expect_hit"]
        for shape, arguments in shapes(sample):
            started = time.perf_counter()
            data = call(args.endpoint, arguments)
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            rows.append(
                {
                    "label": args.label,
                    "sample": name,
                    "shape": shape,
                    "expect_hit": expect,
                    "status": data.get("status"),
                    "count": data.get("count"),
                    "floor_fallback_count": data.get("floor_fallback_count"),
                    "rerank_fallback_count": data.get("rerank_fallback_count"),
                    "fallback_count": data.get("fallback_count"),
                    "filtered": data.get("filtered"),
                    "truncated": data.get("truncated"),
                    "ids": [r.get("id") for r in data.get("results") or []],
                    "elapsed_ms": elapsed,
                }
            )
            print(json.dumps(rows[-1], ensure_ascii=False))

    by_shape: defaultdict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "hits": 0, "empty": 0}
    )
    for row in rows:
        bucket = by_shape[row["shape"]]
        bucket["calls"] += 1
        if row["count"]:
            bucket["hits"] += 1
        else:
            bucket["empty"] += 1
    expected = [r for r in rows if r["expect_hit"] is True]
    absent = [r for r in rows if r["expect_hit"] is False]
    summary = {
        "label": args.label,
        "samples": str(args.samples),
        "calls": len(rows),
        "by_shape": {k: dict(v) for k, v in by_shape.items()},
        "expected_hit_rate": round(
            sum(1 for r in expected if r["count"]) / max(1, len(expected)) * 100, 1
        ),
        "absent_hit_rate": round(
            sum(1 for r in absent if r["count"]) / max(1, len(absent)) * 100, 1
        ),
        "expected_samples": len(expected),
        "absent_samples": len(absent),
        "floor_fallback_rows": sum(1 for r in rows if r["floor_fallback_count"]),
        "latency_p50": round(
            statistics.median([r["elapsed_ms"] for r in rows]) if rows else 0, 1
        ),
        "latency_max": max((r["elapsed_ms"] for r in rows), default=0),
    }
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(
                {"summary": summary, "rows": rows}, fh, ensure_ascii=False, indent=2
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
