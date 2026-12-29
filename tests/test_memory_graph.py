"""Tests for the memory graph: node registry, edge traversal, and the tools."""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.mcp import server_memory_graph  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    entities,
    graph,
    graph_index,
    link,
    network,
    store,
)


class _GraphCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self._ctx_bind = bind_tenant_context(TenantContext.default_local())
        self._ctx_bind.__enter__()
        self.addCleanup(self._ctx_bind.__exit__, None, None, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def node_row(self, node_id: str) -> dict[str, Any]:
        node = store.get_node(node_id, db_path=self.db)
        assert node is not None
        return node

    def point_row(self, point_id: str) -> dict[str, Any]:
        node = store.find_node_by_point_id(point_id, db_path=self.db)
        assert node is not None
        return node

    def node(
        self,
        node_id: str,
        layer: str = "hot",
        status: str = "active",
        episode: str = "",
        **metadata: Any,
    ) -> None:
        store.upsert_node(
            node_id,
            layer=layer,
            status=status,
            metadata={"episode_id": episode, **metadata},
            db_path=self.db,
        )


class StoreTest(_GraphCase):
    def test_cold_node_id_is_deterministic_and_source_scoped(self) -> None:
        body = store.content_hash("same body")
        first = store.cold_node_id("a.md", body)
        self.assertEqual(first, store.cold_node_id("a.md", body))
        self.assertNotEqual(first, store.cold_node_id("b.md", body))

    def test_cold_point_id_is_a_stable_uuid(self) -> None:
        first = store.cold_point_id("a.md", "body")
        self.assertEqual(first, store.cold_point_id("a.md", "body"))
        self.assertNotEqual(first, store.cold_point_id("a.md", "other"))

    def test_batch_metadata_update_patches_many_rows(self) -> None:
        self.node("m1")
        self.node("m2")

        updated = store.batch_update_metadata(
            [("m1", {"relevance": 0.5}), ("m2", {"relevance": 0.9})],
            db_path=self.db,
        )

        self.assertEqual(updated, 2)
        self.assertEqual(self.node_row("m1")["metadata"]["relevance"], 0.5)
        self.assertEqual(self.node_row("m2")["metadata"]["relevance"], 0.9)

    def test_upsert_keeps_the_original_created_at(self) -> None:
        store.upsert_node(
            "m1", layer="hot", status="active", created_at="2026-01-01", db_path=self.db
        )
        store.upsert_node(
            "m1",
            layer="hot",
            status="superseded",
            created_at="2026-02-01",
            db_path=self.db,
        )
        node = self.node_row("m1")
        self.assertEqual(node["status"], "superseded")
        self.assertEqual(node["created_at"], "2026-01-01")

    def test_find_node_by_point_id(self) -> None:
        store.upsert_node(
            "cold:1",
            layer="cold",
            status="active",
            metadata={"point_id": "p1"},
            db_path=self.db,
        )
        self.assertEqual(self.point_row("p1")["node_id"], "cold:1")

    def test_find_node_by_legacy_point_id(self) -> None:
        store.upsert_node(
            "cold:1",
            layer="cold",
            status="active",
            metadata={"point_id": "p2", "legacy_ids": ["p1"]},
            db_path=self.db,
        )
        self.assertEqual(self.point_row("p1")["node_id"], "cold:1")

    def test_find_node_by_backfill_legacy_id(self) -> None:
        store.upsert_node(
            "cold:2",
            layer="cold",
            status="active",
            metadata={"point_id": "p3", "legacy_id": "p2"},
            db_path=self.db,
        )
        self.assertEqual(self.point_row("p2")["node_id"], "cold:2")


class GraphWalkTest(_GraphCase):
    def test_version_chain_walks_to_both_ends(self) -> None:
        for node_id in ("v1", "v2", "v3"):
            self.node(node_id)
        graph.add_edges(
            [("v2", "v1", "supersedes"), ("v3", "v2", "supersedes")], db_path=self.db
        )

        result = graph.walk("v2", "supersedes", db_path=self.db)

        self.assertEqual(
            {item["node_id"] for item in result["nodes"]}, {"v1", "v2", "v3"}
        )
        self.assertEqual(len(result["edges"]), 2)
        self.assertEqual(result["missing"], [])
        self.assertFalse(result["truncated"])

    def test_episode_star_walks_the_whole_group(self) -> None:
        for node_id in ("e1", "e2", "e3"):
            self.node(node_id, episode="ep1")
        graph.add_edges(
            [("e1", "e2", "episode"), ("e1", "e3", "episode")], db_path=self.db
        )

        result = graph.walk("e3", "episode", db_path=self.db)

        self.assertEqual(
            {item["node_id"] for item in result["nodes"]}, {"e1", "e2", "e3"}
        )

    def test_source_chain_reaches_sources_and_their_versions(self) -> None:
        for node_id in ("h1", "h2", "h3"):
            self.node(node_id)
        self.node("cold:1", layer="cold")
        graph.add_edges(
            [
                ("cold:1", "h2", "derived_from"),
                ("h3", "h2", "supersedes"),
                ("h2", "h1", "supersedes"),
            ],
            db_path=self.db,
        )

        result = graph.walk_sources("cold:1", db_path=self.db)

        self.assertEqual(
            {item["node_id"] for item in result["nodes"]},
            {"cold:1", "h1", "h2", "h3"},
        )

    def test_walk_reports_edges_to_unregistered_nodes(self) -> None:
        self.node("v2")
        graph.add_edge("v2", "gone", "supersedes", db_path=self.db)

        result = graph.walk("v2", "supersedes", db_path=self.db)

        self.assertEqual(result["missing"], ["gone"])

    def test_unknown_edge_type_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            graph.add_edge("a", "b", "similar", db_path=self.db)

    def test_has_edge_matches_symmetric_edges_either_way(self) -> None:
        graph.add_edge("a", "b", "disputes", db_path=self.db)

        self.assertTrue(graph.has_edge("a", "b", "disputes", db_path=self.db))
        self.assertTrue(graph.has_edge("b", "a", "disputes", db_path=self.db))
        self.assertFalse(graph.has_edge("a", "c", "disputes", db_path=self.db))

    def test_has_edge_keeps_direction_for_version_chains(self) -> None:
        graph.add_edge("new", "old", "supersedes", db_path=self.db)

        self.assertTrue(graph.has_edge("new", "old", "supersedes", db_path=self.db))
        self.assertFalse(graph.has_edge("old", "new", "supersedes", db_path=self.db))


class LinkTest(_GraphCase):
    def test_hot_write_records_node_supersede_and_episode(self) -> None:
        link.record_hot_memory(
            "m0",
            "old fact",
            {"episode_id": "ep1"},
            created_at="2026-02-01",
            db_path=self.db,
        )
        link.record_hot_memory(
            "m1",
            "new fact",
            {
                "episode_id": "ep1",
                "revision": 2,
                "visibility": "agent-specific",
                "owner_agent_id": "agent-a",
            },
            supersedes=("m0",),
            created_at="2026-03-01",
            db_path=self.db,
        )

        node = self.node_row("m1")
        self.assertEqual(node["layer"], "hot")
        self.assertEqual(node["metadata"]["episode_id"], "ep1")
        self.assertEqual(node["metadata"]["visibility"], "agent-specific")
        self.assertEqual(node["metadata"]["owner_agent_id"], "agent-a")
        self.assertEqual(node["metadata"]["fact"], "new fact")
        edge_types = {
            (edge["from_id"], edge["to_id"], edge["type"])
            for edge in graph.neighbors("m1", db_path=self.db)
        }
        self.assertIn(("m1", "m0", "supersedes"), edge_types)
        self.assertIn(("m1", "m0", "episode"), edge_types)

    def test_hot_write_mirrors_tags_and_confidence(self) -> None:
        link.record_hot_memory(
            "m2",
            "tagged fact",
            {"tags": ["bug", "", "workflow"], "confidence": 0.8},
            created_at="2026-03-02",
            db_path=self.db,
        )
        link.record_hot_memory(
            "m3",
            "plain fact",
            {},
            created_at="2026-03-02",
            db_path=self.db,
        )

        tagged = self.node_row("m2")["metadata"]
        self.assertEqual(tagged["tags"], ["bug", "workflow"])
        self.assertEqual(tagged["confidence"], 0.8)
        plain = self.node_row("m3")["metadata"]
        self.assertEqual(plain["tags"], [])
        self.assertEqual(plain["confidence"], 1.0)

    def test_hot_write_marks_title_truncation_and_importance_source(self) -> None:
        link.record_hot_memory("m4", "字" * 130, {}, db_path=self.db)
        link.record_hot_memory(
            "m5",
            "short",
            {"importance": 8, "importance_source": "scored"},
            db_path=self.db,
        )

        long_meta = self.node_row("m4")["metadata"]
        self.assertTrue(long_meta["title_truncated"])
        self.assertEqual(long_meta["importance_source"], "default")
        short_meta = self.node_row("m5")["metadata"]
        self.assertFalse(short_meta["title_truncated"])
        self.assertEqual(short_meta["importance_source"], "scored")

    def test_hot_write_keeps_an_explicit_importance_source(self) -> None:
        link.record_hot_memory(
            "m6",
            "fact",
            {"importance": 5, "importance_source": "scored"},
            db_path=self.db,
        )

        meta = self.node_row("m6")["metadata"]
        self.assertEqual(meta["importance_source"], "scored")

    def test_cold_write_marks_title_and_importance_source(self) -> None:
        node_id = link.record_cold_memory(
            "p9",
            "字" * 130,
            db_path=self.db,
            importance=8,
            importance_source="scored",
            protected=True,
        )

        meta = self.node_row(node_id)["metadata"]
        self.assertTrue(meta["title_truncated"])
        self.assertEqual(meta["importance_source"], "scored")
        self.assertTrue(meta["protected"])

    def test_cold_write_links_back_to_sources(self) -> None:
        self.node("h1")
        node_id = link.record_cold_memory(
            "p1",
            "summary",
            source_file="a.md",
            source_memory_ids=["h1"],
            episode_id="ep1",
            db_path=self.db,
        )

        node = self.node_row(node_id)
        self.assertEqual(node["layer"], "cold")
        self.assertEqual(node["source_file"], "a.md")
        self.assertEqual(node["metadata"]["fact"], "summary")
        edges = graph.neighbors(node_id, db_path=self.db)
        self.assertIn(
            (node_id, "h1", "derived_from"),
            {(edge["from_id"], edge["to_id"], edge["type"]) for edge in edges},
        )

    def test_cold_write_honours_importance(self) -> None:
        passed = link.record_cold_memory(
            "p1", "body", source_file="a.md", importance=8, db_path=self.db
        )
        defaulted = link.record_cold_memory(
            "p2", "body2", source_file="b.md", db_path=self.db
        )
        self.assertEqual(self.node_row(passed)["metadata"]["importance"], 8)
        self.assertEqual(self.node_row(defaulted)["metadata"]["importance"], 5)

    def test_cold_rewrite_keeps_the_previous_point_id(self) -> None:
        first = link.record_cold_memory(
            "p1", "body", source_file="a.md", db_path=self.db
        )
        second = link.record_cold_memory(
            "p2", "body", source_file="a.md", db_path=self.db
        )
        self.assertEqual(first, second)
        metadata = self.node_row(first)["metadata"]
        self.assertEqual(metadata["point_id"], "p2")
        self.assertIn("p1", metadata["legacy_ids"])

    def test_status_change_updates_the_node(self) -> None:
        self.node("m1")
        link.record_hot_status(
            ["m1"], "superseded", superseded_by="m2", db_path=self.db
        )

        self.assertEqual(self.node_row("m1")["status"], "superseded")


class ToolTest(_GraphCase):
    def test_memory_get_returns_the_hot_body(self) -> None:
        self.node("m1")
        hot = mock.Mock()
        hot.get.return_value = {"memory": "hello"}
        with (
            mock.patch.object(store, "graph_db_path", return_value=Path(self.db)),
            mock.patch.object(server_memory_graph, "get_hot_memory", return_value=hot),
        ):
            out = asyncio.run(server_memory_graph.handle_memory_get({"node_id": "m1"}))

        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual(data["content"], "hello")

    def test_memory_get_accepts_a_cold_point_id(self) -> None:
        store.upsert_node(
            "cold:1",
            layer="cold",
            status="active",
            metadata={"point_id": "p1"},
            db_path=self.db,
        )
        point = mock.Mock()
        point.payload = {"content": "cold body"}
        qdrant = mock.Mock()
        qdrant.retrieve.return_value = [point]
        with (
            mock.patch.object(store, "graph_db_path", return_value=Path(self.db)),
            mock.patch.object(server_memory_graph, "get_qdrant", return_value=qdrant),
        ):
            out = asyncio.run(server_memory_graph.handle_memory_get({"node_id": "p1"}))

        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual(data["content"], "cold body")

    def test_memory_expand_resolves_a_cold_point_id(self) -> None:
        store.upsert_node(
            "cold:1",
            layer="cold",
            status="active",
            metadata={"point_id": "p1"},
            db_path=self.db,
        )
        index = mock.Mock()
        index.expand.return_value = {"nodes": []}
        with (
            mock.patch.object(store, "graph_db_path", return_value=Path(self.db)),
            mock.patch.object(network, "neuron_of", return_value="n1"),
            mock.patch.object(graph_index, "current", return_value=index),
        ):
            out = asyncio.run(
                server_memory_graph.handle_memory_expand({"node_id": "p1"})
            )

        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual(data["node_id"], "cold:1")
        self.assertEqual(data["neuron_id"], "n1")

    def test_memory_graph_walks_the_version_chain(self) -> None:
        for node_id in ("v1", "v2"):
            self.node(node_id)
        graph.add_edge("v2", "v1", "supersedes", db_path=self.db)
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            out = asyncio.run(
                server_memory_graph.handle_memory_graph(
                    {"node_id": "v2", "edge": "supersedes"}
                )
            )

        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual({item["node_id"] for item in data["nodes"]}, {"v1", "v2"})

    def test_unknown_node_is_reported_not_raised(self) -> None:
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            out = asyncio.run(
                server_memory_graph.handle_memory_get({"node_id": "missing"})
            )

        self.assertFalse(json.loads(out[0].text)["found"])


class SchemaTest(unittest.TestCase):
    def test_tool_enum_matches_edge_types(self) -> None:
        from agent_gateway.services.mcp.server_tool_schema import build_tools

        tool = next(item for item in build_tools() if item.name == "memory_graph")
        self.assertEqual(
            tuple(tool.input_schema["properties"]["edge"]["enum"]),
            (*graph.EDGE_TYPES, "synapse", "associative"),
        )


class NeuronGraphToolTest(_GraphCase):
    def setUp(self) -> None:
        super().setUp()
        from agent_gateway.services.memory import network

        self.network = network
        for node_id, episode in (("h1", "ep_a"), ("h2", "ep_b")):
            self.node(node_id, episode=episode)
            network.ensure_neuron(
                {"neuron_id": episode, "episode_id": episode}, db_path=self.db
            )
            network.upsert_member(episode, node_id, db_path=self.db)
        network.upsert_synapse(
            {"from_neuron": "ep_a", "to_neuron": "ep_b", "weight": 0.8},
            db_path=self.db,
        )

    def test_synapse_edge_returns_neighbour(self) -> None:
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            out = asyncio.run(
                server_memory_graph.handle_memory_graph(
                    {"node_id": "h1", "edge": "synapse"}
                )
            )
        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual(data["group"], "ep_a")
        self.assertEqual(data["links"][0]["group"], "ep_b")
        self.assertAlmostEqual(data["links"][0]["weight"], 0.8)

    def test_associative_edge_returns_path(self) -> None:
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            out = asyncio.run(
                server_memory_graph.handle_memory_graph(
                    {"node_id": "h1", "edge": "associative"}
                )
            )
        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual(data["group"], "ep_a")
        visited = {item["neuron_id"] for item in data["activated"]}
        self.assertEqual(visited, {"ep_a", "ep_b"})
        self.assertFalse(data["no_neighbor"])

    def test_associative_edge_flags_a_missing_neighbour(self) -> None:
        self.node("h3", episode="ep_c")
        self.network.ensure_neuron(
            {"neuron_id": "ep_c", "episode_id": "ep_c"}, db_path=self.db
        )
        self.network.upsert_member("ep_c", "h3", db_path=self.db)

        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            out = asyncio.run(
                server_memory_graph.handle_memory_graph(
                    {"node_id": "h3", "edge": "associative"}
                )
            )

        data = json.loads(out[0].text)
        self.assertTrue(data["found"])
        self.assertEqual(data["group"], "ep_c")
        self.assertEqual([item["neuron_id"] for item in data["activated"]], ["ep_c"])
        self.assertTrue(data["no_neighbor"])


class FactFromDataTest(unittest.TestCase):
    def test_strips_mem0_context_suffix(self) -> None:
        self.assertEqual(link.fact_from_data("正文\nContext: 背景"), "正文")

    def test_plain_body_is_unchanged(self) -> None:
        self.assertEqual(link.fact_from_data("正文"), "正文")


class EdgePredicateTest(_GraphCase):
    def test_merge_fact_writes_predicate_column(self) -> None:
        with store.connect(self.db) as connection:
            action = entities.merge_fact(
                connection,
                {"subject": "alpha", "predicate": "为", "object": "beta"},
                "mem-1",
            )

        self.assertEqual(action, "inserted")
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT type, predicate FROM memory_edges"
            ).fetchone()
        self.assertEqual(tuple(row), ("fact", "为"))

    def test_same_pair_keeps_distinct_predicates(self) -> None:
        with store.connect(self.db) as connection:
            for predicate in ("为", "包含"):
                entities.merge_fact(
                    connection,
                    {"subject": "alpha", "predicate": predicate, "object": "beta"},
                    f"mem-{predicate}",
                )

        with store.connect(self.db) as connection:
            count = connection.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[
                0
            ]
        self.assertEqual(count, 2)

    def test_v4_upgrade_moves_free_text_types(self) -> None:
        with sqlite3.connect(self.db) as raw:
            raw.executescript(
                """
                CREATE TABLE memory_edges (
                  edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
                  from_id TEXT NOT NULL, to_id TEXT NOT NULL, type TEXT NOT NULL,
                  weight REAL DEFAULT 1.0, created_at TEXT NOT NULL, metadata TEXT,
                  valid_from TEXT, valid_to TEXT, supports INTEGER DEFAULT 1,
                  contradicts INTEGER DEFAULT 0, UNIQUE(from_id, to_id, type)
                );
                INSERT INTO memory_edges (from_id, to_id, type, created_at)
                  VALUES ('a', 'b', '为', 't');
                INSERT INTO memory_edges (from_id, to_id, type, created_at)
                  VALUES ('a', 'c', 'episode', 't');
                """
            )
            store.upgrade_edges_v4(raw)

        with sqlite3.connect(self.db) as raw:
            rows = raw.execute(
                "SELECT type, predicate FROM memory_edges ORDER BY to_id"
            ).fetchall()
        self.assertEqual(rows, [("fact", "为"), ("episode", "")])


V3_EDGES_DDL = """
CREATE TABLE memory_edges (
  edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
  from_id TEXT NOT NULL, to_id TEXT NOT NULL, type TEXT NOT NULL,
  weight REAL DEFAULT 1.0, created_at TEXT NOT NULL, metadata TEXT,
  valid_from TEXT, valid_to TEXT, supports INTEGER DEFAULT 1,
  contradicts INTEGER DEFAULT 0, UNIQUE(from_id, to_id, type)
);
"""


class EdgeUpgradeFailureTest(_GraphCase):
    def _seed_v3(self) -> None:
        with sqlite3.connect(self.db) as raw:
            raw.executescript(V3_EDGES_DDL)
            raw.execute("PRAGMA user_version=3")
            raw.executemany(
                "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
                "VALUES (?, ?, ?, 't')",
                [("a", "b", "为"), ("a", "c", "episode")],
            )

    def test_failed_upgrade_keeps_v3_table(self) -> None:
        self._seed_v3()
        with mock.patch.object(store, "CONTROLLED_EDGE_TYPES", ("fact'",)):
            with self.assertRaises(sqlite3.OperationalError):
                with store.connect(self.db):
                    pass

        with sqlite3.connect(self.db) as raw:
            rows = raw.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[0]
            renamed = raw.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='memory_edges_v3'"
            ).fetchone()[0]
        self.assertEqual(rows, 2)
        self.assertEqual(renamed, 0)

    def test_auto_upgrade_writes_backup(self) -> None:
        self._seed_v3()

        with store.connect(self.db):
            pass

        backups = list(Path(self.db).parent.glob("*.pre-v4-*.sqlite"))
        self.assertEqual(len(backups), 1)

    def test_auto_upgrade_reuses_existing_backup(self) -> None:
        self._seed_v3()
        existing = Path(self.db).with_name(f"{Path(self.db).stem}.pre-v4-keep.sqlite")
        existing.write_bytes(b"")

        with store.connect(self.db):
            pass

        backups = list(Path(self.db).parent.glob("*.pre-v4-*.sqlite"))
        self.assertEqual(backups, [existing])


class FactEdgeGuardTest(_GraphCase):
    def test_add_edge_rejects_fact_type(self) -> None:
        with self.assertRaises(ValueError):
            graph.add_edge("a", "b", "fact", db_path=self.db)


if __name__ == "__main__":
    unittest.main()
