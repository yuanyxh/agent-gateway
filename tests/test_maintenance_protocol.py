"""Maintenance protocol registry, state, runner and CLI tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.cli.maintenance import maintenance_command
from agent_gateway.core.platform import PlatformLockBusy, file_lock
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.maintenance import protocol
from agent_gateway.services.maintenance.protocol import (
    AdapterSpec,
    PhaseSpec,
    maintenance_contract,
)
from agent_gateway.services.maintenance.registry import register_defaults
from agent_gateway.services.maintenance.runner import run_maintenance
from agent_gateway.services.maintenance.state import (
    MaintenanceState,
    read_state,
    state_path,
    write_state,
)
from agent_gateway.services.storage import wiki as wiki_layout


class MaintenanceProtocolTest(unittest.TestCase):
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
        register_defaults()

    def test_contract_declares_four_adapters_and_categories(self) -> None:
        contract: Any = maintenance_contract()
        self.assertEqual(
            contract["phase_categories"], ["sleep", "dream", "reinforce", "sediment"]
        )
        self.assertEqual(
            set(contract["adapters"]), {"daily", "weekly", "rules", "wiki"}
        )
        self.assertEqual(contract["adapters"]["rules"]["phases"], ["rules_compile"])
        self.assertEqual(contract["adapters"]["wiki"]["phases"], ["wiki_write"])
        self.assertIn("decay", contract["adapters"]["daily"]["phases"])
        self.assertIn("dream_document", contract["adapters"]["daily"]["phases"])
        self.assertEqual(
            contract["error_codes"],
            [
                "lock_busy",
                "cursor_invalid",
                "phase_failed",
                "budget_exceeded",
                "state_corrupt",
            ],
        )
        self.assertEqual(len(contract["events"]), 4)
        self.assertEqual(protocol.phase_spec("decay").category, "sleep")
        self.assertEqual(protocol.phase_spec("dream_promote").category, "dream")
        self.assertEqual(protocol.phase_spec("synapse_build").category, "reinforce")
        self.assertEqual(protocol.phase_spec("wiki_write").category, "sediment")

    def test_registry_rejects_invalid_category_and_unknown_phase(self) -> None:
        with self.assertRaises(ValueError):
            protocol.register_phase(
                PhaseSpec("bogus", "invalid", "agent_gateway.core.config", "get")
            )
        with self.assertRaises(ValueError):
            protocol.register_adapter(
                AdapterSpec("bogus", ("not_registered",), 10, "test")
            )
        with self.assertRaises(ValueError):
            protocol.register_phase(
                PhaseSpec("decay", "reinforce", "agent_gateway.core.config", "get")
            )

    def test_state_cas_and_corrupt_recovery(self) -> None:
        path = state_path("weekly", self.ctx)
        first = write_state(
            MaintenanceState("weekly", cursor="1", status="ok"),
            context=self.ctx,
        )
        self.assertEqual(first.version, 1)
        snapshots = sorted(
            (self.root / "maintenance" / "snapshots").glob("weekly-*.json")
        )
        self.assertEqual(len(snapshots), 1)
        with self.assertRaises(PlatformLockBusy):
            write_state(
                MaintenanceState("weekly", cursor="2", status="ok"),
                expected_version=0,
                context=self.ctx,
            )
        path.write_text("{broken", encoding="utf-8")
        recovered = read_state("weekly", self.ctx)
        self.assertEqual(recovered.cursor, "1")
        self.assertEqual(recovered.version, 1)
        self.assertTrue(list(path.parent.glob("weekly-state.json.corrupt-*")))

    def test_state_snapshot_rotation_keeps_at_most_five(self) -> None:
        trash = self.root / "trash"
        with mock.patch(
            "agent_gateway.services.maintenance.state.trash_dir", return_value=trash
        ):
            for index in range(7):
                write_state(
                    MaintenanceState("rules", cursor=str(index), status="ok"),
                    context=self.ctx,
                )
        snapshots = sorted(
            (self.root / "maintenance" / "snapshots").glob("rules-*.json")
        )
        self.assertEqual(len(snapshots), 5)
        self.assertEqual(read_state("rules", self.ctx).cursor, "6")
        self.assertEqual(
            len(list((trash / "maintenance-snapshots").glob("rules-*"))), 2
        )

    def test_runner_dry_run_emits_events_without_state(self) -> None:
        events: list[tuple[str, dict[str, Any]]] = []
        with mock.patch(
            "agent_gateway.services.maintenance.runner._emit",
            side_effect=lambda event, **kwargs: events.append((event, kwargs)),
        ):
            report = run_maintenance(
                "weekly", context=self.ctx, dry_run=True, params={"db_path": self.db}
            )
        self.assertEqual(report.status, "ok")
        self.assertTrue(events)
        self.assertEqual(events[0][0], "maintenance.phase.start")
        self.assertTrue(report.trace_id)
        self.assertTrue(all(item[1]["trace_id"] == report.trace_id for item in events))
        self.assertIn("maintenance.phase.finish", [item[0] for item in events])
        self.assertFalse(state_path("weekly", self.ctx).exists())

    def test_corrupt_state_recovery_emits_fail_event(self) -> None:
        write_state(
            MaintenanceState("rules", cursor="1", status="ok"), context=self.ctx
        )
        state_path("rules", self.ctx).write_text("{broken", encoding="utf-8")
        events: list[tuple[str, dict[str, Any]]] = []
        with mock.patch(
            "agent_gateway.services.maintenance.runner._emit",
            side_effect=lambda event, **kwargs: events.append((event, kwargs)),
        ):
            report = run_maintenance("rules", context=self.ctx, dry_run=True)
        self.assertEqual(report.status, "ok")
        self.assertIn(
            ("maintenance.phase.fail", "state_corrupt"),
            [(event, kwargs.get("reason_code")) for event, kwargs in events],
        )

    def test_runner_cursor_and_phase_selection(self) -> None:
        seen: list[str] = []
        with mock.patch(
            "agent_gateway.services.maintenance.runner._emit",
            side_effect=lambda event, **kwargs: seen.append(str(kwargs["phase"])),
        ):
            report = run_maintenance(
                "weekly",
                context=self.ctx,
                dry_run=True,
                cursor="6",
                params={"db_path": self.db},
            )
        self.assertEqual(
            [item["phase"] for item in report.phases],
            ["cache_cleanup", "index_rebuild"],
        )
        self.assertEqual(len([item for item in seen if item]), 4)
        single = run_maintenance(
            "weekly",
            context=self.ctx,
            dry_run=True,
            phase="weak_prune",
            params={"db_path": self.db},
        )
        self.assertEqual([item["phase"] for item in single.phases], ["weak_prune"])
        bad_cursor = run_maintenance(
            "weekly", context=self.ctx, dry_run=True, cursor="-1"
        )
        self.assertEqual(bad_cursor.status, "failed")
        self.assertEqual(bad_cursor.error_items[0]["reason_code"], "cursor_invalid")
        bad_phase = run_maintenance(
            "weekly", context=self.ctx, dry_run=True, phase="unknown"
        )
        self.assertEqual(bad_phase.status, "failed")
        self.assertEqual(bad_phase.error_items[0]["reason_code"], "cursor_invalid")

    def test_runner_fault_isolation_and_idempotency(self) -> None:
        def failing(
            params: dict[str, Any], *, dry_run: bool, context: Any
        ) -> dict[str, Any]:
            raise RuntimeError("injected phase failure")

        with mock.patch(
            "agent_gateway.services.sleep.maintenance.phase_weak_prune",
            side_effect=failing,
        ):
            report = run_maintenance(
                "weekly",
                context=self.ctx,
                phase="weak_prune",
                params={"db_path": self.db, "idempotency_key": "k1"},
            )
        self.assertEqual(report.status, "partial")
        self.assertEqual(report.error_items[0]["reason_code"], "phase_failed")
        self.assertEqual(report.error_items[0]["phase"], "weak_prune")
        self.assertEqual(read_state("weekly", self.ctx).status, "partial")
        first = run_maintenance(
            "weekly",
            context=self.ctx,
            phase="cache_cleanup",
            params={"db_path": self.db, "idempotency_key": "k2"},
        )
        self.assertEqual(first.status, "ok")
        self.assertFalse(first.idempotent)
        repeated = run_maintenance(
            "weekly",
            context=self.ctx,
            phase="cache_cleanup",
            params={"db_path": self.db, "idempotency_key": "k2"},
        )
        self.assertTrue(repeated.idempotent)
        self.assertEqual(repeated.phases, first.phases)
        self.assertEqual(repeated.next_cursor, first.next_cursor)
        self.assertEqual(repeated.truncated, first.truncated)
        self.assertFalse(report.truncated)
        self.assertEqual(report.next_cursor, "")

    def test_runner_lease_busy(self) -> None:
        lock = state_path("daily", self.ctx).with_suffix(".lock")
        with file_lock(lock, blocking=False):
            with self.assertRaises(PlatformLockBusy):
                run_maintenance("daily", context=self.ctx, dry_run=True)

    def test_cli_status_and_rollback_to_trash(self) -> None:
        write_state(
            MaintenanceState("rules", cursor="1", status="ok"),
            context=self.ctx,
        )
        trash = self.root / "trash"
        with (
            mock.patch("agent_gateway.cli.maintenance.trash_dir", return_value=trash),
            mock.patch(
                "agent_gateway.cli.maintenance.tenant_from_env", return_value=self.ctx
            ),
        ):
            with mock.patch("builtins.print"):
                self.assertEqual(
                    maintenance_command(["status", "--adapter", "rules"]), 0
                )
                self.assertEqual(
                    maintenance_command(["rollback", "--adapter", "rules"]), 0
                )
        self.assertFalse(state_path("rules", self.ctx).exists())
        self.assertEqual(len(list((trash / "maintenance-rollback").glob("rules-*"))), 2)
        state_path("rules", self.ctx).write_text("{broken", encoding="utf-8")
        self.assertEqual(read_state("rules", self.ctx).cursor, "")

    def test_cli_reports_lock_busy(self) -> None:
        lock = state_path("daily", self.ctx).with_suffix(".lock")
        output: list[str] = []
        with (
            mock.patch(
                "agent_gateway.cli.maintenance.tenant_from_env", return_value=self.ctx
            ),
            mock.patch("builtins.print", side_effect=output.append),
        ):
            with file_lock(lock, blocking=False):
                self.assertEqual(
                    maintenance_command(["dry-run", "--adapter", "daily"]), 1
                )
        self.assertIn("lock_busy", output[0])

    def test_maintenance_events_pass_observability_contract(self) -> None:
        from agent_gateway.core.identity import identity_for_payload
        from agent_gateway.core.observability import validate_event

        contract: dict[str, Any] = maintenance_contract()
        for event in contract["events"]:
            payload = {
                "event": event,
                "trace_id": "rt_20270101_000000_abcdef",
                "adapter": "weekly",
                "phase": "weak_prune",
                "status": "ok",
                "reason_code": "state_corrupt",
                "elapsed_ms": 12,
                **identity_for_payload(),
            }
            self.assertEqual(validate_event("server", str(event), payload), [])

    def test_cli_contract_matches_registry(self) -> None:
        from agent_gateway.cli.maintenance_contract import build

        contract_file = (
            Path(__file__).resolve().parents[1] / "contracts" / "maintenance.json"
        )
        self.assertEqual(json.loads(contract_file.read_text(encoding="utf-8")), build())


if __name__ == "__main__":
    unittest.main()
