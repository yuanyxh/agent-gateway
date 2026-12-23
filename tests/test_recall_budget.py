"""Tests for the recall character budget and one-hop edge expansion."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Awaitable
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp.types import TextContent  # noqa: E402

from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.memory import graph as memory_graph  # noqa: E402
from agent_gateway.services.memory import store as memory_store  # noqa: E402
from agent_gateway.services.retrieval.arms import recall as recall_arm  # noqa: E402
from agent_gateway.services.retrieval.types import RetrievedItem  # noqa: E402


async def _resolve_contents(
    contents: Awaitable[list[TextContent]],
) -> list[TextContent]:
    return await contents


def _out(
    results: list[dict[str, Any]],
    related: list[dict[str, Any]],
    candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "status": "ok",
        "results": results,
        "candidates": candidates or [],
        "related": related,
        "count": len(results),
        "related_count": len(related),
        "trace_id": "t1",
    }


class RecallBudgetTest(unittest.TestCase):
    def _run(self, out: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        pipeline = mock.Mock()
        pipeline.run_query.return_value = out
        with (
            mock.patch.object(
                server_recall_tools, "_build_recall_pipeline", return_value=pipeline
            ),
            mock.patch.object(
                server_memory, "ensure_hot_memory", mock.AsyncMock(return_value=True)
            ),
        ):
            result = asyncio.run(
                _resolve_contents(server_recall_tools._handle_recall(arguments))
            )
        data: dict[str, Any] = json.loads(result[0].text)
        return data

    def test_truncated_primary_results_drop_related(self) -> None:
        out = _out(
            [{"id": "a", "content": "x" * 2000}, {"id": "b", "content": "short"}],
            [{"id": "r", "content": "related"}],
            [{"id": "c", "content": "candidate"}],
        )

        data = self._run(out, {"keywords": ["q"], "max_chars": 600})

        self.assertEqual(len(data["results"]), 1)
        self.assertTrue(data["results"][0]["content_truncated"])
        self.assertEqual(data["related"], [])
        self.assertEqual(data["candidates"], [])
        self.assertTrue(data["truncated"])
        self.assertEqual(data["dropped"]["results"], 1)
        self.assertEqual(data["dropped"]["candidates"], 1)
        self.assertEqual(data["dropped"]["related"], 1)
        self.assertGreater(data["remaining"], 0)
        self.assertTrue(data["truncation_hint"])

    def test_candidates_share_the_remaining_budget(self) -> None:
        out = _out(
            [{"id": "a", "content": "short"}],
            [],
            [{"id": "c1", "content": "c" * 400}, {"id": "c2", "content": "d" * 400}],
        )

        data = self._run(out, {"keywords": ["q"], "max_chars": 700})

        self.assertEqual([row["id"] for row in data["candidates"]], ["c1"])
        self.assertTrue(data["truncated"])
        self.assertEqual(data["dropped"]["candidates"], 1)

    def test_related_rows_use_the_remaining_budget(self) -> None:
        out = _out(
            [{"id": "a", "content": "short"}],
            [{"id": "r", "content": "y" * 2000}],
        )

        data = self._run(out, {"keywords": ["q"], "max_chars": 800})

        self.assertEqual(data["results"][0]["id"], "a")
        self.assertEqual(len(data["related"]), 1)
        self.assertTrue(data["related"][0]["content_truncated"])
        self.assertEqual(data["trace_id"], "t1")

    def test_zero_disables_the_budget(self) -> None:
        out = _out(
            [{"id": "a", "content": "x" * 5000}],
            [{"id": "r", "content": "y" * 5000}],
        )

        data = self._run(out, {"keywords": ["q"], "max_chars": 0})

        self.assertFalse(data["results"][0].get("content_truncated"))
        self.assertEqual(len(data["related"]), 1)
        self.assertFalse(data["truncated"])

    def test_primary_order_is_unchanged(self) -> None:
        out = _out(
            [
                {"id": "first", "content": "a" * 100},
                {"id": "second", "content": "b" * 100},
                {"id": "third", "content": "c" * 100},
            ],
            [],
        )

        data = self._run(out, {"keywords": ["q"], "max_chars": 100000})

        self.assertEqual(
            [row["id"] for row in data["results"]], ["first", "second", "third"]
        )

    def test_promoted_rows_are_not_reinforced(self) -> None:
        out = _out(
            [
                {"id": "confirmed", "content": "a"},
                {
                    "id": "weak",
                    "content": "b",
                    "promoted_candidate": "below_floor",
                },
            ],
            [],
        )
        touched: list[list[dict[str, Any]]] = []
        reinforced: list[list[dict[str, Any]]] = []
        coactivated: list[list[dict[str, Any]]] = []
        with (
            mock.patch.object(
                server_recall_tools,
                "_touch_hot_access",
                side_effect=lambda rows: touched.append(rows),
            ),
            mock.patch.object(server_recall_tools, "memory_strength") as strength,
        ):
            strength.reinforce_after_recall.side_effect = lambda rows: (
                reinforced.append(rows)
            )
            strength.coactivate_recalled.side_effect = lambda rows: coactivated.append(
                rows
            )
            data = self._run(out, {"keywords": ["q"], "max_chars": 100000})

        self.assertEqual([row["id"] for row in data["results"]], ["confirmed", "weak"])
        self.assertEqual(
            [[row["id"] for row in rows] for rows in touched], [["confirmed"]]
        )
        self.assertEqual(
            [[row["id"] for row in rows] for rows in reinforced], [["confirmed"]]
        )
        self.assertEqual(
            [[row["id"] for row in rows] for rows in coactivated], [["confirmed"]]
        )


class EdgeExpansionTest(unittest.TestCase):
    def test_neighbour_is_labelled_with_its_edge_type(self) -> None:
        item = RetrievedItem(
            id="h1", kind="memory", score=0.8, score_kind="dense", layer="hot"
        )
        edge = {"from_id": "h2", "to_id": "h1", "type": "supersedes"}

        with (
            mock.patch.object(memory_graph, "neighbors", return_value=[edge]),
            mock.patch.object(
                memory_store,
                "get_nodes",
                return_value={"h2": {"node_id": "h2", "layer": "hot", "metadata": {}}},
            ),
            mock.patch.object(
                recall_arm,
                "_hot_points",
                return_value={
                    "h2": {
                        "vector": [1.0, 0.0],
                        "content": "previous version",
                        "heat_score": 1.0,
                        "episode_id": "",
                    }
                },
            ),
            mock.patch.object(recall_arm, "_cold_points", return_value={}),
        ):
            expanded = recall_arm._expand_edges([item], [1.0, 0.0], 0.5)

        self.assertEqual(len(expanded), 1)
        self.assertEqual(expanded[0].id, "h2")
        self.assertEqual(expanded[0].extra["edge"], "supersedes")
        self.assertEqual(expanded[0].content, "previous version")

    def test_below_floor_neighbours_are_dropped(self) -> None:
        item = RetrievedItem(
            id="h1", kind="memory", score=0.8, score_kind="dense", layer="hot"
        )
        edge = {"from_id": "h1", "to_id": "h2", "type": "relates"}

        with (
            mock.patch.object(memory_graph, "neighbors", return_value=[edge]),
            mock.patch.object(
                memory_store,
                "get_nodes",
                return_value={"h2": {"node_id": "h2", "layer": "hot", "metadata": {}}},
            ),
            mock.patch.object(
                recall_arm,
                "_hot_points",
                return_value={
                    "h2": {
                        "vector": [0.0, 1.0],
                        "content": "unrelated",
                        "heat_score": 1.0,
                        "episode_id": "",
                    }
                },
            ),
            mock.patch.object(recall_arm, "_cold_points", return_value={}),
        ):
            expanded = recall_arm._expand_edges([item], [1.0, 0.0], 0.5)

        self.assertEqual(expanded, [])

    def test_missing_query_vector_keeps_the_primary_order(self) -> None:
        item = RetrievedItem(
            id="h1", kind="memory", score=0.8, score_kind="dense", layer="hot"
        )

        self.assertEqual(recall_arm._expand_edges([item], None, 0.5), [])


if __name__ == "__main__":
    unittest.main()
