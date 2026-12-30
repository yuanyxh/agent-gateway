"""Tests for persisted fact embeddings and local anchor relevance."""

from __future__ import annotations


import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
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


class FactEmbeddingSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "memory_graph.sqlite")

    def test_v8_database_upgrades_to_current_with_backup(self) -> None:
        with store.connect(self.db):
            pass
        connection = sqlite3.connect(self.db)
        try:
            connection.execute("DROP TABLE fact_embeddings")
            connection.execute("DROP TABLE anchor_summaries")
            connection.execute("PRAGMA user_version=8")
            connection.commit()
        finally:
            connection.close()
        with store.connect(self.db) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = store.table_names(connection)
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertEqual(store.SCHEMA_VERSION, 14)
        self.assertIn("fact_embeddings", tables)
        self.assertIn("anchor_summaries", tables)
        for prefix in ("pre-v9", "pre-v10", "pre-v11", "pre-v12", "pre-v13", "pre-v14"):
            self.assertEqual(
                len(list(Path(self._tmp.name).glob(f"memory_graph.{prefix}-*.sqlite"))),
                1,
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

    def test_dry_run_is_readonly_and_apply_is_idempotent(self) -> None:
        from scripts import backfill_fact_embeddings

        vectors = [
            np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
            np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32),
        ]
        with (
            mock.patch.object(fact_relevance, "_layout", return_value=TEST_LAYOUT),
            mock.patch.object(server_embed, "embed_texts", return_value=vectors),
        ):
            preview = backfill_fact_embeddings.run(self.db, apply=False)
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["total"], 2)
            self.assertEqual(preview["pending"], 2)
            self.assertEqual(preview["embedded"], 0)
            self.assertIsNone(preview["backup"])
            with store.readonly_connect(self.db) as connection:
                count = connection.execute(
                    "SELECT COUNT(*) FROM fact_embeddings"
                ).fetchone()[0]
            self.assertEqual(count, 0)
            applied = backfill_fact_embeddings.run(self.db, apply=True)
            self.assertEqual(applied["embedded"], 2)
            self.assertEqual(applied["failed"], 0)
            self.assertIsNotNone(applied["backup"])
            self.assertTrue(Path(str(applied["backup"])).is_file())
            with store.readonly_connect(self.db) as connection:
                rows = connection.execute(
                    "SELECT edge_id, dims FROM fact_embeddings ORDER BY edge_id"
                ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual({int(row[1]) for row in rows}, {4})
            again = backfill_fact_embeddings.run(self.db, apply=True)
            self.assertEqual(again["pending"], 0)
            self.assertIsNone(again["backup"])

    def test_force_reembeds_existing_rows(self) -> None:
        from scripts import backfill_fact_embeddings

        vectors = [
            np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
            np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32),
        ]
        with (
            mock.patch.object(fact_relevance, "_layout", return_value=TEST_LAYOUT),
            mock.patch.object(
                server_embed,
                "embed_texts",
                side_effect=lambda texts, *_args: vectors[: len(texts)],
            ) as embed,
        ):
            first = backfill_fact_embeddings.run(self.db, apply=True)
            self.assertEqual(first["embedded"], 2)
            forced = backfill_fact_embeddings.run(self.db, apply=True, force=True)
            self.assertEqual(forced["embedded"], 2)
            self.assertEqual(embed.call_count, 2)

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
