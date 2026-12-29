"""Config-driven anchor relevance weights, thresholds and limits."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config, config_loader, config_schema
from agent_gateway.services.memory import fact_relevance
from agent_gateway.services.retrieval import rerank


class AnchorRelevanceConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        config_loader.reset_cache()
        self._env = mock.patch.dict(
            os.environ,
            {"GATEWAY_HOME": str(self.root), "GATEWAY_CONFIG": ""},
            clear=False,
        )
        self._env.start()
        for key in config._YAML_FALLBACKS:
            os.environ.pop(key, None)
        self.addCleanup(self._env.stop)
        self.addCleanup(config_loader.reset_cache)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, text: str) -> None:
        (self.root / "agent-gateway.yaml").write_text(text, encoding="utf-8")
        config_loader.reset_cache()

    def test_defaults_are_registered_gateway_keys(self) -> None:
        values = config.memory_anchors_relevance()
        keys = config_schema.CONFIG_KEYS
        expected = {
            "memory.anchors.relevance.lexicalWeight": values.lexical_weight,
            "memory.anchors.relevance.vectorWeight": values.vector_weight,
            "memory.anchors.relevance.profileWeight": values.profile_weight,
            "memory.anchors.relevance.coreBoost": values.core_boost,
            "memory.anchors.relevance.coreSlots": list(values.core_slots),
            "memory.anchors.relevance.coreDirectLimit": values.core_direct_limit,
            "memory.anchors.relevance.maxCandidates": values.max_candidates,
            "memory.anchors.relevance.embedBatch": values.embed_batch,
            "memory.anchors.relevance.sqliteChunk": values.sqlite_chunk,
        }
        for path, value in expected.items():
            with self.subTest(path=path):
                self.assertIn(path, keys)
                self.assertEqual(keys[path]["owner"], "gateway")
                self.assertEqual(keys[path]["default"], value)
        self.assertEqual(values.core_slots, ())
        self.assertEqual(
            keys["retrieval.rerank.minScore"]["default"], rerank.min_score()
        )

    def test_yaml_overrides_weights_slots_and_limits(self) -> None:
        self._write(
            "memory:\n"
            "  anchors:\n"
            "    relevance:\n"
            "      lexicalWeight: 0.1\n"
            "      vectorWeight: 0.2\n"
            "      profileWeight: 0.3\n"
            "      coreBoost: 0.4\n"
            "      coreSlots: [Primary, SECONDARY]\n"
            "      coreDirectLimit: 5\n"
            "      maxCandidates: 12\n"
            "      embedBatch: 8\n"
            "      sqliteChunk: 7\n"
            "retrieval:\n"
            "  rerank:\n"
            "    minScore: -1.5\n"
        )
        values = config.memory_anchors_relevance()
        self.assertAlmostEqual(values.lexical_weight, 0.1)
        self.assertAlmostEqual(values.vector_weight, 0.2)
        self.assertAlmostEqual(values.profile_weight, 0.3)
        self.assertAlmostEqual(values.core_boost, 0.4)
        self.assertEqual(values.core_slots, ("primary", "secondary"))
        self.assertEqual(values.core_direct_limit, 5)
        self.assertEqual(values.max_candidates, 12)
        self.assertEqual(values.embed_batch, 8)
        self.assertEqual(values.sqlite_chunk, 7)
        self.assertAlmostEqual(rerank.min_score(), -1.5)

    def test_invalid_values_clamp_to_safe_bounds(self) -> None:
        self._write(
            "memory:\n"
            "  anchors:\n"
            "    relevance:\n"
            "      lexicalWeight: -2\n"
            "      coreSlots: ''\n"
            "      coreDirectLimit: -1\n"
            "      maxCandidates: 0\n"
            "      embedBatch: 0\n"
            "      sqliteChunk: 0\n"
        )
        values = config.memory_anchors_relevance()
        self.assertEqual(values.lexical_weight, 0.0)
        self.assertEqual(values.core_slots, ())
        self.assertEqual(values.core_direct_limit, 0)
        self.assertEqual(values.max_candidates, 1)
        self.assertEqual(values.embed_batch, 1)
        self.assertEqual(values.sqlite_chunk, 1)

    def test_core_slots_are_opt_in(self) -> None:
        facts = [
            {
                "edge_id": index,
                "predicate": f"p{index}",
                "object": f"o{index}",
                "category": "profile",
                "slot": "residence" if index == 1 else "",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            }
            for index in range(1, 4)
        ]
        with mock.patch.object(rerank, "get_reranker", return_value=None):
            selected, _degraded = fact_relevance.select_relevant(
                facts, "o3", limit=1, meta={}
            )
        self.assertEqual([item["edge_id"] for item in selected], [3])

    def test_configured_weights_and_candidate_limit_change_selection(self) -> None:
        self._write(
            "memory:\n"
            "  anchors:\n"
            "    relevance:\n"
            "      lexicalWeight: 0\n"
            "      vectorWeight: 0\n"
            "      profileWeight: 1\n"
            "      coreDirectLimit: 0\n"
            "      maxCandidates: 2\n"
        )
        facts = [
            {
                "edge_id": index,
                "predicate": f"p{index}",
                "object": f"o{index}",
                "category": "profile",
                "slot": "",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            }
            for index in range(1, 4)
        ]
        meta: dict[str, object] = {}
        with mock.patch.object(rerank, "get_reranker", return_value=None):
            selected, degraded = fact_relevance.select_relevant(
                facts, "o3", limit=3, meta=meta
            )
        self.assertTrue(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2])
        relevance = meta["relevance"]
        assert isinstance(relevance, dict)
        self.assertEqual(relevance["pool_size"], 2)
        self.assertEqual(relevance["items"][0]["pre"], 1.0)
        self.assertEqual(meta["candidates_remaining"], 1)

    def test_configured_rerank_min_score_filters_candidates(self) -> None:
        self._write("retrieval:\n  rerank:\n    minScore: 1.0\n")

        class _FakeReranker:
            def score_pairs(self, _query: str, texts: list[str]) -> list[float]:
                return [0.5 if "p1 " in text else 2.0 for text in texts]

        facts = [
            {
                "edge_id": index,
                "predicate": f"p{index}",
                "object": f"o{index}",
                "category": "profile",
                "slot": "",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            }
            for index in range(1, 3)
        ]
        meta: dict[str, object] = {}
        with mock.patch.object(rerank, "get_reranker", return_value=_FakeReranker()):
            selected, degraded = fact_relevance.select_relevant(
                facts, "o1", limit=2, meta=meta
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [2])
        self.assertEqual(meta["relevance_filtered"], 1)


if __name__ == "__main__":
    unittest.main()
