"""Tests for anchor embeddings and fuzzy resolution."""

import os
import tempfile
import unittest
from unittest import mock

import numpy as np

from agent_gateway.services.memory import anchors, entities, store
from agent_gateway.core import embedder as server_embed


def _add_anchor(db: str, name: str) -> str:
    key = entities.entity_id(name)
    with store.connect(db) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO entities "
            "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
            "VALUES (?, ?, '', '[]', '{}', 't', 't')",
            (key, name),
        )
    anchors.promote_entity(key, explicit=True, db_path=db)
    return key


class AnchorEmbeddingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _embed_anchor(self, entity_id: str, vector) -> None:
        array = np.asarray(vector, dtype=np.float32)
        with (
            mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"),
            mock.patch.object(server_embed, "EMBEDDER_DIMS", array.shape[0]),
            mock.patch.object(server_embed, "embed_texts", return_value=[array]),
        ):
            self.assertTrue(
                anchors.refresh_anchor_embedding(entity_id, db_path=self.db)
            )

    def test_fuzzy_match_hits_above_floor_and_skips_other_model(self):
        longhua = _add_anchor(self.db, "DemoDistrict")
        shanghai = _add_anchor(self.db, "上海")
        self._embed_anchor(longhua, [1.0, 0.0])
        self._embed_anchor(shanghai, [0.0, 1.0])
        query = np.asarray([1.0, 0.0], dtype=np.float32)
        with mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"):
            with mock.patch.object(server_embed, "embed_query", return_value=query):
                result = anchors.resolve_anchors(
                    "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
                )
        self.assertEqual([item["entity_id"] for item in result], [longhua])
        self.assertEqual(result[0]["match_kind"], "fuzzy")
        self.assertEqual(result[0]["score"], 1.0)

        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE anchors SET embedding_model='old-model' WHERE entity_id=?",
                (longhua,),
            )
        with (
            mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"),
            mock.patch.object(server_embed, "embed_query", return_value=query),
        ):
            result = anchors.resolve_anchors(
                "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(result, [])

    def test_fuzzy_below_floor_and_unavailable_embedder(self):
        longhua = _add_anchor(self.db, "DemoDistrict")
        self._embed_anchor(longhua, [0.5, 0.8660254])
        query = np.asarray([1.0, 0.0], dtype=np.float32)
        with (
            mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"),
            mock.patch.object(server_embed, "embed_query", return_value=query),
        ):
            result = anchors.resolve_anchors(
                "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(result, [])
        with mock.patch.object(server_embed, "embed_query", return_value=None):
            result = anchors.resolve_anchors(
                "DemoDistrict", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual([item["match_kind"] for item in result], ["alias"])

    def test_exact_alias_beats_fuzzy_and_fuzzy_fills_remaining(self):
        longhua = _add_anchor(self.db, "DemoDistrict")
        shanghai = _add_anchor(self.db, "上海")
        self._embed_anchor(longhua, [1.0, 0.0])
        self._embed_anchor(shanghai, [0.0, 1.0])
        query = np.asarray([1.0, 0.0], dtype=np.float32)
        with (
            mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"),
            mock.patch.object(server_embed, "embed_query", return_value=query),
        ):
            result = anchors.resolve_anchors(
                "DemoDistrict附近", limit=2, fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(result[0]["entity_id"], longhua)
        self.assertEqual(result[0]["match_kind"], "alias")
        self.assertEqual([item["entity_id"] for item in result], [longhua])

    def test_backfill_embeddings_is_idempotent_and_force_recomputes(self):
        first = _add_anchor(self.db, "DemoDistrict")
        second = _add_anchor(self.db, "上海")
        vectors = [
            np.asarray([1.0, 0.0], dtype=np.float32),
            np.asarray([0.0, 1.0], dtype=np.float32),
        ]
        with (
            mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"),
            mock.patch.object(server_embed, "EMBEDDER_DIMS", 2),
            mock.patch.object(server_embed, "embed_texts", return_value=vectors),
        ):
            first_run = anchors.backfill_anchor_embeddings(db_path=self.db)
            second_run = anchors.backfill_anchor_embeddings(db_path=self.db)
            forced = anchors.backfill_anchor_embeddings(force=True, db_path=self.db)
        self.assertEqual(first_run, {"updated": 2, "skipped": 0, "failed": 0})
        self.assertEqual(second_run, {"updated": 0, "skipped": 2, "failed": 0})
        self.assertEqual(forced["updated"], 2)
        with store.connect(self.db) as connection:
            models = {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT entity_id, embedding_model FROM anchors WHERE implicit=0"
                ).fetchall()
            }
        self.assertEqual(models[first], "test-model")
        self.assertEqual(models[second], "test-model")

    def test_refresh_keeps_old_embedding_when_embedder_empty(self):
        anchor_id = _add_anchor(self.db, "DemoDistrict")
        with mock.patch.object(server_embed, "embed_texts", return_value=[]):
            self.assertFalse(
                anchors.refresh_anchor_embedding(anchor_id, db_path=self.db)
            )
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT embedding FROM anchors WHERE entity_id=?", (anchor_id,)
            ).fetchone()
        self.assertIsNone(row[0])

    def test_promote_and_alias_add_refresh_embedding_without_loaded_model(self):
        texts: list[str] = []
        vector = np.asarray([1.0, 0.0], dtype=np.float32)

        def fake_embed(items):
            texts.extend(items)
            return [vector for _ in items]

        with (
            mock.patch.object(server_embed, "EMBEDDER_MODEL", "test-model"),
            mock.patch.object(server_embed, "embedder_loaded", return_value=False),
            mock.patch.object(server_embed, "embed_texts", side_effect=fake_embed),
        ):
            anchor_id = _add_anchor(self.db, "DemoDistrict")
            self.assertEqual(len(texts), 1)
            with store.connect(self.db) as connection:
                row = connection.execute(
                    "SELECT embedding, embedding_model FROM anchors WHERE entity_id=?",
                    (anchor_id,),
                ).fetchone()
            self.assertIsNotNone(row[0])
            self.assertEqual(row[1], "test-model")
            entities.store_batch(
                {
                    "m1": {
                        "entities": [{"name": "DemoDistrict", "aliases": ["Longhua", "DemoDistrict区"]}]
                    }
                },
                db_path=self.db,
            )
        self.assertEqual(len(texts), 2)
        self.assertIn("Longhua", texts[-1])


if __name__ == "__main__":
    unittest.main()
