"""Tests for anchor embeddings and fuzzy resolution."""

import os
import tempfile
from collections.abc import Sequence
from dataclasses import replace
import unittest
from unittest import mock

import numpy as np

from agent_gateway.core import embedder as server_embed
from agent_gateway.core import models
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import anchors, entities, store
from agent_gateway.services.memory import anchor_embeddings  # noqa: E402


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
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        base = StorageLayout.from_config(TenantContext.default_local())
        self.layout = replace(
            base,
            embedder_model="test-model",
            embedder_spec=models.model_spec("test-model", 2),
            embedder_dims=2,
        )
        layout_patch = mock.patch.object(
            StorageLayout, "from_config", return_value=self.layout
        )
        layout_patch.start()
        self.addCleanup(layout_patch.stop)
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _embed_anchor(self, entity_id: str, vector: Sequence[float]) -> None:
        array = np.asarray(vector, dtype=np.float32)
        with mock.patch.object(server_embed, "embed_texts", return_value=[array]):
            self.assertTrue(
                anchor_embeddings.refresh_anchor_embedding(entity_id, db_path=self.db)
            )

    def test_fuzzy_match_hits_above_floor_and_skips_other_model(self) -> None:
        qinghe = _add_anchor(self.db, "青禾")
        shanghai = _add_anchor(self.db, "上海")
        self._embed_anchor(qinghe, [1.0, 0.0])
        self._embed_anchor(shanghai, [0.0, 1.0])
        query = np.asarray([1.0, 0.0], dtype=np.float32)
        with mock.patch.object(server_embed, "embed_query", return_value=query):
            result = anchors.resolve_anchors(
                "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual([item["entity_id"] for item in result], [qinghe])
        self.assertEqual(result[0]["match_kind"], "fuzzy")
        self.assertEqual(result[0]["score"], 1.0)

        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE anchors SET embedding_model='old-model' WHERE entity_id=?",
                (qinghe,),
            )
        with mock.patch.object(server_embed, "embed_query", return_value=query):
            result = anchors.resolve_anchors(
                "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(result, [])

    def test_fuzzy_below_floor_and_unavailable_embedder(self) -> None:
        qinghe = _add_anchor(self.db, "青禾")
        self._embed_anchor(qinghe, [0.5, 0.8660254])
        query = np.asarray([1.0, 0.0], dtype=np.float32)
        with mock.patch.object(server_embed, "embed_query", return_value=query):
            result = anchors.resolve_anchors(
                "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(result, [])
        with mock.patch.object(server_embed, "embed_query", return_value=None):
            result = anchors.resolve_anchors(
                "青禾", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual([item["match_kind"] for item in result], ["alias"])

    def test_exact_alias_beats_fuzzy_and_fuzzy_fills_remaining(self) -> None:
        qinghe = _add_anchor(self.db, "青禾")
        shanghai = _add_anchor(self.db, "上海")
        self._embed_anchor(qinghe, [1.0, 0.0])
        self._embed_anchor(shanghai, [0.0, 1.0])
        query = np.asarray([1.0, 0.0], dtype=np.float32)
        with mock.patch.object(server_embed, "embed_query", return_value=query):
            result = anchors.resolve_anchors(
                "青禾附近", limit=2, fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(result[0]["entity_id"], qinghe)
        self.assertEqual(result[0]["match_kind"], "alias")
        self.assertEqual([item["entity_id"] for item in result], [qinghe])

    def test_backfill_embeddings_is_idempotent_and_force_recomputes(self) -> None:
        first = _add_anchor(self.db, "青禾")
        second = _add_anchor(self.db, "上海")
        vectors = [
            np.asarray([1.0, 0.0], dtype=np.float32),
            np.asarray([0.0, 1.0], dtype=np.float32),
        ]
        with mock.patch.object(server_embed, "embed_texts", return_value=vectors):
            first_run = anchor_embeddings.backfill_anchor_embeddings(db_path=self.db)
            second_run = anchor_embeddings.backfill_anchor_embeddings(db_path=self.db)
            forced = anchor_embeddings.backfill_anchor_embeddings(
                force=True, db_path=self.db
            )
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

    def test_refresh_keeps_old_embedding_when_embedder_empty(self) -> None:
        anchor_id = _add_anchor(self.db, "青禾")
        with mock.patch.object(server_embed, "embed_texts", return_value=[]):
            self.assertFalse(
                anchor_embeddings.refresh_anchor_embedding(anchor_id, db_path=self.db)
            )
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT embedding FROM anchors WHERE entity_id=?", (anchor_id,)
            ).fetchone()
        self.assertIsNone(row[0])

    def test_refresh_rejects_wrong_dimension_and_warns(self) -> None:
        anchor_id = _add_anchor(self.db, "青禾")
        good = np.asarray([1.0, 0.0], dtype=np.float32)
        self._embed_anchor(anchor_id, good.tolist())
        wrong = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
        with (
            mock.patch.object(server_embed, "embed_texts", return_value=[wrong]),
            mock.patch.object(anchor_embeddings.logger, "warning") as warning,
        ):
            self.assertFalse(
                anchor_embeddings.refresh_anchor_embedding(anchor_id, db_path=self.db)
            )
        warning.assert_called_once()
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT embedding, embedding_model FROM anchors WHERE entity_id=?",
                (anchor_id,),
            ).fetchone()
        self.assertEqual(row[0], good.tobytes())
        self.assertEqual(row[1], "test-model")

    def test_promote_and_alias_add_refresh_embedding_without_loaded_model(self) -> None:
        texts: list[str] = []
        vector = np.asarray([1.0, 0.0], dtype=np.float32)

        def fake_embed(items: list[str], _layout: object = None) -> list[np.ndarray]:
            texts.extend(items)
            return [vector for _ in items]

        with (
            mock.patch.object(server_embed, "embedder_loaded", return_value=False),
            mock.patch.object(server_embed, "embed_texts", side_effect=fake_embed),
        ):
            anchor_id = _add_anchor(self.db, "青禾")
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
                        "entities": [{"name": "青禾", "aliases": ["Qinghe", "青禾区"]}]
                    }
                },
                db_path=self.db,
            )
        self.assertEqual(len(texts), 2)
        self.assertIn("Qinghe", texts[-1])


if __name__ == "__main__":
    unittest.main()
