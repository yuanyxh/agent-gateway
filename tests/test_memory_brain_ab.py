"""Tests for the associative recall A/B helpers."""

import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "memory_brain_ab", ROOT / "scripts/memory_brain_ab.py"
)
assert spec is not None
assert spec.loader is not None
ab = importlib.util.module_from_spec(spec)
sys.modules["memory_brain_ab"] = ab
spec.loader.exec_module(ab)


class MetricsTest(unittest.TestCase):
    def test_rank_two_counts_as_hit_at_three(self) -> None:
        metrics = ab._metrics([{"id": "a"}, {"id": "b"}], ["b"])
        self.assertEqual(metrics["hit@1"], 0.0)
        self.assertEqual(metrics["hit@3"], 1.0)
        self.assertEqual(metrics["mrr"], 0.5)

    def test_missing_gold_yields_zero(self) -> None:
        metrics = ab._metrics([{"id": "a"}], ["b"])
        self.assertEqual(metrics["hit@5"], 0.0)
        self.assertEqual(metrics["mrr"], 0.0)

    def test_aggregate_averages_gold_queries_only(self) -> None:
        rows = [
            {"gold": ["a"], "results": [{"id": "a"}]},
            {"gold": ["b"], "results": [{"id": "x"}, {"id": "b"}]},
            {"gold": [], "results": [{"id": "z"}]},
        ]
        result = ab._aggregate(rows)
        self.assertEqual(result["queries"], 2)
        self.assertEqual(result["hit@1"], 0.5)
        self.assertEqual(result["hit@3"], 1.0)
        self.assertEqual(result["mrr"], 0.75)


class DiffTest(unittest.TestCase):
    def test_added_items_skip_ids_seen_in_off_arm(self) -> None:
        base = {"results": [{"id": "a"}], "related": [{"id": "b"}]}
        row = {
            "query": "q",
            "results": [{"id": "a"}],
            "related": [
                {"id": "b", "score": 0.4, "content": "old"},
                {"id": "c", "score": 0.5, "content": "new"},
            ],
        }
        added = ab._added_items(base, row)
        self.assertEqual([item["id"] for item in added], ["c"])
        self.assertEqual(added[0]["content"], "new")

    def test_context_chars_sums_results_and_related(self) -> None:
        row = {
            "results": [{"content": "abc"}],
            "related": [{"content": "de"}],
        }
        self.assertEqual(ab._context_chars(row), 5)


class QueryFileTest(unittest.TestCase):
    def test_loads_plain_and_gold_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queries.jsonl"
            path.write_text(
                '{"query": "alpha", "gold": ["m1", "m2"]}\n'
                "beta\n\n"
                '{"query": "gamma"}\n',
                encoding="utf-8",
            )
            queries = ab._load_queries(str(path))
        self.assertEqual(
            queries,
            [
                {"query": "alpha", "gold": ["m1", "m2"]},
                {"query": "beta", "gold": []},
                {"query": "gamma", "gold": []},
            ],
        )

    def test_judge_text_keeps_full_content(self) -> None:
        long_text = "x" * 1000
        prompt = ab._judge_text([{"id": "m1", "query": "q", "content": long_text}])
        self.assertIn(long_text, prompt)
        self.assertIn("key", prompt)

    def test_non_dict_json_line_falls_back_to_plain_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queries.jsonl"
            path.write_text("[1, 2]\n", encoding="utf-8")
            self.assertEqual(
                ab._load_queries(str(path)), [{"query": "[1, 2]", "gold": []}]
            )


class JudgeTest(unittest.TestCase):
    def test_same_id_under_two_queries_keeps_both_verdicts(self) -> None:
        added = [
            {"query": "q1", "id": "m1", "score": 0.5, "content": "c1"},
            {"query": "q2", "id": "m1", "score": 0.5, "content": "c2"},
        ]

        async def fake_achat(prompt: str, **kwargs: Any) -> str:
            payload = json.loads(prompt.split("\n\n")[-1])
            decisions = [
                {
                    "key": item["key"],
                    "relevance": "strong" if item["query"] == "q1" else "none",
                }
                for item in payload
            ]
            return json.dumps({"decisions": decisions})

        with (
            mock.patch("agent_gateway.llm.client.is_configured", return_value=True),
            mock.patch(
                "agent_gateway.llm.client.achat",
                new=mock.AsyncMock(side_effect=fake_achat),
            ),
        ):
            result = asyncio.run(ab._judge(added))
        self.assertEqual(result["strong"], 1)
        self.assertEqual(result["none"], 1)
        self.assertEqual(result["strong_rate"], 0.5)


class CompareEnvTest(unittest.TestCase):
    def test_compare_applies_home_and_qdrant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            row = {
                "query": "q",
                "results": [],
                "related": [],
                "latency_ms": 1,
                "context_chars": 0,
            }
            for arm in ("off", "on"):
                (out / f"arm_{arm}.jsonl").write_text(
                    json.dumps(row) + "\n", encoding="utf-8"
                )
            args = types.SimpleNamespace(
                home="h",
                qdrant="q",
                db="d",
                out=tmp,
                order="x",
                user_id="u",
                judge=False,
            )
            with mock.patch.object(ab, "_set_env") as set_env:
                asyncio.run(ab._compare(args))
            set_env.assert_called_once_with("h", "q", "on", "u")


class ConfigModelTest(unittest.TestCase):
    def test_reads_embedder_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent-gateway.yaml"
            path.write_text(
                '{"memory": {"embedder": {"model": "provider/sample-embed"}}}',
                encoding="utf-8",
            )
            self.assertEqual(ab._config_model(tmp), "provider/sample-embed")

    def test_missing_config_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ab._config_model(tmp), "")


if __name__ == "__main__":
    unittest.main()
