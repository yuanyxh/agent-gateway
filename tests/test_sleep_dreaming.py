"""Dreaming consolidation phase tests."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.maintenance.registry import register_defaults
from agent_gateway.services.maintenance.runner import MaintenanceReport, run_maintenance
from agent_gateway.services.memory import store
from agent_gateway.services.sleep import dreaming
from agent_gateway.services.storage import wiki as wiki_layout


class SleepDreamingTest(unittest.TestCase):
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
        for index, title in enumerate(("short", "a much longer memory title " * 8)):
            node_id = f"n{index + 1}"
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=node_id,
                title=title,
                created_at="2026-01-01T00:00:00",
                updated_at="2026-01-01T00:00:00",
                metadata={"data": title},
                owner_scope_id=self.ctx.tenant_id,
                visibility_scope_id=self.ctx.tenant_id,
            )

    def _step(
        self, phase: str, *, dry_run: bool = False, params: dict[str, Any] | None = None
    ) -> MaintenanceReport:
        return run_maintenance(
            "daily",
            context=self.ctx,
            phase=phase,
            dry_run=dry_run,
            params={"db_path": self.db, **(params or {})},
        )

    def test_dream_phases_document_promoted_memory(self) -> None:
        collected = self._step("dream_collect")
        self.assertEqual(collected.status, "ok")
        self.assertEqual(collected.phases[0]["result"]["collected"], 2)
        self.assertEqual(self._step("dream_score").status, "ok")
        promoted = self._step("dream_promote")
        self.assertEqual(promoted.phases[0]["result"]["promoted"], 2)
        documented = self._step("dream_document")
        self.assertEqual(documented.phases[0]["result"]["documented"], 2)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        daily = (self.root / "wiki" / "memory" / f"{today}.md").read_text(
            encoding="utf-8"
        )
        overview = (self.root / "wiki" / "MEMORY.md").read_text(encoding="utf-8")
        dreams = (self.root / "wiki" / "DREAMS.md").read_text(encoding="utf-8")
        self.assertIn("a much longer memory title", daily)
        self.assertIn("short", daily)
        self.assertIn("a much longer memory title", overview)
        self.assertIn(daily.splitlines()[0], dreams)
        for content in (daily, overview, dreams):
            self.assertFalse(content.startswith("---"))
        self.assertEqual(
            self._step("dream_document").phases[0]["result"]["documented"], 0
        )
        self.assertEqual(
            (self.root / "wiki" / "DREAMS.md").read_text(encoding="utf-8"), dreams
        )

    def test_dream_collect_stages_batch_and_commits_after_document(self) -> None:
        first = self._step("dream_collect", params={"cursor": "n1"})
        self.assertEqual(first.phases[0]["result"]["collected"], 1)
        self.assertEqual(first.phases[0]["result"]["next_cursor"], "n2")
        staged = dreaming._read_state(self.ctx)
        self.assertEqual([item["id"] for item in staged["pending"]], ["n2"])
        self.assertEqual(staged["cursor"], "")
        for phase in ("dream_score", "dream_promote", "dream_document"):
            self.assertEqual(self._step(phase).status, "ok")
        committed = dreaming._read_state(self.ctx)
        self.assertEqual([item["id"] for item in committed["collected"]], ["n2"])
        self.assertEqual(committed["cursor"], "n2")
        self.assertEqual(committed["pending"], [])

    def test_dream_score_failure_keeps_batch_for_retry(self) -> None:
        def failing(
            params: dict[str, Any], *, dry_run: bool, context: Any
        ) -> dict[str, Any]:
            raise RuntimeError("injected dream score failure")

        with mock.patch(
            "agent_gateway.services.sleep.dreaming.phase_dream_score",
            side_effect=failing,
        ):
            self.assertEqual(self._step("dream_collect").status, "ok")
            broken = run_maintenance(
                "daily",
                context=self.ctx,
                phase="dream_score",
                params={"db_path": self.db},
            )
        self.assertEqual(broken.status, "partial")
        self.assertEqual(dreaming._read_state(self.ctx)["cursor"], "")
        self.assertEqual(self._step("dream_score").status, "ok")
        self.assertEqual(self._step("dream_promote").status, "ok")
        documented = self._step("dream_document")
        self.assertEqual(documented.status, "ok")
        self.assertEqual(documented.phases[0]["result"]["documented"], 2)
        self.assertEqual(dreaming._read_state(self.ctx)["cursor"], "n2")

    def test_dream_collect_respects_scope_filter(self) -> None:
        from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
        from agent_gateway.core.scope import bind_identity

        other = "tenant_public:acme"
        store.upsert_node(
            "other-scope",
            layer="hot",
            status="active",
            content_hash_value="other-scope",
            title="private title from other scope",
            created_at="2026-01-01T00:00:00",
            updated_at="2026-01-01T00:00:00",
            metadata={"data": "other"},
            owner_scope_id=other,
            visibility_scope_id=other,
        )
        principal = Principal.local("acme", "alice")
        ref = ScopeRef.personal("acme", "alice")
        filt = ScopeFilter(
            tenant_id="acme",
            readable_scope_ids=(ref.scope_id,),
            active_scope_id=ref.scope_id,
            mode="personal",
        )
        for node_id in ("s1", "s2"):
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=node_id,
                title=f"visible {node_id}",
                created_at="2026-01-01T00:00:00",
                updated_at="2026-01-01T00:00:00",
                metadata={"data": node_id},
                owner_scope_id=ref.scope_id,
                visibility_scope_id=ref.scope_id,
            )
        with bind_identity(principal, ref, filt):
            result = self._step("dream_collect", params={"cursor": "n2"})
        self.assertEqual(result.phases[0]["result"]["collected"], 2)
        self.assertEqual(
            [item["id"] for item in dreaming._read_state(self.ctx)["pending"]],
            ["s1", "s2"],
        )

    def test_dry_run_does_not_persist_state_or_documents(self) -> None:
        for phase in (
            "dream_collect",
            "dream_score",
            "dream_promote",
            "dream_document",
        ):
            report = self._step(phase, dry_run=True)
            self.assertEqual(report.status, "ok")
        self.assertFalse(dreaming._state_path(self.ctx).exists())
        self.assertFalse((self.root / "wiki" / "MEMORY.md").exists())
        self.assertFalse((self.root / "wiki" / "DREAMS.md").exists())


if __name__ == "__main__":
    unittest.main()
