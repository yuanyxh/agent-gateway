"""Tests for the generic retrieval layer: protocols, fusion, gate, tracing."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
os.environ.setdefault("RETRIEVAL_TRACE", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.observability import validate_event
from agent_gateway.core.principal import ScopeFilter
from agent_gateway.core.scope import current_scope_filter
from agent_gateway.services.retrieval import config, trace  # noqa: E402
from agent_gateway.services.retrieval.fusion.score import (  # noqa: E402
    HeatWeightedFusion,
    RRFFusion,
    SignalWeightedFusion,
)
from agent_gateway.services.retrieval.gate.relevance import (  # noqa: E402
    LayerPresenceGate,
    PassThroughGate,
)
from agent_gateway.services.retrieval.gate import calibrate  # noqa: E402
from agent_gateway.services.retrieval.gate.thresholds import floors_for  # noqa: E402
from agent_gateway.services.retrieval.pipeline import Pipeline, Stage  # noqa: E402
from agent_gateway.services.retrieval.rerank import order_by_score  # noqa: E402
from agent_gateway.services.retrieval.text.analyzer import (  # noqa: E402
    detect_language,
    split_terms,
)
from agent_gateway.services.retrieval.types import (  # noqa: E402
    ArmResult,
    Query,
    RetrievedItem,
)


def item(
    id_: str,
    score: float,
    *,
    layer: str = "hot",
    content: str = "",
    extra: dict[str, Any] | None = None,
) -> RetrievedItem:
    return RetrievedItem(
        id=id_,
        kind="memory",
        score=score,
        score_kind="dense",
        content=content,
        layer=layer,
        extra=dict(extra or {}),
    )


class FakeArm:
    fallback_only = False

    def __init__(
        self,
        name: str,
        items: list[RetrievedItem],
        seen: list[str] | None = None,
        fallback_only: bool = False,
        weak: list[RetrievedItem] | None = None,
        stats: dict[str, int] | None = None,
    ) -> None:
        self.name = name
        self._items = items
        self._weak = weak or []
        self._stats = stats or {}
        self.seen = seen if seen is not None else []
        self.fallback_only = fallback_only

    def retrieve(
        self, query: Query, limit: int, filters: dict[str, Any] | None = None
    ) -> ArmResult:
        self.seen.append(query.text)
        return ArmResult(
            name=self.name,
            items=list(self._items),
            weak_items=list(self._weak),
            stats=dict(self._stats),
        )


class StageTest(unittest.TestCase):
    def _pipeline(self, stages: list[Stage]) -> Pipeline:
        return Pipeline(
            name="test",
            arms=[],
            fusion=MaxScoreFusion(),
            gate=LayerPresenceGate(),
            stages=stages,
        )

    def test_tier_below_runs_while_the_limit_is_short(self) -> None:
        seen: list[str] = []
        first = FakeArm("a", [item("x", 0.7)], seen)
        second = FakeArm("b", [item("y", 0.9)], seen)
        pipeline = self._pipeline([Stage("s1", [first]), Stage("s2", [second])])

        out = pipeline.run("q", limit=5)

        self.assertEqual([row["id"] for row in out["results"]], ["y", "x"])
        self.assertEqual(seen, ["q", "q"])

    def test_filled_tier_stops_the_walk(self) -> None:
        seen: list[str] = []
        first = FakeArm("a", [item("x", 0.7), item("z", 0.6)], seen)
        second = FakeArm("b", [item("y", 0.9)], seen)
        pipeline = self._pipeline([Stage("s1", [first]), Stage("s2", [second])])

        out = pipeline.run("q", limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["x", "z"])
        self.assertEqual(seen, ["q"])

    def test_empty_stage_falls_through(self) -> None:
        seen: list[str] = []
        first = FakeArm("a", [], seen)
        second = FakeArm("b", [item("y", 0.9)], seen)
        pipeline = self._pipeline([Stage("s1", [first]), Stage("s2", [second])])

        out = pipeline.run("q", limit=5)

        self.assertEqual([row["id"] for row in out["results"]], ["y"])
        self.assertEqual(seen, ["q", "q"])

    def test_last_resort_tier_is_skipped_when_anything_was_found(self) -> None:
        seen: list[str] = []
        first = FakeArm("a", [item("x", 0.7)], seen)
        second = FakeArm("b", [item("y", 0.9)], seen)
        pipeline = self._pipeline(
            [
                Stage("s1", [first]),
                Stage("s2", [second], only_if_empty=True),
            ]
        )

        out = pipeline.run("q", limit=5)

        self.assertEqual([row["id"] for row in out["results"]], ["x"])
        self.assertEqual(seen, ["q"])


class QueryConstraintTest(unittest.TestCase):
    def _run(
        self,
        items: list[RetrievedItem],
        limit: int = 5,
        fusion: Any = None,
        expander: (
            Callable[
                [Query, list[RetrievedItem], dict[str, Any] | None],
                list[RetrievedItem],
            ]
            | None
        ) = None,
        reranker: Callable[[Query, list[RetrievedItem]], list[RetrievedItem]]
        | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        pipeline = Pipeline(
            name="test",
            arms=[FakeArm("a", items)],
            fusion=fusion or MaxScoreFusion(),
            gate=PassThroughGate(),
            expander=expander,
            reranker=reranker,
            layered=True,
        )
        return pipeline.run_query(Query(text="q", **kwargs), limit=limit)

    def test_filter_keeps_strict_matches_first(self) -> None:
        rows = [
            item("a", 0.9, extra={"project": "p"}),
            item("b", 0.8, extra={"project": "o"}),
            item("c", 0.7),
        ]

        out = self._run(rows, filters={"project": "p"})

        self.assertEqual([row["id"] for row in out["results"]], ["a"])
        self.assertEqual([row["id"] for row in out["candidates"]], ["b", "c"])
        self.assertTrue(
            all(row["reason"] == "filter_miss" for row in out["candidates"])
        )
        self.assertEqual(out["fallback_count"], 0)
        self.assertEqual(out["status"], "ok")

    def test_filter_does_not_pad_when_the_limit_is_full(self) -> None:
        rows = [
            item("a", 0.9, extra={"project": "p"}),
            item("b", 0.8, extra={"project": "o"}),
        ]

        out = self._run(rows, limit=1, filters={"project": "p"})

        self.assertEqual([row["id"] for row in out["results"]], ["a"])
        self.assertEqual(out["fallback_count"], 0)

    def test_filter_accepts_several_allowed_values(self) -> None:
        rows = [
            item("a", 0.9, extra={"language": "zh"}),
            item("b", 0.8, extra={"language": "en"}),
        ]

        out = self._run(rows, limit=1, filters={"language": ["zh", "mixed"]})

        self.assertEqual([row["id"] for row in out["results"]], ["a"])

    def test_boost_reorders_without_touching_score(self) -> None:
        rows = [item("a", 0.030), item("b", 0.028, extra={"task": "t"})]

        out = self._run(rows, boost={"task": "t"})

        self.assertEqual([row["id"] for row in out["results"]], ["b", "a"])
        self.assertEqual(out["results"][0]["score"], 0.028)

    def test_boost_lift_caps_after_three_matches(self) -> None:
        rows = [
            item("a", 0.11),
            item("b", 0.08, extra={key: "v" for key in ("p", "s", "t", "r", "n")}),
        ]

        out = self._run(rows, boost={key: "v" for key in ("p", "s", "t", "r", "n")})

        self.assertEqual([row["id"] for row in out["results"]], ["a", "b"])

    def test_filter_runs_before_the_fused_cut(self) -> None:
        rows = [item(f"n{index}", 0.9 - index * 0.01) for index in range(8)]
        rows.append(item("target", 0.5, extra={"project": "p"}))

        out = self._run(rows, limit=2, filters={"project": "p"})

        self.assertEqual([row["id"] for row in out["results"]], ["target"])
        self.assertEqual(out["filtered"], 8)
        self.assertEqual(out["fallback_count"], 0)
        self.assertEqual(
            [row["id"] for row in out["candidates"]], ["n0", "n1", "n2", "n3"]
        )
        self.assertEqual(out["status"], "ok")

    def test_related_rows_obey_the_constraint(self) -> None:
        def expander(
            query: Query,
            items: list[RetrievedItem],
            filters: dict[str, Any] | None,
        ) -> list[RetrievedItem]:
            return [item("r", 0.8, extra={"project": "o"})]

        out = self._run(
            [item("a", 0.9, extra={"project": "p"})],
            filters={"project": "p"},
            expander=expander,
        )

        self.assertEqual(out["related"], [])

    def test_boost_keeps_the_fusion_rank_key(self) -> None:
        now = datetime.now().isoformat()
        rows = [
            item("a", 0.030, extra={"last_accessed_at": now}),
            item("b", 0.050, extra={"task": "t"}),
        ]

        out = self._run(
            rows,
            fusion=SignalWeightedFusion(recency=1.0),
            boost={"task": "t"},
        )

        self.assertEqual([row["id"] for row in out["results"]], ["a", "b"])

    def test_exposed_dimensions_are_returned(self) -> None:
        out = self._run(
            [item("a", 0.9, extra={"ticket": "PROJ#1", "role": "fact"})],
            expose=("ticket", "role"),
        )

        self.assertEqual(out["results"][0]["ticket"], "PROJ#1")
        self.assertEqual(out["results"][0]["role"], "fact")

    def test_no_constraints_keep_the_fused_order(self) -> None:
        rows = [item("a", 0.02), item("b", 0.03)]

        out = self._run(rows)

        self.assertEqual([row["id"] for row in out["results"]], ["b", "a"])

    def test_padded_rows_become_candidates_without_rerank(self) -> None:
        rows = [
            item("a", 0.9, extra={"project": "o"}),
            item("b", 0.8, extra={"project": "o"}),
            item("c", 0.7, extra={"project": "o"}),
        ]
        seen: list[str] = []

        def rerank(query: Query, items: list[RetrievedItem]) -> list[RetrievedItem]:
            seen.extend(row.id for row in items)
            return list(reversed(items))

        out = self._run(rows, filters={"project": "p"}, reranker=rerank)

        self.assertEqual(seen, [])
        self.assertEqual(out["results"], [])
        self.assertEqual([row["id"] for row in out["candidates"]], ["a", "b", "c"])
        self.assertTrue(
            all(row["reason"] == "filter_miss" for row in out["candidates"])
        )
        self.assertEqual(out["fallback_count"], 0)
        self.assertEqual(out["status"], "candidates_only")

    def test_filter_fallback_survives_a_reranker_that_drops_every_row(self) -> None:
        rows = [
            item("a", 0.9, extra={"project": "o"}),
            item("b", 0.8, extra={"project": "o"}),
        ]

        out = self._run(rows, filters={"project": "p"}, reranker=lambda q, items: [])

        self.assertEqual(out["results"], [])
        self.assertEqual([row["id"] for row in out["candidates"]], ["a", "b"])
        self.assertEqual(out["fallback_count"], 0)
        self.assertEqual(out["status"], "candidates_only")

    def test_strict_rows_stay_ahead_of_padding(self) -> None:
        rows = [
            item("s", 0.9, extra={"project": "p"}),
            item("x", 0.8, extra={"project": "o"}),
            item("y", 0.7, extra={"project": "o"}),
        ]

        def rerank(query: Query, items: list[RetrievedItem]) -> list[RetrievedItem]:
            return list(reversed(items))

        out = self._run(rows, limit=3, filters={"project": "p"}, reranker=rerank)

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertEqual([row["id"] for row in out["candidates"]], ["x", "y"])
        self.assertEqual(out["status"], "ok")


class AutoCalibrateTest(unittest.TestCase):
    def test_self_score_requires_the_record_in_its_own_results(self) -> None:
        def search(probe: str) -> list[tuple[str, float]]:
            return {"甲记忆开头": [("a", 0.8), ("b", 0.5)], "乙记忆开头": [("c", 0.6)]}[
                probe
            ]

        scores = calibrate.self_scores(
            [("a", "甲记忆开头"), ("b", "乙记忆开头")], search
        )

        self.assertEqual(scores, [0.8])

    def test_floor_is_the_median_self_score(self) -> None:
        scores = [0.5 + i * 0.01 for i in range(40)]

        self.assertEqual(calibrate.floor_from_scores(scores), 0.7)

    def test_too_few_probes_yields_no_floor(self) -> None:
        self.assertIsNone(calibrate.floor_from_scores([0.7, 0.8]))

    def test_percentile_picks_expected_index(self) -> None:
        self.assertEqual(calibrate.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5), 3.0)


class AnalyzerTest(unittest.TestCase):
    def test_whitespace_boundaries_are_preserved(self) -> None:
        self.assertEqual(split_terms("RSS 治理 日报"), ["rss", "治理", "日报"])

    def test_connectors_stay_inside_latin_terms(self) -> None:
        self.assertEqual(split_terms("agent-vibe"), ["agent-vibe"])
        self.assertEqual(split_terms("notes:a/b.md"), ["notes:a/b.md"])
        self.assertEqual(split_terms("2026-10-28 RSS"), ["2026-10-28", "rss"])

    def test_language_detection(self) -> None:
        self.assertEqual(detect_language("RSS 日报"), "mixed")
        self.assertEqual(detect_language("日报"), "cjk")
        self.assertEqual(detect_language("rss"), "latin")
        self.assertEqual(detect_language("!!!"), "other")


class MaxScoreFusion:
    """Test double: merge arms by plain score, deduplicated by id."""

    name = "max_score"

    def fuse(self, arms: list[ArmResult], limit: int) -> list[RetrievedItem]:
        merged: dict[str, RetrievedItem] = {}
        for arm in arms:
            for row in arm.items:
                existing = merged.get(row.id)
                if existing is None or row.score > existing.score:
                    merged[row.id] = row
        return sorted(merged.values(), key=lambda i: i.score, reverse=True)[:limit]


class FusionTest(unittest.TestCase):
    def test_max_score_keeps_highest_per_id(self) -> None:
        arms = [
            ArmResult(name="a", items=[item("x", 0.2)]),
            ArmResult(name="b", items=[item("x", 0.7)]),
        ]
        fused = MaxScoreFusion().fuse(arms, limit=5)

        self.assertEqual([(f.id, f.score) for f in fused], [("x", 0.7)])

    def test_heat_weighted_prefers_hotter_item_on_tie(self) -> None:
        cold = item("cold", 0.8)
        hot = item("hot", 0.8)
        hot.extra["heat_score"] = 1.0
        cold.extra["heat_score"] = 0.0

        fused = HeatWeightedFusion().fuse(
            [ArmResult(name="c", items=[cold]), ArmResult(name="h", items=[hot])], 5
        )

        self.assertEqual([f.id for f in fused], ["hot", "cold"])

    def test_rerank_order_drops_non_positive_scores(self) -> None:
        rows = [item("a", 0.9), item("b", 0.8), item("c", 0.7)]

        out = order_by_score([1.0, -0.5, 2.0], rows)

        self.assertEqual([r.id for r in out], ["c", "a"])
        self.assertEqual(out[0].score_kind, "rerank")

    def test_rrf_rewards_agreement_between_lists(self) -> None:
        first = ArmResult(name="a", items=[item("x", 0.9), item("y", 0.8)])
        second = ArmResult(name="b", items=[item("y", 0.4), item("z", 0.3)])

        fused = RRFFusion().fuse([first, second], 5)

        self.assertEqual([f.id for f in fused], ["y", "x", "z"])
        self.assertEqual(fused[0].score_kind, "rrf")


class GateTest(unittest.TestCase):
    def test_layer_presence_matches_legacy_semantics(self) -> None:
        gate = LayerPresenceGate()
        self.assertEqual(gate.judge(Query(text="q"), []).status, "no_match")
        self.assertEqual(
            gate.judge(Query(text="q"), [item("n", 0.55, layer="notes")]).status,
            "weak_match",
        )
        self.assertEqual(gate.judge(Query(text="q"), [item("h", 0.7)]).status, "ok")

    def test_layer_presence_accepts_a_profile_specific_layer(self) -> None:
        gate = LayerPresenceGate(semantic_layers=("lexical_notes",))
        verdict = gate.judge(Query(text="q"), [item("n", 0.55, layer="lexical_notes")])

        self.assertEqual(verdict.status, "ok")
        self.assertEqual(verdict.reason, "semantic_layer_hit")

    def test_unknown_model_gets_provisional_floors(self) -> None:
        from agent_gateway.services.retrieval.gate import thresholds

        floors = floors_for("no_such_model")
        self.assertEqual(floors, thresholds.PROVISIONAL_FLOORS)
        self.assertFalse(thresholds.is_calibrated("no_such_model"))

    def test_override_file_supplies_floors(self) -> None:
        from agent_gateway.services.retrieval.gate import thresholds

        measured = {
            "hot": 0.61,
            "cold": 0.57,
            "expanded": 0.57,
            "notes_coverage": 0.50,
            "notes_semantic": 0.37,
        }
        with mock.patch.object(thresholds, "_override", return_value=measured):
            self.assertTrue(thresholds.is_calibrated("any_model"))
            self.assertEqual(floors_for("any_model"), measured)

    def test_incomplete_override_falls_back_to_provisional(self) -> None:
        from agent_gateway.services.retrieval.gate import thresholds

        self.assertIsNone(thresholds._override("missing_tag"))


class PipelineTest(unittest.TestCase):
    def _pipeline(self, arms: list[Any], gate: Any = None) -> Pipeline:
        return Pipeline(
            name="test",
            arms=arms,
            fusion=MaxScoreFusion(),
            gate=gate or LayerPresenceGate(),
        )

    def test_each_arm_runs_once_per_query(self) -> None:
        seen: list[str] = []
        arm = FakeArm("a", [item("x", 0.7)], seen)
        pipeline = self._pipeline([arm], LayerPresenceGate())

        out = pipeline.run("alpha beta", limit=5)

        self.assertEqual(seen, ["alpha beta"])
        self.assertEqual(out["count"], 1)

    def test_failing_arm_is_isolated(self) -> None:
        class Boom:
            name = "boom"

            def retrieve(
                self,
                query: Query,
                limit: int,
                filters: dict[str, Any] | None = None,
            ) -> None:
                raise RuntimeError("nope")

        pipeline = self._pipeline([Boom(), FakeArm("ok", [item("x", 0.7)])])
        with mock.patch.object(trace, "record") as recorder:
            out = pipeline.run("q", limit=5)

        self.assertEqual(out["status"], "ok")
        self.assertIn("nope", recorder.call_args[0][0]["passes"][0]["arms"][0]["error"])
        self.assertEqual(out["results"][0]["id"], "x")

    def test_failing_arm_is_reported_in_response(self) -> None:
        class Boom:
            name = "boom"

            def retrieve(
                self,
                query: Query,
                limit: int,
                filters: dict[str, Any] | None = None,
            ) -> None:
                raise RuntimeError("nope")

        pipeline = self._pipeline([Boom(), FakeArm("ok", [item("x", 0.7)])])
        with mock.patch.object(trace, "record"):
            out = pipeline.run("q", limit=5)

        self.assertEqual(
            out["errors"],
            [{"pass": "primary", "arm": "boom", "error": "RuntimeError: nope"}],
        )

    def test_successful_arms_report_no_errors(self) -> None:
        pipeline = self._pipeline([FakeArm("a", [item("x", 0.7)])])
        with mock.patch.object(trace, "record"):
            out = pipeline.run("q", limit=5)

        self.assertEqual(out["errors"], [])

    def test_arm_limit_covers_the_caller_limit(self) -> None:
        seen_limits: list[int] = []

        class LimitArm:
            name = "limit"

            def retrieve(
                self,
                query: Query,
                limit: int,
                filters: dict[str, Any] | None = None,
            ) -> ArmResult:
                seen_limits.append(limit)
                return ArmResult(name=self.name, items=[])

        pipeline = self._pipeline([LimitArm()])
        with mock.patch.object(trace, "record"):
            pipeline.run("q", limit=50)

        self.assertEqual(seen_limits, [50])

    def test_pass_through_gate_reports_presence_only(self) -> None:
        gate = PassThroughGate()

        self.assertEqual(gate.judge(Query(text="q"), [item("x", 0.01)]).status, "ok")
        self.assertEqual(gate.judge(Query(text="q"), []).status, "no_match")

    def test_trace_payload_is_recorded(self) -> None:
        pipeline = self._pipeline([FakeArm("a", [item("x", 0.7)])])
        with mock.patch.object(trace, "record") as recorder:
            out = pipeline.run("q", limit=5, tool="recall")

        payload = recorder.call_args[0][0]
        self.assertEqual(payload["tool"], "recall")
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["passes"][0]["arms"][0]["hits"][0]["id"], "x")
        self.assertEqual(payload["returned"][0]["id"], "x")
        self.assertEqual(payload["returned"][0]["score_kind"], "dense")
        self.assertEqual(payload["lead"]["id"], "x")
        self.assertTrue(out["trace_id"].startswith("rt_"))

    def test_trace_latency_times_expand_gate_and_order(self) -> None:
        pipeline = self._pipeline([FakeArm("a", [item("x", 0.7)])])
        with mock.patch.object(trace, "record") as recorder:
            pipeline.run("q", limit=5)

        latency = recorder.call_args[0][0]["latency_ms"]
        for key in ("expand", "gate", "order"):
            self.assertIsInstance(latency[key], float)
            self.assertGreaterEqual(latency[key], 0.0)

    def test_trace_returned_lists_only_delivered_items(self) -> None:
        """Adoption analysis must not credit candidates that were cut by the limit."""
        pipeline = self._pipeline(
            [
                FakeArm(
                    "a",
                    [item("first", 0.9), item("second", 0.8), item("dropped", 0.7)],
                )
            ]
        )
        with mock.patch.object(trace, "record") as recorder:
            pipeline.run("q", limit=2)

        returned = [row["id"] for row in recorder.call_args[0][0]["returned"]]
        self.assertEqual(returned, ["first", "second"])

    def test_semantic_query_runs_a_second_pass_and_rrf_merges_it(self) -> None:
        seen: list[str] = []
        arm = FakeArm("a", [item("x", 0.7)], seen)
        pipeline = self._pipeline([arm])

        with mock.patch.object(trace, "record") as recorder:
            out = pipeline.run_query(
                Query(text="kw1 kw2", language="mixed", semantic_text="a sentence"),
                limit=5,
            )

        self.assertCountEqual(seen, ["kw1 kw2", "a sentence"])
        self.assertEqual(recorder.call_args[0][0]["fusion"], "rrf")
        self.assertNotIn("score_kind", out["results"][0])

    def test_semantic_query_equal_to_keywords_runs_once(self) -> None:
        seen: list[str] = []
        pipeline = self._pipeline([FakeArm("a", [item("x", 0.7)], seen)])

        with mock.patch.object(trace, "record"):
            pipeline.run_query(
                Query(text="same", language="latin", semantic_text="same")
            )

        self.assertEqual(seen, ["same"])

    def _fallback_pipeline(self, arms: list[FakeArm]) -> Pipeline:
        return Pipeline(
            name="test",
            arms=arms,
            fusion=MaxScoreFusion(),
            gate=LayerPresenceGate(),
        )

    def test_lexical_results_dropped_when_semantic_layer_hits(self) -> None:
        arms = [
            FakeArm("dense_hot", [item("h", 0.7, layer="hot")]),
            FakeArm(
                "lexical_notes", [item("n", 0.6, layer="notes")], fallback_only=True
            ),
        ]
        with mock.patch.object(trace, "record"):
            out = self._fallback_pipeline(arms).run("q", limit=5)

        self.assertEqual([row["id"] for row in out["results"]], ["h"])

    def test_lexical_results_survive_without_a_semantic_hit(self) -> None:
        arms = [FakeArm("lexical_notes", [item("n", 0.6, layer="notes")])]
        with mock.patch.object(trace, "record"):
            out = self._fallback_pipeline(arms).run("q", limit=5)

        self.assertEqual([row["id"] for row in out["results"]], ["n"])

    def test_result_shape_omits_diagnostic_fields(self) -> None:
        pipeline = self._pipeline([FakeArm("a", [item("x", 0.7)])])
        with mock.patch.object(trace, "record"):
            out = pipeline.run("q", limit=5)

        row = out["results"][0]
        self.assertNotIn("score_kind", row)
        self.assertNotIn("match_kind", row)
        self.assertEqual(row["id"], "x")
        self.assertIn("content", row)


class QueryVariantTest(unittest.TestCase):
    def _run(self, query: Query, limit: int = 3) -> list[str]:
        arm = FakeArm("a", [])
        pipeline = Pipeline(
            name="t", arms=[arm], fusion=RRFFusion(), gate=LayerPresenceGate()
        )
        pipeline.run_query(query, limit=limit)
        return arm.seen

    def test_each_specific_term_gets_its_own_pass(self) -> None:
        seen = self._run(
            Query(
                text="A B C",
                language="en",
                root_text="A B C",
                terms=("aa", "bbbb", "cccccc", "dd"),
            )
        )

        self.assertCountEqual(seen, ["A B C", "cccccc", "bbbb", "aa"])

    def test_terms_are_skipped_when_the_base_passes_fill_the_limit(self) -> None:
        arm = FakeArm("a", [item("x", 0.9), item("y", 0.8)])
        pipeline = Pipeline(
            name="t", arms=[arm], fusion=RRFFusion(), gate=LayerPresenceGate()
        )
        pipeline.run_query(
            Query(text="A B", language="en", terms=("alpha", "beta")), limit=2
        )

        self.assertEqual(arm.seen, ["A B"])

    def test_term_passes_are_capped_and_skip_duplicates(self) -> None:
        seen = self._run(
            Query(
                text="alpha",
                language="en",
                root_text="alpha",
                terms=("alpha", "beta", "gamma", "delta", "epsilon"),
            )
        )

        self.assertCountEqual(seen, ["alpha", "epsilon", "delta", "gamma"])
        self.assertEqual(len(seen), 4)


class FloorFallbackTest(unittest.TestCase):
    def _run(
        self,
        items: list[RetrievedItem],
        weak: list[RetrievedItem],
        limit: int = 3,
    ) -> dict[str, Any]:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", items, weak=weak)],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            layered=True,
        )
        return pipeline.run_query(Query(text="q", language="en"), limit=limit)

    def test_legacy_profile_still_pads(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9)], weak=[item("w", 0.5)])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=3)

        self.assertEqual([row["id"] for row in out["results"]], ["s", "w"])
        self.assertNotIn("candidates", out)

    def test_weak_rows_become_candidates_and_are_marked(self) -> None:
        out = self._run([item("s", 0.9)], [item("w", 0.5)])

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertEqual([row["id"] for row in out["candidates"]], ["w"])
        self.assertEqual(out["candidates"][0]["reason"], "below_floor")
        self.assertEqual(out["floor_fallback_count"], 0)

    def test_weak_rows_are_candidates_even_when_strict_fills_the_limit(self) -> None:
        out = self._run([item("s", 0.9), item("t", 0.8)], [item("w", 0.5)], limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["s", "t"])
        self.assertEqual([row["id"] for row in out["candidates"]], ["w"])
        self.assertEqual(out["floor_fallback_count"], 0)

    def test_weak_only_result_is_candidates_only(self) -> None:
        out = self._run([], [item("w", 0.5)], limit=2)

        self.assertEqual(out["results"], [])
        self.assertEqual([row["id"] for row in out["candidates"]], ["w"])
        self.assertEqual(out["status"], "candidates_only")
        self.assertEqual(out["floor_fallback_count"], 0)

    def test_promoted_rows_are_counted(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9)], weak=[item("w", 0.5)])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: rows,
            layered=True,
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=3)

        self.assertEqual([row["id"] for row in out["results"]], ["s", "w"])
        self.assertEqual(out["promoted_count"], 1)
        self.assertFalse(out["promoted_lead"])
        self.assertEqual(out["status"], "weak_match")

    def test_promoted_lead_flags_a_filled_first_slot(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [], weak=[item("w", 0.5)])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: rows,
            layered=True,
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["w"])
        self.assertEqual(out["promoted_count"], 1)
        self.assertTrue(out["promoted_lead"])


class RerankFallbackTest(unittest.TestCase):
    def _run(
        self,
        reranker: Callable[[Query, list[RetrievedItem]], list[RetrievedItem]],
        items: list[RetrievedItem],
        limit: int = 2,
    ) -> dict[str, Any]:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", items)],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=reranker,
            layered=True,
        )
        return pipeline.run_query(Query(text="q", language="en"), limit=limit)

    def test_rejecting_everything_returns_empty(self) -> None:
        out = self._run(lambda q, rows: [], [item("s", 0.9), item("u", 0.8)])

        self.assertEqual(out["results"], [])
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["rerank_fallback_count"], 0)
        self.assertEqual(out["status"], "empty")

    def test_term_match_rescues_a_rejected_row(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="memory detail")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="memory", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertTrue(out["results"][0]["rerank_rescued"])
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["status"], "weak_match")

    def test_two_term_query_requires_both_terms(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="报表分组字段")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="memory 分组", language="mixed"), limit=2)

        self.assertEqual(out["results"], [])
        self.assertEqual(out["candidates"], [])

    def test_long_query_does_not_rescue(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="memory group detail")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(
            Query(text="memory group detail missing context", language="en"),
            limit=2,
        )

        self.assertEqual(out["results"], [])
        self.assertEqual(out["candidates"], [])

    def test_lexical_match_survives_reranker_on_long_query(self) -> None:
        lexical = item("s", 0.6, content="wife memory", extra={"lexical_match": True})
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [lexical])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(
            Query(
                text="老婆 妻子 配偶 wife",
                language="mixed",
                root_text="老婆 妻子 配偶 wife",
            ),
            limit=2,
        )

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertTrue(out["results"][0]["rerank_rescued"])
        self.assertEqual(out["status"], "weak_match")

    def test_rescue_coverage_counts_all_terms_without_stopword_filter(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="the memory cache")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="the memory group", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertTrue(out["results"][0]["rerank_rescued"])

    def test_cjk_bigrams_tolerate_one_word_boundary_miss(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="报表按分组统计")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="报表分组", language="cjk"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["s"])

    def test_boost_does_not_lift_rescued_rows_above_ranked(self) -> None:
        ranked = item("a", 0.2, content="unrelated")
        rescued = item("s", 0.7, content="memory detail", extra={"task": "t"})
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [ranked, rescued])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [ranked],
            layered=True,
        )

        out = pipeline.run_query(
            Query(text="memory", language="en", boost={"task": "t"}), limit=2
        )

        self.assertEqual([row["id"] for row in out["results"]], ["a", "s"])

    def test_ascii_terms_match_whole_words(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="memory detail")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="mem", language="en"), limit=2)

        self.assertEqual(out["results"], [])
        self.assertEqual(out["candidates"], [])

    def test_absent_query_does_not_rescue(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9, content="q memory detail")])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="qzx-void-9471", language="en"), limit=2)

        self.assertEqual(out["results"], [])
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["status"], "empty")

    def test_rejected_rows_are_dropped_not_returned(self) -> None:
        arm = FakeArm("a", [item("s", 0.03)], weak=[item("w", 0.5)])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual(out["results"], [])
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["status"], "empty")

    def test_positive_near_miss_is_promoted_to_a_result(self) -> None:
        arm = FakeArm("a", [item("s", 0.03)], weak=[item("w", 0.5)])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [
                replace(row, score=1.5, score_kind="rerank")
                for row in rows
                if row.id == "w"
            ],
            layered=True,
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["w"])
        self.assertEqual(out["results"][0]["promoted_candidate"], "below_floor")
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["status"], "weak_match")

    def test_near_miss_is_reranked_when_strict_is_empty(self) -> None:
        arm = FakeArm("a", [], weak=[item("w", 0.5)])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [replace(row, score=1.5) for row in rows],
            layered=True,
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["w"])
        self.assertEqual(out["results"][0]["promoted_candidate"], "below_floor")
        self.assertEqual(out["status"], "weak_match")

    def test_promoted_near_miss_without_a_free_slot_stays_a_candidate(self) -> None:
        arm = FakeArm("a", [item("s1", 0.9), item("s2", 0.8)], weak=[item("w", 0.5)])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: list(rows),
            layered=True,
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["s1", "s2"])
        self.assertEqual([row["id"] for row in out["candidates"]], ["w"])
        self.assertEqual(out["candidates"][0]["reason"], "below_floor")

    def test_filter_miss_stays_a_candidate_after_a_successful_rerank(self) -> None:
        arm = FakeArm(
            "a",
            [
                item("s", 0.9, extra={"project": "p"}),
                item("f", 0.8, extra={"project": "o"}),
            ],
        )
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: list(rows),
            layered=True,
        )

        out = pipeline.run_query(
            Query(text="q", language="en", filters={"project": "p"}), limit=2
        )

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertEqual([row["id"] for row in out["candidates"]], ["f"])
        self.assertEqual(out["candidates"][0]["reason"], "filter_miss")

    def test_legacy_profile_revives_rejected_strict_rows(self) -> None:
        pipeline = Pipeline(
            name="t",
            arms=[FakeArm("a", [item("s", 0.9), item("u", 0.8)])],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["s", "u"])
        self.assertNotIn("candidates", out)

    def test_partial_drop_keeps_only_accepted_rows(self) -> None:
        out = self._run(lambda q, rows: rows[:1], [item("s", 0.9), item("u", 0.8)])

        self.assertEqual([row["id"] for row in out["results"]], ["s"])
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["rerank_fallback_count"], 0)
        self.assertEqual(out["status"], "ok")


class TraceStatsTest(unittest.TestCase):
    def test_trace_carries_arm_stats_and_fallback_counts(self) -> None:
        captured: list[dict[str, Any]] = []
        arm = FakeArm(
            "a", [item("s", 0.9)], weak=[item("w", 0.5)], stats={"raw": 2, "kept": 1}
        )
        pipeline = Pipeline(
            name="t", arms=[arm], fusion=RRFFusion(), gate=LayerPresenceGate()
        )
        with mock.patch.object(trace, "record", side_effect=captured.append):
            pipeline.run_query(Query(text="q", language="en"), limit=3)

        payload = captured[0]
        self.assertEqual(payload["floor_fallback_count"], 1)
        self.assertEqual(payload["passes"][0]["arms"][0]["stats"]["raw"], 2)

    def test_layered_trace_records_status_and_candidates(self) -> None:
        captured: list[dict[str, Any]] = []
        arm = FakeArm("a", [], weak=[item("w", 0.5)], stats={"raw": 1, "kept": 0})
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            layered=True,
        )
        with mock.patch.object(trace, "record", side_effect=captured.append):
            out = pipeline.run_query(Query(text="q", language="en"), limit=3)

        payload = captured[0]
        self.assertEqual(payload["status"], "candidates_only")
        self.assertEqual(payload["status"], out["status"])
        self.assertEqual(payload["candidate_count"], 1)
        self.assertEqual(payload["candidate_ids"], ["w"])

    def test_layered_trace_counts_rescued_rows(self) -> None:
        captured: list[dict[str, Any]] = []
        arm = FakeArm("a", [item("s", 0.9, content="memory detail")])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [],
            layered=True,
        )
        with mock.patch.object(trace, "record", side_effect=captured.append):
            out = pipeline.run_query(Query(text="memory", language="en"), limit=2)

        self.assertEqual(captured[0]["rerank_rescued_count"], 1)
        self.assertTrue(out["results"][0]["rerank_rescued"])

    def test_layered_trace_records_rejected_and_promoted_rows(self) -> None:
        captured: list[dict[str, Any]] = []
        arm = FakeArm("a", [item("s", 0.9)], weak=[item("w", 0.5)])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            reranker=lambda q, rows: [row for row in rows if row.id == "w"],
            layered=True,
        )
        with mock.patch.object(trace, "record", side_effect=captured.append):
            pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual(captured[0]["rerank_rejected_count"], 1)
        self.assertEqual(captured[0]["rerank_rejected_ids"], ["s"])
        self.assertEqual(captured[0]["promoted_count"], 1)
        self.assertEqual(captured[0]["promoted_ids"], ["w"])
        from agent_gateway.core.identity import current_identity

        self.assertEqual(
            validate_event(
                "retrieval_trace",
                "retrieval_trace",
                {**captured[0], **current_identity()},
            ),
            [],
        )

    def test_layered_trace_status_matches_every_state(self) -> None:
        cases = [
            ([item("s", 0.9)], [], "ok"),
            ([], [item("w", 0.5)], "candidates_only"),
            ([], [], "empty"),
        ]
        for items, weak, expected in cases:
            captured: list[dict[str, Any]] = []
            arm = FakeArm("a", items, weak=weak)
            pipeline = Pipeline(
                name="t",
                arms=[arm],
                fusion=RRFFusion(),
                gate=LayerPresenceGate(),
                layered=True,
            )
            with mock.patch.object(trace, "record", side_effect=captured.append):
                out = pipeline.run_query(Query(text="q", language="en"), limit=3)
            self.assertEqual(captured[0]["status"], expected)
            self.assertEqual(out["status"], expected)

    def test_candidates_carry_only_a_reason(self) -> None:
        arm = FakeArm("a", [item("s", 0.9)], weak=[item("w", 0.5)])
        pipeline = Pipeline(
            name="t",
            arms=[arm],
            fusion=RRFFusion(),
            gate=LayerPresenceGate(),
            layered=True,
        )
        out = pipeline.run_query(Query(text="q", language="en"), limit=3)
        candidate = out["candidates"][0]

        self.assertEqual(candidate["reason"], "below_floor")
        for legacy in ("floor_fallback", "filter_fallback", "rerank_fallback"):
            self.assertNotIn(legacy, candidate)


class PipelineParallelTest(unittest.TestCase):
    def test_same_stage_arms_run_concurrently_and_keep_order(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)

        class BarrierArm(FakeArm):
            def retrieve(
                self,
                query: Query,
                limit: int,
                filters: dict[str, Any] | None = None,
            ) -> ArmResult:
                barrier.wait()
                return super().retrieve(query, limit, filters)

        first = BarrierArm("first", [item("a", 0.9)])
        second = BarrierArm("second", [item("b", 0.8)])
        pipeline = Pipeline(
            name="t",
            arms=[first, second],
            fusion=MaxScoreFusion(),
            gate=PassThroughGate(),
        )

        out = pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual([row["id"] for row in out["results"]], ["a", "b"])

    def test_query_variants_run_concurrently(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)

        class VariantArm(FakeArm):
            def retrieve(
                self,
                query: Query,
                limit: int,
                filters: dict[str, Any] | None = None,
            ) -> ArmResult:
                barrier.wait()
                return ArmResult(
                    name=self.name,
                    items=[item(query.text, 0.9 if query.text == "q" else 0.8)],
                )

        pipeline = Pipeline(
            name="t",
            arms=[VariantArm("a", [])],
            fusion=RRFFusion(),
            gate=PassThroughGate(),
        )

        out = pipeline.run_query(
            Query(text="q", language="en", semantic_text="alternate"),
            limit=2,
        )

        self.assertEqual({row["id"] for row in out["results"]}, {"q", "alternate"})

    def test_scope_filter_reaches_worker_threads(self) -> None:
        filt = ScopeFilter("acme", ("scope:a",), "scope:a")
        captured: list[Any] = []

        class CaptureArm(FakeArm):
            def retrieve(
                self,
                query: Query,
                limit: int,
                filters: dict[str, Any] | None = None,
            ) -> ArmResult:
                captured.append(current_scope_filter())
                return ArmResult(name=self.name, items=[item("a", 0.9)])

        pipeline = Pipeline(
            name="t",
            arms=[CaptureArm("a", []), CaptureArm("b", [])],
            fusion=MaxScoreFusion(),
            gate=PassThroughGate(),
            scope_filter=filt,
        )

        pipeline.run_query(Query(text="q", language="en"), limit=2)

        self.assertEqual(captured, [filt, filt])


class ConfigTest(unittest.TestCase):
    def test_model_tag_is_stable_and_short(self) -> None:
        from agent_gateway.core import models

        self.assertEqual(
            config.model_tag(models.DEFAULT_MODEL_ID),
            models.model_tag(models.DEFAULT_MODEL_ID),
        )
        self.assertEqual(config.model_tag("vendor/sample-embed"), "sampleembed")

    def test_arm_exposes_the_retriever_surface(self) -> None:
        self.assertTrue(callable(FakeArm("a", []).retrieve))


class TraceTest(unittest.TestCase):
    def test_record_and_stats(self) -> None:
        trace.record({"tool": "recall", "status": "ok", "latency_ms": {"total": 5}})
        trace.record(
            {"tool": "recall", "status": "no_match", "latency_ms": {"total": 15}}
        )

        stats = trace.stats()
        self.assertGreaterEqual(stats["samples"], 2)
        self.assertIn("ok", stats["by_status"])
        self.assertIsNotNone(stats["latency_p95"])

    def test_recent_is_bounded(self) -> None:
        for index in range(5):
            trace.record({"tool": "t", "status": "ok", "index": index})
        self.assertLessEqual(len(trace.recent(3)), 3)


if __name__ == "__main__":
    unittest.main()
