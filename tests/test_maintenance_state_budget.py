"""State size guards for maintenance phase results."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.maintenance.adapters import daily
from agent_gateway.services.maintenance.state import (
    MAX_SNAPSHOT_BYTES,
    MaintenanceState,
    read_state,
    write_state,
)
from agent_gateway.services.memory import consolidate


class MaintenanceStateBudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("acme", "alice", str(self.root))
        bound = bind_tenant_context(self.ctx)
        bound.__enter__()
        self.addCleanup(bound.__exit__, None, None, None)

    def test_relation_sample_omits_rows_from_result(self) -> None:
        sample = {
            "pairs": [("a", "b", 0.9)],
            "edges": 1,
            "clusters": [["a", "b"]],
            "rows": {"a": {"vector": [0.1] * 128}},
        }
        with mock.patch.object(consolidate, "sample_relations", return_value=sample):
            result = daily.phase_relation_sample({}, dry_run=False, context=self.ctx)
        self.assertNotIn("rows", result)
        self.assertEqual(result["pairs"], sample["pairs"])
        self.assertEqual(result["clusters"], sample["clusters"])

    def test_write_state_bounds_large_phase_result(self) -> None:
        state = MaintenanceState(
            adapter="daily",
            cursor="6",
            status="partial",
            report={
                "adapter": "daily",
                "status": "partial",
                "phases": [
                    {
                        "phase": "relation_sample",
                        "status": "ok",
                        "result": {"rows": "x" * (MAX_SNAPSHOT_BYTES * 2)},
                    }
                ],
                "next_cursor": "6",
                "truncated": False,
            },
        )
        write_state(state, context=self.ctx)
        path = self.root / "maintenance" / "daily-state.json"
        self.assertLessEqual(path.stat().st_size, MAX_SNAPSHOT_BYTES)
        saved = read_state("daily", context=self.ctx)
        report = saved.report or {}
        self.assertEqual(saved.cursor, "6")
        self.assertTrue(report["truncated"])
        self.assertEqual(report["result_truncated_phases"], ["relation_sample"])
        phase_result = report["phases"][0]["result"]
        self.assertTrue(phase_result["result_omitted"])
        self.assertNotIn("truncated", phase_result)
        from agent_gateway.services.maintenance import protocol
        from agent_gateway.services.maintenance.runner import _resume_offset

        self.assertEqual(_resume_offset(protocol.adapter_spec("daily"), "6", saved), 6)
