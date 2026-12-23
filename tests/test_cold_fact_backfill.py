"""Tests for cold-layer fact backfill from Qdrant content."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

from agent_gateway.services.memory import store

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_cold_fact", ROOT / "scripts" / "backfill_cold_fact.py"
)
assert _SPEC is not None and _SPEC.loader is not None
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)

COLLECTION = "knowledge_base_test"
PID_A = "11111111-1111-4111-8111-111111111111"
PID_B = "22222222-2222-4222-8222-222222222222"
PID_C = "33333333-3333-4333-8333-333333333333"


class ColdFactBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.qdrant = os.path.join(self._tmp.name, "qdrant")
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()
        client = QdrantClient(path=self.qdrant)
        client.create_collection(
            collection_name=COLLECTION,
            vectors_config=qmodels.VectorParams(
                size=2, distance=qmodels.Distance.COSINE
            ),
        )
        client.upsert(
            collection_name=COLLECTION,
            points=[
                qmodels.PointStruct(
                    id=PID_A, vector=[0.1, 0.2], payload={"content": "cold body A"}
                ),
                qmodels.PointStruct(
                    id=PID_B, vector=[0.2, 0.1], payload={"content": "cold body B"}
                ),
            ],
        )
        client.close()
        store.upsert_node(
            "cold:a",
            layer="cold",
            status="active",
            title="A",
            metadata={"point_id": PID_A, "source_memory_ids": []},
            db_path=self.db,
        )
        store.upsert_node(
            "cold:b",
            layer="cold",
            status="active",
            title="B",
            metadata={"point_id": PID_B, "fact": "kept body"},
            db_path=self.db,
        )
        store.upsert_node(
            "cold:c",
            layer="cold",
            status="active",
            title="C",
            metadata={"point_id": PID_C, "source_memory_ids": []},
            db_path=self.db,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fact(self, node_id: str) -> Any:
        node = store.get_node(node_id, db_path=self.db)
        assert node is not None
        metadata = node["metadata"]
        return metadata.get("fact") if isinstance(metadata, dict) else None

    def test_dry_run_reports_without_writing_or_backup(self) -> None:
        summary = backfill.run(self.qdrant, COLLECTION, self.db)
        self.assertFalse(summary["apply"])
        self.assertEqual(summary["to_update"], 1)
        self.assertEqual(summary["already_complete"], 1)
        self.assertEqual(summary["missing_in_qdrant"], 1)
        self.assertEqual(summary["updated"], 0)
        self.assertIsNone(summary["backup"])
        self.assertIsNone(self._fact("cold:a"))
        self.assertEqual(list(Path(self._tmp.name).glob("*.bak-*")), [])

    def test_apply_fills_missing_fact_and_is_idempotent(self) -> None:
        summary = backfill.run(self.qdrant, COLLECTION, self.db, apply=True)
        self.assertEqual(summary["updated"], 1)
        self.assertIsNotNone(summary["backup"])
        self.assertTrue(Path(summary["backup"]).is_file())
        self.assertEqual(self._fact("cold:a"), "cold body A")
        self.assertEqual(self._fact("cold:b"), "kept body")
        self.assertIsNone(self._fact("cold:c"))

        second = backfill.run(self.qdrant, COLLECTION, self.db, apply=True)
        self.assertEqual(second["to_update"], 0)
        self.assertEqual(second["already_complete"], 2)
        self.assertIsNone(second["backup"])


if __name__ == "__main__":
    unittest.main()
