"""Baseline contract snapshot for module convergence refactors."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from mcp.types import TextContent  # noqa: E402

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.edge.app import build_mcp_server  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.mcp.server_skills import scan_skills  # noqa: E402
from agent_gateway.services.mcp import server_anchor_tools  # noqa: E402
from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchors,
    entities,
    fact_relevance,
    store,
)

EXPECTED_TOOLS = {
    "remember",
    "remember_batch",
    "recall",
    "anchor_get",
    "anchor_list",
    "catch_up",
    "forget",
    "set_memory_processed",
    "memory_get",
    "memory_graph",
    "memory_expand",
    "project_lookup",
    "project_impact",
    "tool_resource",
    "websearch_engine",
    "read_url",
    "usage_cost",
    "service_list",
    "service_send",
    "service_inbox",
    "service_start",
    "service_heartbeat",
    "service_probe",
    "service_register",
    "service_deregister",
}
ANCHOR_GET_KEYS = {"ok", "anchor", "summary_refresh_requested"}
ANCHOR_KEYS = {
    "entity_id",
    "facts",
    "kind",
    "memories",
    "name",
    "non_anchor_count",
    "priority",
    "related",
    "related_profiles",
    "related_profiles_remaining",
    "related_profiles_truncated",
    "summary",
    "truncated",
    "unjudged_count",
}
ANCHOR_LIST_KEYS = {"anchors", "count"}
ANCHOR_LIST_ITEM_KEYS = {
    "entity_id",
    "fact_count",
    "implicit",
    "kind",
    "last_used_at",
    "mention_count",
    "name",
    "priority",
    "summary_generating",
    "summary_preview",
    "summary_stale",
    "summary_status",
    "summary_truncated",
    "summary_updated_at",
    "total_fact_count",
    "unjudged_count",
    "use_count",
}
RECALL_KEYS = {
    "anchors",
    "anchors_relevance",
    "anchors_truncated",
    "candidates",
    "count",
    "dropped",
    "errors",
    "fallback_count",
    "filtered",
    "floor_fallback_count",
    "hint",
    "promoted_count",
    "promoted_lead",
    "related",
    "remaining",
    "rerank_fallback_count",
    "rerank_rejected_count",
    "rerank_rescued_count",
    "results",
    "status",
    "trace_id",
    "truncated",
    "truncated_by",
}
RECALL_ANCHOR_KEYS = {
    "entity_id",
    "facts",
    "kind",
    "match_kind",
    "matched_alias",
    "memories",
    "name",
    "non_anchor_count",
    "priority",
    "related",
    "score",
    "truncated",
    "unjudged_count",
}


def _seed(db: str, user_id: str) -> None:
    anchors.ensure_default_anchors(user_id, db_path=db)
    with store.connect(db) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO memory_nodes "
            "(node_id, layer, type, status, content_hash, title, source_file, "
            "created_at, updated_at, metadata) VALUES "
            "('m1', 'hot', '', 'active', 'm1', 'm1', '', '2026-12-23T10:00:00', "
            "'2026-12-23T10:00:00', ?)",
            (json.dumps({"fact": "我住在青禾", "importance": 5}, ensure_ascii=False),),
        )
    parsed = {
        "m1": {
            "entities": [
                {"name": "self", "role": "self", "aliases": ["我"]},
                {"name": "青禾"},
            ],
            "facts": [
                {
                    "subject": "self",
                    "predicate": "lives_in",
                    "object": "青禾",
                    "anchor_worthy": True,
                    "anchor_reason": "stable residence",
                    "functional": True,
                }
            ],
        }
    }
    entities.store_batch(parsed, db_path=db)
    validated = json.dumps(
        {
            "facts": [
                {
                    "id": "0",
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "stable residence of the subject",
                }
            ]
        }
    )
    with (
        mock.patch.object(llm_client, "is_configured", return_value=True),
        mock.patch.object(llm_client, "chat", return_value=validated),
    ):
        entities.store_facts(parsed, db_path=db)
    anchors.promote_entity(
        entities.entity_id("青禾"), explicit=True, kind="place", db_path=db
    )


class _FakePipeline:
    def run_query(
        self, request: object, limit: int, filters: object, name: str
    ) -> dict[str, Any]:
        return {
            "results": [],
            "related": [],
            "candidates": [],
            "status": "empty",
            "filtered": 0,
            "errors": [],
            "trace_id": "trace-test",
        }


class ModuleConvergenceBaselineTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        rerank_patch = mock.patch.object(
            fact_relevance.rerank, "get_reranker", return_value=None
        )
        rerank_patch.start()
        self.addCleanup(rerank_patch.stop)
        _seed(self.db, TenantContext.default_local().user_id)
        self._db_patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._db_patch.start()
        self.addCleanup(self._db_patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call(
        self,
        handler: Any,
        arguments: dict[str, Any],
    ) -> Any:
        with bind_tenant_context(TenantContext.default_local()):
            blocks: list[TextContent] = asyncio.run(handler(arguments))
        return json.loads(blocks[0].text)

    def test_import_smoke(self) -> None:
        module = importlib.import_module("agent_gateway.services.edge.server")
        self.assertTrue(callable(module.main))

    def test_tool_registry_snapshot(self) -> None:
        tools = asyncio.run(build_mcp_server().list_tools())
        self.assertEqual(len(tools), len(EXPECTED_TOOLS) + len(scan_skills()))
        self.assertLessEqual(EXPECTED_TOOLS, {tool.name for tool in tools})

    def test_anchor_get_and_list_response_shape(self) -> None:
        payload = self._call(server_anchor_tools._handle_anchor_get, {"anchor": "我"})
        self.assertEqual(set(payload), ANCHOR_GET_KEYS)
        self.assertTrue(payload["ok"])
        self.assertEqual(set(payload["anchor"]), ANCHOR_KEYS)
        self.assertEqual(payload["anchor"]["name"], "self")
        self.assertIsNone(payload["anchor"]["summary"])
        listed = self._call(server_anchor_tools._handle_anchor_list, {})
        self.assertEqual(set(listed), ANCHOR_LIST_KEYS)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(set(listed["anchors"][0]), ANCHOR_LIST_ITEM_KEYS)

    def test_recall_response_shape(self) -> None:
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_recall_tools,
                "_build_recall_pipeline",
                return_value=_FakePipeline(),
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(config, "memory_anchors_fuzzy_match", return_value=False),
            mock.patch.object(
                server_recall_tools, "memory_neuron_eval_freeze", return_value=True
            ),
        ):
            payload = self._call(
                server_recall_tools._handle_recall,
                {
                    "keywords": ["青禾"],
                    "query": "我准备从青禾出发",
                    "max_chars": 24000,
                },
            )
        self.assertEqual(set(payload), RECALL_KEYS)
        self.assertEqual(payload["status"], "empty")
        self.assertTrue(payload["anchors"])
        self.assertEqual(set(payload["anchors"][0]), RECALL_ANCHOR_KEYS)


if __name__ == "__main__":
    unittest.main()
