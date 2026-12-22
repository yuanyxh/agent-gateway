"""Tests for targeted synapse backfill selection and run tagging."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_gateway.services.memory import network, network_build, store  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "memory_network_backfill", ROOT / "scripts/memory_network_backfill.py"
)
assert spec is not None
assert spec.loader is not None
backfill = importlib.util.module_from_spec(spec)
sys.modules["memory_network_backfill"] = backfill
spec.loader.exec_module(backfill)


class AnchorFilterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self._neuron(
            "ep_aug",
            [("aug1", "2026-08-15T10:00:00+00:00")],
        )
        self._neuron(
            "ep_nov",
            [("nov1", "2026-11-10T10:00:00+00:00")],
        )
        self._neuron(
            "ep_nov_multi",
            [
                ("nov2", "2026-11-12T10:00:00+00:00"),
                ("nov3", "2026-11-13T10:00:00+00:00"),
            ],
        )
        self._neuron(
            "ep_aug_linked",
            [("aug2", "2026-08-20T10:00:00+00:00")],
        )
        self._neuron(
            "ep_other",
            [("other1", "2026-11-20T10:00:00+00:00")],
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO synapses "
                "(from_neuron,to_neuron,weight,created_at,updated_at,status) "
                "VALUES ('ep_aug_linked','ep_other',0.9,'2026-11-21','2026-11-21','active')"
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _neuron(self, neuron_id: str, members: list[tuple[str, str]]) -> None:
        network.ensure_neuron({"neuron_id": neuron_id}, db_path=self.db)
        for memory_id, created_at in members:
            store.upsert_node(
                memory_id,
                layer="hot",
                status="active",
                title=memory_id,
                created_at=created_at,
                metadata={"fact": memory_id},
                db_path=self.db,
            )
            network.upsert_member(neuron_id, memory_id, db_path=self.db)

    def test_filters_isolated_single_member_by_month(self) -> None:
        picked = backfill.anchor_ids(
            self.db,
            only_isolated=True,
            member_max=1,
            months=("2026-08", "2026-11"),
        )
        self.assertEqual(picked, ["ep_aug", "ep_nov"])

    def test_month_filter_narrows_to_one_month(self) -> None:
        picked = backfill.anchor_ids(
            self.db,
            only_isolated=True,
            member_max=1,
            months=("2026-11",),
        )
        self.assertEqual(picked, ["ep_nov"])

    def test_limit_keeps_oldest_first(self) -> None:
        picked = backfill.anchor_ids(
            self.db,
            only_isolated=True,
            member_max=1,
            months=("2026-08", "2026-11"),
            limit=1,
        )
        self.assertEqual(picked, ["ep_aug"])

    def test_only_isolated_without_other_filters(self) -> None:
        picked = backfill.anchor_ids(self.db, only_isolated=True)
        self.assertEqual(picked, ["ep_aug", "ep_nov", "ep_nov_multi"])

    def test_all_groups_respects_limit(self) -> None:
        self.assertEqual(
            backfill.anchor_ids(self.db, all_groups=True, limit=2),
            ["ep_aug", "ep_aug_linked"],
        )

    def test_default_path_is_unchanged(self) -> None:
        self.assertEqual(backfill.anchor_ids(self.db), ["ep_nov_multi"])
        self.assertEqual(
            backfill.anchor_ids(self.db, all_groups=True),
            ["ep_aug", "ep_aug_linked", "ep_nov", "ep_nov_multi", "ep_other"],
        )


class RunTagTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        network.ensure_neuron({"neuron_id": "a"}, db_path=self.db)
        network.ensure_neuron({"neuron_id": "b"}, db_path=self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, run_tag: str = "") -> int:
        return network_build.write_synapses(
            [
                {
                    "left_group": "a",
                    "right_group": "b",
                    "final_weight": 0.8,
                    "relation": "same_task",
                }
            ],
            db_path=self.db,
            run_tag=run_tag,
        )

    def test_run_tag_is_stored(self) -> None:
        self.assertEqual(self._write("pilot-20261207"), 1)
        with store.connect(self.db) as connection:
            raw = connection.execute("SELECT metadata FROM synapses").fetchone()[0]
        metadata = json.loads(raw)
        self.assertEqual(metadata["run"], "pilot-20261207")
        self.assertEqual(metadata["method"], "centroid+llm")

    def test_empty_run_tag_keeps_old_shape(self) -> None:
        self.assertEqual(self._write(), 1)
        with store.connect(self.db) as connection:
            raw = connection.execute("SELECT metadata FROM synapses").fetchone()[0]
        self.assertNotIn("run", json.loads(raw))

    def test_run_tag_survives_untagged_rewrite(self) -> None:
        self.assertEqual(self._write("pilot-20261207"), 1)
        self.assertEqual(self._write(), 1)
        with store.connect(self.db) as connection:
            raw = connection.execute("SELECT metadata FROM synapses").fetchone()[0]
        metadata = json.loads(raw)
        self.assertEqual(metadata["run"], "pilot-20261207")
        self.assertEqual(metadata["method"], "centroid+llm")
