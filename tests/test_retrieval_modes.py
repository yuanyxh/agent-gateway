"""Stage 2 retrieval mode tests."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import config
from agent_gateway.core.principal import Principal, ScopeError, ScopeRef
from agent_gateway.core.project_config import ProjectConfig
from agent_gateway.core.scope import (
    bind_identity,
    current_scope_filter,
    scope_filter_for,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import store
from agent_gateway.services.memory.service import MemoryService
from agent_gateway.services.retrieval import trace as retrieval_trace
from agent_gateway.services.retrieval.arms.lexical import LexicalMemoryArm
from agent_gateway.services.retrieval.fusion.score import RRFFusion
from agent_gateway.services.retrieval.gate.relevance import PassThroughGate
from agent_gateway.services.retrieval.pipeline import Pipeline
from agent_gateway.services.retrieval.types import ArmResult, Query, RetrievedItem


class _FakeArm:
    name = "fake"
    fallback_only = False

    def retrieve(
        self, query: Query, limit: int, filters: dict[str, Any] | None = None
    ) -> ArmResult:
        items = [
            RetrievedItem(
                id="hit",
                kind="memory",
                score=0.8,
                score_kind="dense",
                content="hit",
                layer="hot",
                extra={},
            )
        ]
        return ArmResult(name=self.name, items=items)


class _FakePipeline:
    def __init__(self) -> None:
        self.filters: list[Any] = []

    def run_query(
        self,
        request: Query,
        limit: int,
        filters: dict[str, Any] | None,
        tool: str,
    ) -> dict[str, Any]:
        filt = current_scope_filter()
        self.filters.append(filt)
        scope_id = filt.active_scope_id if filt is not None else ""
        return {
            "status": "ok",
            "results": [{"id": scope_id, "content": "ok"}],
            "related": [],
            "candidates": [],
            "filtered": 0,
            "trace_id": "trace-1",
        }


class RetrievalModesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = str(self.root / "memory_graph.sqlite")
        self.ctx = TenantContext("acme", "alice", str(self.root))
        self.alice = ScopeRef.personal("acme", "alice")
        self.bob = ScopeRef.personal("acme", "bob")
        self.public = ScopeRef("acme", "tenant_public:acme", "alice")
        self.globex = ScopeRef("globex", "tenant_public:globex", "carol")
        self.principal = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(
                self.alice.scope_id,
                self.public.scope_id,
                "tenant:acme",
            ),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        self.limited = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.alice.scope_id,),
            active_scope_id=self.alice.scope_id,
            mode="jwt",
        )
        self._seed_nodes()

    def _seed_nodes(self) -> None:
        with store.connect(self.db) as connection:
            for node_id, scope in (
                ("personal-a", self.alice),
                ("public-a", self.public),
                ("personal-b", self.bob),
                ("public-g", self.globex),
            ):
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, type, status, "
                    "content_hash, title, source_file, created_at, updated_at, "
                    "metadata, owner_scope_id, visibility_scope_id) "
                    "VALUES (?, 'hot','','active',?,?,'','2026-01-01','2026-01-01',"
                    "?,?,?)",
                    (
                        node_id,
                        node_id,
                        "shared needle",
                        '{"fact": "shared needle"}',
                        scope.scope_id,
                        scope.scope_id,
                    ),
                )

    def _filter(self, principal: Principal, mode: str) -> Any:
        with sqlite3.connect(self.db) as connection:
            return scope_filter_for(principal, mode, connection)

    def test_resolve_retrieval_mode_never_exceeds_grants(self) -> None:
        personal = self._filter(self.principal, "personal")
        authorized = self._filter(self.principal, "authorized")
        public = self._filter(self.principal, "global")
        self.assertEqual(personal.readable_scope_ids, (self.alice.scope_id,))
        self.assertEqual(personal.mode, "personal")
        self.assertIn(self.alice.scope_id, authorized.readable_scope_ids)
        self.assertIn(self.public.scope_id, authorized.readable_scope_ids)
        self.assertEqual(authorized.mode, "authorized")
        self.assertEqual(public.readable_scope_ids, (self.public.scope_id,))
        self.assertEqual(public.mode, "global")
        with self.assertRaises(ScopeError):
            self._filter(self.limited, "global")
        project = ProjectConfig(tenant="acme", retrieval_mode="global")
        from agent_gateway.core.scope import resolve_retrieval_mode

        self.assertEqual(
            resolve_retrieval_mode("", self.principal, project).mode, "global"
        )
        with self.assertRaises(ScopeError):
            resolve_retrieval_mode("", self.limited, project)
        foreign = ProjectConfig(tenant="globex", retrieval_mode="global")
        with self.assertRaises(ScopeError):
            resolve_retrieval_mode("global", self.principal, foreign)
        with self.assertRaises(ScopeError):
            resolve_retrieval_mode("unknown", self.principal)

    def test_three_modes_filter_memory_and_never_cross_tenant(self) -> None:
        expectations = {
            "personal": {"personal-a"},
            "authorized": {"personal-a", "public-a"},
            "global": {"public-a"},
        }
        for mode, expected in expectations.items():
            filt = self._filter(self.principal, mode)
            arm = LexicalMemoryArm(
                db_path=self.db,
                layers=("hot",),
                context=self.ctx,
                scope_filter=filt,
            )
            result = arm.retrieve(Query(text="needle", root_text="needle"), 10)
            self.assertEqual({item.id for item in result.items}, expected, mode)
            self.assertNotIn("personal-b", {item.id for item in result.items})
            self.assertNotIn("public-g", {item.id for item in result.items})

    def test_pipeline_response_and_trace_scope_fields_match(self) -> None:
        filt = self._filter(self.principal, "global")
        captured: list[dict[str, Any]] = []
        pipeline = Pipeline(
            name="recall",
            arms=[_FakeArm()],
            fusion=RRFFusion(),
            gate=PassThroughGate(),
            layered=True,
            context=self.ctx,
            scope_filter=filt,
        )
        with mock.patch.object(retrieval_trace, "record", side_effect=captured.append):
            first = pipeline.run_query(
                Query(text="needle", language="en"), 3, {}, "recall"
            )
            second = pipeline.run_query(
                Query(text="needle", language="en"), 3, {}, "recall"
            )
        self.assertEqual(first["scope_id"], self.public.scope_id)
        self.assertEqual(first["scope_mode"], "global")
        self.assertEqual(first["results"], second["results"])
        self.assertEqual(captured[0]["scope_id"], first["scope_id"])
        self.assertEqual(captured[0]["scope_mode"], first["scope_mode"])
        self.assertEqual(captured[0]["scope_id"], captured[1]["scope_id"])

    def test_tool_recall_reports_scope_and_rejects_unauthorized_global(self) -> None:
        runtime = SimpleNamespace(
            get_hot_memory=lambda: None,
            get_qdrant=lambda: None,
            layout=SimpleNamespace(),
        )
        service = MemoryService(self.ctx, cast(Any, runtime))
        fake = _FakePipeline()
        with (
            mock.patch(
                "agent_gateway.services.memory.service.ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(service, "_build_recall_pipeline", return_value=fake),
            mock.patch.object(config, "memory_anchors_enabled", return_value=False),
            mock.patch.object(config, "memory_neuron_eval_freeze", return_value=True),
            mock.patch.object(config, "retrieval_mode", return_value="personal"),
            bind_tenant_context(self.ctx),
        ):
            base_ref = ScopeRef("acme", self.alice.scope_id, "alice")
            base_filter = self._filter(self.principal, "personal")
            with bind_identity(self.principal, base_ref, base_filter):
                personal = asyncio.run(service.tool_recall({"keywords": ["needle"]}))
                authorized = asyncio.run(
                    service.tool_recall(
                        {"keywords": ["needle"], "scope_mode": "authorized"}
                    )
                )
                global_out = asyncio.run(
                    service.tool_recall(
                        {"keywords": ["needle"], "retrieval_mode": "global"}
                    )
                )
            limited_ref = ScopeRef("acme", self.limited.active_scope_id, "alice")
            limited_filter = self._filter(self.limited, "personal")
            with bind_identity(self.limited, limited_ref, limited_filter):
                denied = asyncio.run(
                    service.tool_recall(
                        {"keywords": ["needle"], "scope_mode": "global"}
                    )
                )
        self.assertEqual(personal["scope_mode"], "personal")
        self.assertEqual(personal["scope_id"], self.alice.scope_id)
        self.assertEqual(authorized["scope_mode"], "authorized")
        self.assertEqual(authorized["scope_id"], self.alice.scope_id)
        self.assertEqual(global_out["scope_mode"], "global")
        self.assertEqual(global_out["scope_id"], self.public.scope_id)
        self.assertEqual(denied["error"], "scope_invalid")
        self.assertEqual(len(fake.filters), 3)
        self.assertEqual(
            [row.mode for row in fake.filters if row is not None],
            ["personal", "authorized", "global"],
        )

    def test_tool_recall_consumes_project_retrieval_mode(self) -> None:
        from agent_gateway.core.project_registry import register_project

        project = self.root / "project"
        (project / ".agent-gateway").mkdir(parents=True)
        (project / ".agent-gateway" / "config.json").write_text(
            '{"version":2,"ownership":{"tenant":"acme"},"memory":{"retrievalMode":"authorized"}}',
            encoding="utf-8",
        )
        register_project(self.ctx, "proj", str(project))
        runtime = SimpleNamespace(
            get_hot_memory=lambda: None,
            get_qdrant=lambda: None,
            layout=SimpleNamespace(),
        )
        service = MemoryService(self.ctx, cast(Any, runtime))
        fake = _FakePipeline()
        with (
            mock.patch(
                "agent_gateway.services.memory.service.ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(service, "_build_recall_pipeline", return_value=fake),
            mock.patch.object(config, "memory_anchors_enabled", return_value=False),
            mock.patch.object(config, "memory_neuron_eval_freeze", return_value=True),
            mock.patch.object(config, "retrieval_mode", return_value="personal"),
            bind_tenant_context(self.ctx),
        ):
            base_ref = ScopeRef("acme", self.alice.scope_id, "alice")
            base_filter = self._filter(self.principal, "personal")
            with bind_identity(self.principal, base_ref, base_filter):
                by_id = asyncio.run(
                    service.tool_recall({"keywords": ["needle"], "project_id": "proj"})
                )
                by_path = asyncio.run(
                    service.tool_recall(
                        {"keywords": ["needle"], "project_path": str(project)}
                    )
                )
                explicit = asyncio.run(
                    service.tool_recall(
                        {
                            "keywords": ["needle"],
                            "project_id": "proj",
                            "scope_mode": "personal",
                        }
                    )
                )
                denied = asyncio.run(
                    service.tool_recall(
                        {"keywords": ["needle"], "project_id": "unknown"}
                    )
                )
        self.assertEqual(by_id["scope_mode"], "authorized")
        self.assertEqual(by_path["scope_mode"], "authorized")
        self.assertEqual(explicit["scope_mode"], "personal")
        self.assertEqual(denied["error"], "project_path_denied")
        self.assertEqual(
            [row.mode for row in fake.filters if row is not None],
            ["authorized", "authorized", "personal"],
        )


if __name__ == "__main__":
    unittest.main()
