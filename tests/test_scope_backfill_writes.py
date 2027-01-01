"""Regression tests for scope tagging on activation and merge writes."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.core.principal import tenant_public_scope_id  # noqa: E402
from agent_gateway.services.memory import entity_merge, fact_relevance, strength, store  # noqa: E402

SCOPE = tenant_public_scope_id("local")


class ScopeWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_nodes "
                "(node_id, layer, status, content_hash, created_at, updated_at, owner_scope_id) "
                "VALUES ('node-1', 'hot', 'active', 'h', 't', 't', ?)",
                (SCOPE,),
            )
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reinforce_memory_tags_activation_scope(self) -> None:
        strength.reinforce_memory("node-1", db_path=self.db)
        with sqlite3.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM memory_activation WHERE node_id='node-1'"
            ).fetchone()
        self.assertEqual(row[0] if row else None, SCOPE)

    def test_merge_candidate_tags_scope(self) -> None:
        now = "2026-12-17T10:00:00"
        with store.connect(self.db) as connection:
            for entity_id, name in (("e-1", "Alpha"), ("e-2", "Beta")):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, created_at, updated_at, scope_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (entity_id, name, now, now, SCOPE),
                )
            connection.commit()
        self.assertTrue(
            entity_merge.record_merge_candidate("e-1", "e-2", db_path=self.db)
        )
        with sqlite3.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM entity_merges WHERE source_id='e-1' AND target_id='e-2'"
            ).fetchone()
        self.assertEqual(row[0] if row else None, SCOPE)

    def test_fact_vector_store_tags_scope(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_edges "
                "(edge_id, from_id, to_id, type, predicate, weight, created_at, "
                "metadata, valid_from, supports, contradicts, category, slot, "
                "polarity, confidence, scope_id) "
                "VALUES (7, 'node-1', 'node-1', 'fact', 'rel', 1.0, 't', '{}', "
                "'t', 1, 0, 'other', '', 0.9, 0.9, ?)",
                (SCOPE,),
            )
            connection.commit()
        fact_relevance._store_vectors(
            self.db, [(7, "m", 2, "hash", b"blob", "2027-01-01T00:00:00")]
        )
        with sqlite3.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM fact_embeddings WHERE edge_id=7"
            ).fetchone()
        self.assertEqual(row[0] if row else None, SCOPE)

    def test_reinforce_memory_does_not_guess_scope(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_nodes "
                "(node_id, layer, status, content_hash, created_at, updated_at, "
                "owner_scope_id, visibility_scope_id) "
                "VALUES ('node-2', 'hot', 'active', 'h', 't', 't', '', '')"
            )
            connection.commit()
        strength.reinforce_memory("node-2", db_path=self.db)
        with sqlite3.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM memory_activation WHERE node_id='node-2'"
            ).fetchone()
        self.assertFalse(row[0] if row else None)

    def test_merge_candidate_does_not_guess_scope(self) -> None:
        now = "2026-12-17T10:00:00"
        with store.connect(self.db) as connection:
            for entity_id, name in (("e-3", "Gamma"), ("e-4", "Delta")):
                connection.execute(
                    "INSERT INTO entities "
                    "(entity_id, name, created_at, updated_at, scope_id) "
                    "VALUES (?, ?, ?, ?, '')",
                    (entity_id, name, now, now),
                )
            connection.commit()
        self.assertTrue(
            entity_merge.record_merge_candidate("e-3", "e-4", db_path=self.db)
        )
        with sqlite3.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM entity_merges WHERE source_id='e-3' AND target_id='e-4'"
            ).fetchone()
        self.assertFalse(row[0] if row else None)

    def test_fact_vector_store_does_not_guess_scope(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_edges "
                "(edge_id, from_id, to_id, type, predicate, weight, created_at, "
                "metadata, valid_from, supports, contradicts, category, slot, "
                "polarity, confidence, scope_id) "
                "VALUES (8, 'node-1', 'node-1', 'fact', 'rel', 1.0, 't', '{}', "
                "'t', 1, 0, 'other', '', 0.9, 0.9, '')"
            )
            connection.commit()
        fact_relevance._store_vectors(
            self.db, [(8, "m", 2, "hash", b"blob", "2027-01-01T00:00:00")]
        )
        with sqlite3.connect(self.db) as connection:
            row = connection.execute(
                "SELECT scope_id FROM fact_embeddings WHERE edge_id=8"
            ).fetchone()
        self.assertFalse(row[0] if row else None)


if __name__ == "__main__":
    unittest.main()
