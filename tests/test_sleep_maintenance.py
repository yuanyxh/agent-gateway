"""Sleep maintenance phase tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import store
from agent_gateway.services.sleep import maintenance as sleep_maint
from agent_gateway.services.storage import wiki as wiki_layout


class SleepMaintenanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("acme", "alice", str(self.root))
        self._bind = bind_tenant_context(self.ctx)
        self._bind.__enter__()
        self.addCleanup(self._bind.__exit__, None, None, None)
        self._notes = mock.patch.object(
            wiki_layout, "notes_dir", return_value=str(self.root)
        )
        self._notes.start()
        self.addCleanup(self._notes.stop)
        self.db = str(self.root / "memory_graph.sqlite")
        self.params = {"db_path": self.db, "now": "2026-12-31T00:00:00"}

    def _node(self, node_id: str) -> None:
        store.upsert_node(
            node_id,
            layer="hot",
            status="active",
            content_hash_value=node_id,
            title=node_id,
            created_at="2020-01-01T00:00:00",
            updated_at="2020-01-01T00:00:00",
            metadata={"data": node_id},
            owner_scope_id=self.ctx.tenant_id,
            visibility_scope_id=self.ctx.tenant_id,
        )

    def test_provenance_repair_fixes_invalid_metadata(self) -> None:
        self._node("n1")
        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE memory_nodes SET metadata=NULL WHERE node_id='n1'"
            )
        preview = sleep_maint.phase_provenance_repair(
            self.params, dry_run=True, context=self.ctx
        )
        self.assertEqual(preview, {"repaired": 0, "found": 1})
        applied = sleep_maint.phase_provenance_repair(
            self.params, dry_run=False, context=self.ctx
        )
        self.assertEqual(applied, {"repaired": 1, "found": 1})
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT metadata FROM memory_nodes WHERE node_id='n1'"
            ).fetchone()
        self.assertEqual(row[0], "{}")

    def test_dangling_repair_removes_orphan_edges(self) -> None:
        self._node("n1")
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
                "VALUES ('n1', 'missing', 'related', '2020-01-01')"
            )
        preview = sleep_maint.phase_dangling_repair(
            self.params, dry_run=True, context=self.ctx
        )
        self.assertEqual(preview, {"removed": 0, "found": 1})
        applied = sleep_maint.phase_dangling_repair(
            self.params, dry_run=False, context=self.ctx
        )
        self.assertEqual(applied, {"removed": 1, "found": 1})
        with store.connect(self.db) as connection:
            count = connection.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[
                0
            ]
        self.assertEqual(count, 0)

    def test_weak_prune_archives_stale_synapses(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO synapses (from_neuron, to_neuron, weight, base_weight, "
                "created_at, updated_at, last_activated_at) "
                "VALUES ('a', 'b', 0.01, 0.01, '2020-01-01', '2020-01-01', '2020-01-01')"
            )
        preview = sleep_maint.phase_weak_prune(
            self.params, dry_run=True, context=self.ctx
        )
        self.assertEqual(preview["result"], 1)
        applied = sleep_maint.phase_weak_prune(
            self.params, dry_run=False, context=self.ctx
        )
        self.assertEqual(applied["result"], 1)
        with store.connect(self.db) as connection:
            status = connection.execute("SELECT status FROM synapses").fetchone()[0]
        self.assertEqual(status, "archived")

    def test_score_normalize_and_index_rebuild(self) -> None:
        normalized = sleep_maint.phase_score_normalize(
            self.params, dry_run=False, context=self.ctx
        )
        self.assertIn("changed", normalized["result"])
        index = sleep_maint.phase_index_rebuild(
            self.params, dry_run=False, context=self.ctx
        )
        self.assertEqual(index["integrity"], "ok")

    def test_cache_cleanup_moves_corrupt_files_to_trash(self) -> None:
        cache = self.root / "wiki" / ".wiki-cache"
        cache.mkdir(parents=True)
        (cache / "claims.jsonl.corrupt-1").write_text("{bad", encoding="utf-8")
        (cache / "tmp.tmp").write_text("tmp", encoding="utf-8")
        (cache / "claims.jsonl").write_text("{}\n", encoding="utf-8")
        trash = self.root / "trash"
        with mock.patch(
            "agent_gateway.services.sleep.maintenance.trash_dir", return_value=trash
        ):
            preview = sleep_maint.phase_cache_cleanup(
                self.params, dry_run=True, context=self.ctx
            )
            self.assertEqual(preview, {"removed": 0, "found": 2})
            applied = sleep_maint.phase_cache_cleanup(
                self.params, dry_run=False, context=self.ctx
            )
            self.assertEqual(applied, {"removed": 2, "found": 2})
        self.assertEqual([path.name for path in cache.iterdir()], ["claims.jsonl"])
        self.assertEqual(len(list((trash / "maintenance-cache-cleanup").iterdir())), 2)

    def test_weekly_phases_respect_neuron_maintenance_switch(self) -> None:
        with (
            mock.patch(
                "agent_gateway.core.config.memory_neuron_enabled", return_value=False
            ),
            mock.patch(
                "agent_gateway.core.config.memory_neuron_maintenance_enabled",
                return_value=True,
            ),
        ):
            self.assertEqual(
                sleep_maint.phase_weak_prune(
                    self.params, dry_run=False, context=self.ctx
                ),
                {"skipped": "maintenance_disabled"},
            )
            self.assertEqual(
                sleep_maint.phase_score_normalize(
                    self.params, dry_run=False, context=self.ctx
                ),
                {"skipped": "maintenance_disabled"},
            )
            self.assertEqual(
                sleep_maint.phase_decay(self.params, dry_run=False, context=self.ctx),
                {"skipped": "maintenance_disabled"},
            )
            cleaned = sleep_maint.phase_orphan_cleanup(
                self.params, dry_run=False, context=self.ctx
            )
            self.assertEqual(cleaned["purged"], 0)
            self.assertEqual(cleaned["capped"], 0)

    def test_orphan_cleanup_contradiction_seal_and_decay(self) -> None:
        cleaned = sleep_maint.phase_orphan_cleanup(
            self.params, dry_run=True, context=self.ctx
        )
        self.assertEqual(
            set(cleaned), {"archived", "purged", "capped", "unreferenced_entities"}
        )
        sealed = sleep_maint.phase_contradiction_seal(
            self.params, dry_run=True, context=self.ctx
        )
        self.assertIn("result", sealed)
        decayed = sleep_maint.phase_decay(self.params, dry_run=True, context=self.ctx)
        self.assertEqual(decayed, {"skipped": "dry_run"})
        with mock.patch(
            "agent_gateway.core.config.memory_neuron_maintenance_enabled",
            return_value=False,
        ):
            disabled = sleep_maint.phase_decay(
                self.params, dry_run=False, context=self.ctx
            )
        self.assertEqual(disabled, {"skipped": "maintenance_disabled"})


if __name__ == "__main__":
    unittest.main()
