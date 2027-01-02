"""Tests for persisted fact embeddings and local anchor relevance."""

from __future__ import annotations


import os
import tempfile
import unittest
from unittest import mock

import numpy as np

from agent_gateway.core import embedder as server_embed
from agent_gateway.core.models import model_spec
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import entities, fact_relevance, store

SLASH_TMP = "/" + "tmp"


EMBEDDER_LAYOUT = StorageLayout.from_config(TenantContext.default_local())
EMBEDDER_DIMS = EMBEDDER_LAYOUT.embedder_dims
EMBEDDER_SPEC = EMBEDDER_LAYOUT.embedder_spec
TEST_LAYOUT = StorageLayout(
    qdrant_path=f"{SLASH_TMP}/fact-test",
    mem0_qdrant_path=f"{SLASH_TMP}/fact-test/mem0",
    model_tag="test",
    cold_collection="test",
    embedder_model="test-model",
    embedder_spec=model_spec("test-model", 4),
    embedder_dims=4,
    fastembed_cache_dir=f"{SLASH_TMP}/fact-cache",
)


class FactEmbeddingBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "memory_graph.sqlite")
        with store.connect(self.db) as connection:
            for fact, evidence in (
                (
                    {
                        "subject": "self",
                        "predicate": "likes",
                        "object": "tea",
                        "category": "preference",
                        "confidence": 0.9,
                        "anchor_worthy": True,
                        "anchor_reason": "stable preference",
                    },
                    "m1",
                ),
                (
                    {
                        "subject": "self",
                        "predicate": "lives_in",
                        "object": "Shanghai",
                        "category": "profile",
                        "confidence": 0.9,
                        "anchor_worthy": True,
                        "anchor_reason": "stable residence",
                    },
                    "m2",
                ),
                (
                    {
                        "subject": "self",
                        "predicate": "mentions",
                        "object": "task",
                        "category": "task_meta",
                        "confidence": 0.5,
                        "anchor_worthy": False,
                        "anchor_reason": "task context",
                    },
                    "m3",
                ),
            ):
                entities.merge_fact(connection, fact, evidence)
            connection.commit()

    def test_model_or_dims_mismatch_reembeds(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "memory_graph.sqlite")
        with store.connect(db):
            pass
        identity = str(EMBEDDER_SPEC.identity)
        vector = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        with (
            mock.patch.object(
                server_embed, "embed_texts", return_value=[vector]
            ) as embed,
        ):
            first = fact_relevance.ensure_vectors(
                db, [(9, "p9 o9")], identity=identity, dims=4
            )
            self.assertEqual(first["stats"]["embedded"], 1)
            with store.connect(db) as connection:
                connection.execute(
                    "UPDATE fact_embeddings SET model='other:4' WHERE edge_id=9"
                )
            second = fact_relevance.ensure_vectors(
                db, [(9, "p9 o9")], identity=identity, dims=4
            )
            self.assertEqual(second["stats"]["embedded"], 1)
            with store.connect(db) as connection:
                connection.execute("UPDATE fact_embeddings SET dims=3 WHERE edge_id=9")
            third = fact_relevance.ensure_vectors(
                db, [(9, "p9 o9")], identity=identity, dims=4
            )
            self.assertEqual(third["stats"]["embedded"], 1)
            self.assertEqual(embed.call_count, 3)


class FactRelevanceDetailsTest(unittest.TestCase):
    def test_selection_log_omits_query_and_fact_text(self) -> None:
        facts = [
            {
                "edge_id": 1,
                "predicate": "likes",
                "object": "secret-object",
                "category": "preference",
                "slot": "",
                "confidence": 0.9,
                "evidence_count": 1,
                "valid_from": "2026-12-01T00:00:00",
            }
        ]
        with (
            mock.patch.object(fact_relevance.rerank, "get_reranker", return_value=None),
            self.assertLogs("server", level="INFO") as logs,
        ):
            fact_relevance.select_relevant(facts, "secret-query", limit=1, meta={})
        joined = "\n".join(logs.output)
        self.assertIn("[anchors] relevance", joined)
        self.assertNotIn("secret-query", joined)
        self.assertNotIn("secret-object", joined)


if __name__ == "__main__":
    unittest.main()
