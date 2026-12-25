"""Tests for anchor_get and anchor_list MCP handlers."""

import json
import os
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from mcp.types import TextContent
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

_T = TypeVar("_T")


async def _resolve(awaitable: Awaitable[_T]) -> _T:
    return await awaitable


import asyncio  # noqa: E402

from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.mcp import server_anchor_tools  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchors,
    entities,
    store,
)


def _seed(db: str, user_id: str) -> None:
    anchors.ensure_default_anchors(user_id, db_path=db)
    with store.connect(db) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO memory_nodes "
            "(node_id, layer, type, status, content_hash, title, source_file, "
            "created_at, updated_at, metadata) VALUES "
            "('m1', 'hot', '', 'active', 'm1', 'm1', '', '2026-12-16T10:00:00', "
            "'2026-12-16T10:00:00', ?)",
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


class AnchorToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = TenantContext.default_local().user_id
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        _seed(self.db, self.user_id)
        self._patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call(
        self,
        handler: Callable[[dict[str, Any]], Awaitable[list[TextContent]]],
        arguments: dict[str, Any],
    ) -> Any:
        with bind_tenant_context(TenantContext.default_local()):
            blocks = asyncio.run(_resolve(handler(arguments)))
        return json.loads(blocks[0].text)

    def test_anchor_get_by_alias_returns_full_profile(self) -> None:
        payload = self._call(server_anchor_tools._handle_anchor_get, {"anchor": "我"})
        self.assertTrue(payload["ok"])
        anchor = payload["anchor"]
        self.assertEqual(anchor["name"], "self")
        self.assertEqual(anchor["facts"][0]["predicate"], "lives_in")
        self.assertEqual(anchor["facts"][0]["object"], "青禾")
        self.assertEqual(anchor["memories"][0]["id"], "m1")
        by_name = self._call(server_anchor_tools._handle_anchor_get, {"anchor": "青禾"})
        self.assertTrue(by_name["ok"])
        self.assertEqual(by_name["anchor"]["name"], "青禾")
        missing = self._call(
            server_anchor_tools._handle_anchor_get, {"anchor": "不存在"}
        )
        self.assertEqual(missing["error_code"], "anchor_not_found")

    def test_anchor_list_hides_implicit_by_default(self) -> None:
        default = self._call(server_anchor_tools._handle_anchor_list, {})
        self.assertEqual([row["name"] for row in default["anchors"]], ["青禾"])
        with_implicit = self._call(
            server_anchor_tools._handle_anchor_list, {"include_implicit": True}
        )
        implicit = [row for row in with_implicit["anchors"] if row["implicit"]]
        self.assertEqual([row["name"] for row in implicit], ["self"])
        filtered = self._call(server_anchor_tools._handle_anchor_list, {"query": "青"})
        self.assertEqual([row["name"] for row in filtered["anchors"]], ["青禾"])

    def test_anchor_get_has_no_fact_or_memory_count_cap(self) -> None:
        anchor_id = entities.entity_id("青禾")
        with store.connect(self.db) as connection:
            for index in range(12):
                obj = entities.entity_id(f"目标{index}")
                connection.execute(
                    "INSERT OR IGNORE INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                    (obj, f"目标{index}"),
                )
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
                    "created_at, metadata, valid_from, supports, contradicts, "
                    "anchor_worthy, anchor_reason, functional) "
                    "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, 't', 1, 0, 1, '', NULL) "
                    "ON CONFLICT(from_id, to_id, type, predicate) DO UPDATE SET supports=1",
                    (
                        anchor_id,
                        obj,
                        f"rel_{index:02d}",
                        json.dumps({"evidence": ([f"e{index}"] if index < 9 else [])}),
                    ),
                )
            for index in range(9):
                connection.execute(
                    "INSERT OR REPLACE INTO memory_nodes "
                    "(node_id, layer, type, status, content_hash, title, source_file, "
                    "created_at, updated_at, metadata) VALUES "
                    "(?, 'hot', '', 'active', ?, ?, '', 't', 't', ?)",
                    (
                        f"e{index}",
                        f"e{index}",
                        f"e{index}",
                        json.dumps({"fact": f"evidence {index}"}),
                    ),
                )
        payload = self._call(server_anchor_tools._handle_anchor_get, {"anchor": "青禾"})
        self.assertEqual(len(payload["anchor"]["facts"]), 12)
        self.assertEqual(len(payload["anchor"]["memories"]), 9)


if __name__ == "__main__":
    unittest.main()
