"""Tests for anchor_get and anchor_list MCP handlers."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.memory import anchors, entities, store  # noqa: E402


def _seed(db: str, user_id: str) -> None:
    anchors.ensure_default_anchors(user_id, db_path=db)
    with store.connect(db) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO memory_nodes "
            "(node_id, layer, type, status, content_hash, title, source_file, "
            "created_at, updated_at, metadata) VALUES "
            "('m1', 'hot', '', 'active', 'm1', 'm1', '', '2026-12-16T10:00:00', "
            "'2026-12-16T10:00:00', ?)",
            (json.dumps({"fact": "我住在DemoDistrict", "importance": 5}, ensure_ascii=False),),
        )
    parsed = {
        "m1": {
            "entities": [{"name": "我"}, {"name": "DemoDistrict"}],
            "facts": [
                {
                    "subject": "我",
                    "predicate": "lives_in",
                    "object": "DemoDistrict",
                }
            ],
        }
    }
    entities.store_batch(parsed, db_path=db)
    entities.store_facts(parsed, db_path=db)
    anchors.promote_entity(
        entities.entity_id("DemoDistrict"), explicit=True, kind="place", db_path=db
    )


class AnchorToolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = server_memory.DEFAULT_USER_ID
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        _seed(self.db, self.user_id)
        self._patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _call(self, handler, arguments):
        blocks = asyncio.run(handler(arguments))
        return json.loads(blocks[0].text)

    def test_anchor_get_by_alias_returns_full_profile(self):
        payload = self._call(server_memory._handle_anchor_get, {"anchor": "我"})
        self.assertTrue(payload["ok"])
        anchor = payload["anchor"]
        self.assertEqual(anchor["name"], "用户")
        self.assertEqual(anchor["facts"][0]["predicate"], "lives_in")
        self.assertEqual(anchor["facts"][0]["object"], "DemoDistrict")
        self.assertEqual(anchor["memories"][0]["id"], "m1")
        by_name = self._call(server_memory._handle_anchor_get, {"anchor": "DemoDistrict"})
        self.assertTrue(by_name["ok"])
        self.assertEqual(by_name["anchor"]["name"], "DemoDistrict")
        missing = self._call(server_memory._handle_anchor_get, {"anchor": "不存在"})
        self.assertEqual(missing["error_code"], "anchor_not_found")

    def test_anchor_list_hides_implicit_by_default(self):
        default = self._call(server_memory._handle_anchor_list, {})
        self.assertEqual([row["name"] for row in default["anchors"]], ["DemoDistrict"])
        with_implicit = self._call(
            server_memory._handle_anchor_list, {"include_implicit": True}
        )
        implicit = [row for row in with_implicit["anchors"] if row["implicit"]]
        self.assertEqual([row["name"] for row in implicit], ["用户"])
        filtered = self._call(server_memory._handle_anchor_list, {"query": "龙"})
        self.assertEqual([row["name"] for row in filtered["anchors"]], ["DemoDistrict"])

    def test_anchor_get_has_no_fact_or_memory_count_cap(self):
        anchor_id = entities.entity_id("DemoDistrict")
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
                    "created_at, metadata, valid_from, supports, contradicts) "
                    "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, 't', 1, 0) "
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
        payload = self._call(server_memory._handle_anchor_get, {"anchor": "DemoDistrict"})
        self.assertEqual(len(payload["anchor"]["facts"]), 12)
        self.assertEqual(len(payload["anchor"]["memories"]), 9)


if __name__ == "__main__":
    unittest.main()
