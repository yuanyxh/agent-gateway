"""Adapter wiring, legacy entry mapping and fault-injection tests."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core import config
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.maintenance import protocol
from agent_gateway.services.maintenance.registry import register_defaults
from agent_gateway.services.maintenance.runner import MaintenanceReport, run_maintenance
from agent_gateway.services.memory import consolidate
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.summarize import summarize, summary_rules


class MaintenanceAdaptersTest(unittest.TestCase):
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

    def test_daily_adapter_runs_in_protocol_order(self) -> None:
        phases = protocol.adapter_spec("daily").phases
        self.assertEqual(phases[0], "relevance_score")
        self.assertIn("decay", phases)
        self.assertEqual(
            phases[-4:],
            ("dream_collect", "dream_score", "dream_promote", "dream_document"),
        )
        self.assertLess(phases.index("decay"), phases.index("dream_collect"))
        self.assertEqual(
            protocol.adapter_spec("weekly").phases[0], "contradiction_seal"
        )

    def test_daily_legacy_entry_maps_phase_results(self) -> None:
        canned = {
            "relevance_score": 7,
            "synapse_build": {"pairs": 3, "written": 2, "skipped": "neuron_disabled"},
            "bridge_write": {"bridges": 1},
            "orphan_sweep": {"skipped": "disabled"},
            "relation_sample": {
                "pairs": [("a", "b")],
                "edges": 4,
                "clusters": [["a", "b"]],
                "rows": {},
            },
            "cluster_compress": {"compressed": 1, "merged": 2},
            "replay": {"stopped": "done"},
        }

        def fake_load(module: str, function: str) -> Any:
            name = function.removeprefix("phase_")
            return lambda params, *, dry_run, context: canned.get(
                name, {"skipped": "stub"}
            )

        with mock.patch(
            "agent_gateway.services.maintenance.runner._load_phase",
            side_effect=fake_load,
        ):
            result = asyncio.run(
                consolidate._run_daily_impl(now=datetime(2026, 1, 1), db_path=self.db)
            )
        self.assertEqual(result["scored"], 7)
        self.assertEqual(result["pairs"], 1)
        self.assertEqual(result["edges"], 4)
        self.assertEqual(result["clusters"], 1)
        self.assertEqual(result["compressed"], 1)
        self.assertEqual(result["merged"], 2)
        self.assertEqual(result["synapses"], {"pairs": 3, "written": 2, "bridges": 1})
        self.assertEqual(result["replay"], {"stopped": "done"})

    def test_weekly_legacy_entry_maps_phase_results(self) -> None:
        canned = {
            "contradiction_seal": {"result": {"disputes": 2}},
            "orphan_cleanup": {
                "archived": 3,
                "purged": 4,
                "capped": 5,
                "unreferenced_entities": 6,
            },
            "score_normalize": {"result": {"active": 1}},
            "weak_prune": {"result": 7},
        }

        def fake_load(module: str, function: str) -> Any:
            name = function.removeprefix("phase_")
            return lambda params, *, dry_run, context: canned.get(
                name, {"skipped": "stub"}
            )

        with (
            mock.patch(
                "agent_gateway.services.maintenance.runner._load_phase",
                side_effect=fake_load,
            ),
            mock.patch.object(config, "memory_neuron_enabled", return_value=True),
            mock.patch.object(
                config, "memory_neuron_maintenance_enabled", return_value=True
            ),
        ):
            result = asyncio.run(
                consolidate._run_weekly_impl(now=datetime(2026, 1, 1), db_path=self.db)
            )
        self.assertEqual(result["disputes"], {"disputes": 2})
        self.assertEqual(result["archived"], 3)
        self.assertEqual(result["unreferenced_entities"], 6)
        self.assertEqual(
            result["network"],
            {"tiers": {"active": 1}, "unbound": 7, "purged": 4, "capped": 5},
        )

    def test_summarize_main_runs_wiki_then_rules_and_short_circuits(self) -> None:
        order: list[str] = []

        def fake_run(adapter: str, **kwargs: Any) -> MaintenanceReport:
            order.append(adapter)
            return MaintenanceReport(adapter=adapter, status="ok")

        with (
            mock.patch(
                "agent_gateway.services.summarize.summarize.sum_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch(
                "agent_gateway.services.summarize.summarize.run_maintenance",
                side_effect=fake_run,
            ),
            mock.patch("builtins.print"),
        ):
            summarize._run_main()
        self.assertEqual(order, ["wiki", "rules"])

        order.clear()

        def failing_run(adapter: str, **kwargs: Any) -> MaintenanceReport:
            order.append(adapter)
            return MaintenanceReport(
                adapter=adapter,
                status="partial",
                error_items=[{"phase": "wiki_write", "reason_code": "phase_failed"}],
            )

        with (
            mock.patch(
                "agent_gateway.services.summarize.summarize.sum_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch(
                "agent_gateway.services.summarize.summarize.run_maintenance",
                side_effect=failing_run,
            ),
            mock.patch("builtins.print"),
        ):
            summarize._run_main()
        self.assertEqual(order, ["wiki"])

    def test_fault_injection_does_not_block_remaining_phases(self) -> None:
        calls: list[str] = []

        def fake_load(module: str, function: str) -> Any:
            name = function.removeprefix("phase_")

            def handler(
                params: dict[str, Any], *, dry_run: bool, context: Any
            ) -> dict[str, Any]:
                calls.append(name)
                if name == "weak_prune":
                    raise RuntimeError("injected failure")
                return {"ok": True}

            return handler

        with mock.patch(
            "agent_gateway.services.maintenance.runner._load_phase",
            side_effect=fake_load,
        ):
            report = run_maintenance(
                "weekly", context=self.ctx, dry_run=True, params={"db_path": self.db}
            )
        self.assertEqual(report.status, "partial")
        self.assertEqual(len(report.error_items), 1)
        self.assertEqual(report.error_items[0]["phase"], "weak_prune")
        self.assertEqual(len(calls), len(protocol.adapter_spec("weekly").phases))
        self.assertEqual(calls[-1], "index_rebuild")

    def test_daily_legacy_entry_propagates_phase_failure(self) -> None:
        def fake_load(module: str, function: str) -> Any:
            if function.endswith("phase_replay"):
                raise RuntimeError("injected failure")
            return lambda params, *, dry_run, context: 0

        with mock.patch(
            "agent_gateway.services.maintenance.runner._load_phase",
            side_effect=fake_load,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "daily maintenance phases failed"
            ):
                asyncio.run(
                    consolidate._run_daily_impl(
                        now=datetime(2026, 1, 1), db_path=self.db
                    )
                )

    def test_daily_dry_run_does_not_mutate_memory_metadata(self) -> None:
        from agent_gateway.services.memory import store

        store.upsert_node(
            "n1",
            layer="hot",
            status="active",
            content_hash_value="n1",
            title="n1",
            created_at="2026-01-01T00:00:00",
            updated_at="2026-01-01T00:00:00",
            metadata={"data": "original"},
            owner_scope_id=self.ctx.tenant_id,
            visibility_scope_id=self.ctx.tenant_id,
        )
        report = run_maintenance(
            "daily",
            context=self.ctx,
            dry_run=True,
            params={"db_path": self.db, "now": datetime(2026, 1, 1)},
        )
        self.assertEqual(report.status, "ok")
        node = store.get_node("n1", db_path=self.db)
        assert node is not None
        self.assertEqual(node["metadata"], {"data": "original"})

    def test_rules_compile_advances_through_all_batches(self) -> None:
        from types import SimpleNamespace

        from agent_gateway.services.maintenance.adapters import sediment

        calls: list[str] = []

        def fake_compile(
            rules_root: Path,
            wiki_root: Path,
            *,
            context: Any,
            cursor: str = "",
            trace_id: str = "",
        ) -> Any:
            calls.append(cursor)
            return SimpleNamespace(
                compiled_pages=1,
                claims=32,
                truncated=cursor == "",
                next_cursor="32" if cursor == "" else "",
                reason_code="",
            )

        with (
            mock.patch(
                "agent_gateway.services.summarize.summary_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch.object(sediment, "_groups", return_value=[{"topic": "t"}]),
            mock.patch.object(
                sediment,
                "_run_phase3",
                return_value={"updated": ""},
            ),
            mock.patch.object(
                sediment, "compile_rules_to_wiki", side_effect=fake_compile
            ),
            mock.patch.object(sediment, "git_commit") as commit,
        ):
            result = sediment.phase_rules_compile({}, dry_run=False, context=self.ctx)
        self.assertEqual(calls, ["", "32"])
        self.assertEqual(result["compiled_pages"], 1)
        self.assertEqual(result["compiled_claims"], 32)
        commit.assert_called_once()

    def test_daily_legacy_entry_uses_bound_tenant_state_root(self) -> None:
        asyncio.run(
            consolidate._run_daily_impl(now=datetime(2026, 1, 1), db_path=self.db)
        )
        self.assertTrue((self.root / "maintenance" / "daily-state.json").is_file())

    def test_rules_phase_reuses_groups_cached_by_wiki_phase(self) -> None:
        from types import SimpleNamespace

        from agent_gateway.services.maintenance.adapters import sediment

        groups = [{"topic": "t", "facts": "f"}]
        sediment._cache_groups(groups, date.today().isoformat(), self.ctx)
        with (
            mock.patch(
                "agent_gateway.services.summarize.summary_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch.object(sediment, "_fetch_filtered", return_value=[]),
            mock.patch.object(sediment, "_run_phase3") as phase3,
            mock.patch.object(
                sediment,
                "compile_rules_to_wiki",
                return_value=SimpleNamespace(
                    compiled_pages=1,
                    claims=1,
                    truncated=False,
                    next_cursor="",
                    reason_code="",
                ),
            ),
            mock.patch.object(sediment, "git_commit"),
        ):
            phase3.return_value = {"updated": ""}
            sediment.phase_rules_compile({}, dry_run=False, context=self.ctx)
        phase3.assert_called_once()
        self.assertEqual(phase3.call_args.args[0], groups)
        self.assertFalse(sediment._groups_cache_path(self.ctx).exists())

    def test_relation_sample_dry_run_does_not_write_edges(self) -> None:
        from agent_gateway.services.maintenance.adapters import daily

        with mock.patch.object(consolidate, "sample_relations") as sample:
            result = daily.phase_relation_sample(
                {"db_path": self.db}, dry_run=True, context=self.ctx
            )
        self.assertEqual(result, {"skipped": "dry_run"})
        sample.assert_not_called()

    def test_rules_cache_survives_failure_and_allows_retry(self) -> None:
        from types import SimpleNamespace

        from agent_gateway.services.maintenance.adapters import sediment

        groups = [{"topic": "t", "facts": "f"}]
        sediment._cache_groups(groups, date.today().isoformat(), self.ctx)
        with (
            mock.patch(
                "agent_gateway.services.summarize.summary_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch.object(
                sediment,
                "_run_phase3",
                side_effect=OSError("injected phase3 failure"),
            ),
        ):
            report = run_maintenance("rules", context=self.ctx)
        self.assertEqual(report.status, "partial")
        self.assertTrue(sediment._groups_cache_path(self.ctx).is_file())
        with (
            mock.patch(
                "agent_gateway.services.summarize.summary_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch.object(
                sediment, "_run_phase3", return_value={"updated": ""}
            ) as phase3,
            mock.patch.object(
                sediment,
                "compile_rules_to_wiki",
                return_value=SimpleNamespace(
                    compiled_pages=1,
                    claims=1,
                    truncated=False,
                    next_cursor="",
                    reason_code="",
                ),
            ),
            mock.patch.object(sediment, "git_commit"),
        ):
            retry = run_maintenance("rules", context=self.ctx)
        self.assertEqual(retry.status, "ok")
        self.assertEqual(phase3.call_args.args[0], groups)
        self.assertFalse(sediment._groups_cache_path(self.ctx).exists())

    def test_summarize_main_reports_lock_busy(self) -> None:
        from agent_gateway.core.platform import file_lock
        from agent_gateway.services.maintenance.state import state_path
        from agent_gateway.services.summarize import summarize

        lock = state_path("wiki", self.ctx).with_suffix(".lock")
        output: list[str] = []
        with (
            mock.patch(
                "agent_gateway.services.summarize.summarize.sum_llm.is_llm_configured",
                return_value=True,
            ),
            mock.patch("builtins.print", side_effect=output.append),
        ):
            with file_lock(lock, blocking=False):
                summarize._run_main()
        self.assertIn("lock_busy", output[0])

    def test_migrate_rules_cli_copies_compiles_and_trashes_source(self) -> None:
        from agent_gateway.cli.maintenance import maintenance_command

        source = self.root / "legacy" / "MCP-Rules"
        target = self.root / "wiki" / "Rules"
        wiki_root = self.root / "wiki"
        source.mkdir(parents=True)
        (source / "norms_global.md").write_text(
            "---\nid: rule-1\ntitle: Rule One\nlevel: global\n---\n\nAlways do one.\n",
            encoding="utf-8",
        )
        trash = self.root / "trash"
        output: list[str] = []
        with (
            mock.patch("agent_gateway.cli.maintenance.trash_dir", return_value=trash),
            mock.patch(
                "agent_gateway.services.maintenance.adapters.sediment.trash_dir",
                return_value=trash,
            ),
            mock.patch(
                "agent_gateway.cli.maintenance.tenant_from_env", return_value=self.ctx
            ),
            mock.patch("builtins.print", side_effect=output.append),
        ):
            rc = maintenance_command(
                [
                    "migrate-rules",
                    "--from",
                    str(source),
                    "--to",
                    str(target),
                    "--wiki-root",
                    str(wiki_root),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue((target / "norms_global.rules").is_file())
        self.assertIn('"copied": 1', output[0])
        self.assertFalse(source.exists())
        self.assertTrue(list((trash / "maintenance-rules-migration").iterdir()))

    def test_rules_source_extension_and_wiki_adapter_wiring(self) -> None:
        self.assertEqual(summary_rules.RULES_SOURCE_SUFFIX, ".rules")
        self.assertEqual(protocol.adapter_spec("rules").phases, ("rules_compile",))
        self.assertEqual(protocol.adapter_spec("wiki").phases, ("wiki_write",))
        self.assertEqual(
            protocol.phase_spec("rules_compile").module,
            "agent_gateway.services.maintenance.adapters.sediment",
        )
        self.assertEqual(
            protocol.phase_spec("wiki_write").module,
            "agent_gateway.services.maintenance.adapters.sediment",
        )


if __name__ == "__main__":
    unittest.main()
