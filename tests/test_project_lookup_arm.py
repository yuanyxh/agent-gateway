"""Tests for the project-lookup retrieval arm."""

from __future__ import annotations


import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.retrieval.arms.project_lookup import (  # noqa: E402
    ProjectLookupArm,
)
from agent_gateway.services.retrieval.types import ArmResult, Query  # noqa: E402

SLASH_TMP = "/" + "tmp"


TARGET = "agent_gateway.services.graph.tools.tool_project_lookup"

ROWS = [
    {
        "name": "scan",
        "kind": "function",
        "file": "a.py",
        "startLine": 10,
        "endLine": 20,
        "callerCount": 3,
        "topCallers": [{"file": "b.py", "symbol": "run"}],
        "resolver": "treesitter",
    },
    {
        "name": "scan",
        "kind": "method",
        "file": "a.py",
        "startLine": 40,
        "endLine": 45,
        "callerCount": 1,
        "topCallers": [],
        "resolver": "treesitter",
    },
]


class ProjectLookupArmTest(unittest.TestCase):
    def _retrieve(
        self,
        payload: dict[str, object] | None = None,
        side_effect: BaseException | None = None,
    ) -> ArmResult:
        arm = ProjectLookupArm(f"{SLASH_TMP}/project")
        with mock.patch(TARGET, return_value=payload, side_effect=side_effect):
            return arm.retrieve(Query(text="scan"), 10)

    def test_rows_map_to_ranked_items(self) -> None:
        result = self._retrieve({"status": "ok", "results": ROWS})

        self.assertEqual(
            [item.id for item in result.items],
            [
                "project_lookup:a.py:function:scan:10",
                "project_lookup:a.py:method:scan:40",
            ],
        )
        self.assertEqual([item.score for item in result.items], [1.0, 0.5])
        self.assertEqual({item.score_kind for item in result.items}, {"rank"})
        self.assertEqual(result.items[0].locator["end_line"], 20)
        self.assertEqual(result.items[0].extra["caller_count"], 3)
        self.assertEqual(result.items[0].extra["resolver"], "treesitter")

    def test_same_name_in_one_file_keeps_distinct_ids(self) -> None:
        result = self._retrieve({"status": "ok", "results": ROWS})

        self.assertNotEqual(result.items[0].id, result.items[1].id)

    def test_top_callers_omitted_by_default(self) -> None:
        result = self._retrieve({"status": "ok", "results": ROWS})

        for item in result.items:
            self.assertNotIn("top_callers", item.extra)

    def test_top_callers_included_when_requested(self) -> None:
        arm = ProjectLookupArm(f"{SLASH_TMP}/project", include_callers=True)
        with mock.patch(
            TARGET, return_value={"status": "ok", "results": ROWS}
        ) as target:
            result = arm.retrieve(Query(text="scan"), 10)

        target.assert_called_once_with(
            f"{SLASH_TMP}/project", "scan", "", "", 10, include_callers=True
        )
        self.assertEqual(
            result.items[0].extra["top_callers"],
            [{"file": "b.py", "symbol": "run"}],
        )

    def test_lookup_error_becomes_arm_error(self) -> None:
        result = self._retrieve(
            {"status": "error", "error": "graph database not found"}
        )

        self.assertEqual(result.items, [])
        self.assertEqual(result.error, "graph database not found")

    def test_exception_is_isolated(self) -> None:
        result = self._retrieve(side_effect=RuntimeError("nope"))

        self.assertEqual(result.items, [])
        self.assertEqual(result.error, "RuntimeError: nope")


if __name__ == "__main__":
    unittest.main()
