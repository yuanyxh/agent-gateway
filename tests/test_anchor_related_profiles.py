"""Synthetic tests for bounded read-only related anchor profile expansion."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.services.memory import anchors, entities, store  # noqa: E402
from agent_gateway.services.memory import anchor_relations  # noqa: E402


def _entity(connection: sqlite3.Connection, name: str) -> str:
    eid = entities.entity_id(name)
    connection.execute(
        "INSERT OR IGNORE INTO entities "
        "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
        "VALUES (?, ?, '', '[]', '{}', 't', 't')",
        (eid, name),
    )
    return str(eid)


def _anchor(
    connection: sqlite3.Connection, name: str, *, status: str = "active"
) -> str:
    eid = _entity(connection, name)
    connection.execute(
        "INSERT OR REPLACE INTO anchors "
        "(entity_id, kind, owner_user_id, priority, status, protected, implicit, role, "
        "use_count, created_at, updated_at, metadata) "
        "VALUES (?, '', '', 5, ?, 0, 0, '', 0, 't', 't', '{}')",
        (eid, status),
    )
    return eid


def _fact(
    connection: sqlite3.Connection,
    subject: str,
    predicate: str,
    obj: str,
    *,
    supports: int = 1,
    worthy: int | None = 1,
    evidence: list[str] | None = None,
) -> int:
    left = _entity(connection, subject)
    right = _entity(connection, obj)
    connection.execute(
        "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
        "created_at, metadata, valid_from, supports, contradicts, category, slot, "
        "polarity, confidence, anchor_worthy, anchor_reason, functional) "
        "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, '2025-01-01T00:00:00', ?, 0, '', '', "
        "'', 0.9, ?, '', 0)",
        (
            left,
            right,
            predicate,
            json.dumps({"evidence": evidence if evidence is not None else ["m1"]}),
            supports,
            worthy,
        ),
    )
    row = connection.execute(
        "SELECT edge_id FROM memory_edges WHERE from_id=? AND to_id=? "
        "AND type='fact' AND predicate=?",
        (left, right, predicate),
    ).fetchone()
    assert row is not None
    return int(row[0])


class RelatedProfilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) "
                "VALUES ('m1', 'hot', '', 'active', 'm1', 'm1', '', "
                "'2025-01-01T00:00:00', '2025-01-01T00:00:00', ?)",
                (json.dumps({"fact": "synthetic evidence"}),),
            )
            self.a = _anchor(connection, "Alpha")
            self.b = _anchor(connection, "Beta")
            self.c = _anchor(connection, "Gamma")
            self.d = _anchor(connection, "Delta")
            self.x = _anchor(connection, "Xeno")
            self.inactive = _anchor(connection, "Inactive", status="inactive")
            _entity(connection, "Plain")
            _fact(connection, "Alpha", "knows", "Beta", supports=2)
            _fact(connection, "Xeno", "references", "Alpha", supports=1)
            _fact(connection, "Beta", "located_in", "Gamma", supports=3)
            _fact(connection, "Gamma", "owns", "Delta", supports=4)
            _fact(connection, "Gamma", "back_ref", "Beta", supports=1)
            _fact(connection, "Beta", "hidden", "Inactive", supports=9)
            _fact(connection, "Gamma", "plain_ref", "Plain", supports=9)
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_three_hop_bfs_directions_cycles_and_skips(self) -> None:
        result = anchor_relations.related_anchor_profiles(
            self.a, max_anchors=3, max_hops=3, db_path=self.db
        )
        profiles = result["profiles"]
        ids = [item["entity_id"] for item in profiles]
        self.assertEqual(set(ids), {self.b, self.x, self.c, self.d})
        by_id = {item["entity_id"]: item for item in profiles}
        self.assertEqual(by_id[self.b]["depth"], 1)
        self.assertEqual(by_id[self.x]["depth"], 1)
        self.assertEqual(by_id[self.c]["depth"], 2)
        self.assertEqual(by_id[self.d]["depth"], 3)
        self.assertEqual(len(by_id[self.d]["via_path"]), 3)
        self.assertEqual(by_id[self.d]["via_path"][-1]["predicate"], "owns")
        self.assertEqual(by_id[self.d]["via_path"][-1]["direction"], "out")
        xeno_hop = by_id[self.x]["via_path"][0]
        self.assertEqual(xeno_hop["direction"], "in")
        self.assertEqual(xeno_hop["from_entity_id"], self.x)
        self.assertEqual(xeno_hop["to_entity_id"], self.a)
        self.assertNotIn(self.a, ids)
        self.assertNotIn(self.inactive, ids)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["remaining"], 0)
        beta_facts = by_id[self.b]["facts"]
        predicates = {fact["predicate"] for fact in beta_facts}
        self.assertIn("located_in", predicates)
        self.assertIn("hidden", predicates)

    def test_max_hops_one_limits_depth(self) -> None:
        result = anchor_relations.related_anchor_profiles(
            self.a, max_anchors=3, max_hops=1, db_path=self.db
        )
        self.assertEqual(
            {item["entity_id"] for item in result["profiles"]},
            {self.b, self.x},
        )

    def test_fanout_and_global_caps_report_truncation(self) -> None:
        fanout = anchor_relations.related_anchor_profiles(
            self.a, max_anchors=1, max_hops=1, db_path=self.db
        )
        self.assertEqual(len(fanout["profiles"]), 1)
        self.assertTrue(fanout["truncated"])
        self.assertGreaterEqual(fanout["remaining"], 1)
        capped = anchor_relations.related_anchor_profiles(
            self.a, max_anchors=3, max_hops=3, max_nodes=2, db_path=self.db
        )
        self.assertEqual(len(capped["profiles"]), 2)
        self.assertTrue(capped["truncated"])
        self.assertGreaterEqual(capped["remaining"], 1)

    def test_deferred_neighbor_not_recounted_or_accepted_later(self) -> None:
        result = anchor_relations.related_anchor_profiles(
            self.a, max_anchors=1, max_hops=2, db_path=self.db
        )
        ids = [item["entity_id"] for item in result["profiles"]]
        self.assertEqual(ids, [self.b, self.c])
        self.assertNotIn(self.x, ids)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["remaining"], 1)

    def test_per_anchor_fact_limit_reports_truncation(self) -> None:
        with store.connect(self.db) as connection:
            for index in range(12):
                _fact(
                    connection,
                    "Beta",
                    f"extra_{index:02d}",
                    "Gamma",
                    supports=1,
                )
            connection.commit()
        result = anchor_relations.related_anchor_profiles(
            self.a,
            max_anchors=3,
            max_hops=1,
            max_facts_per_anchor=10,
            db_path=self.db,
        )
        beta = next(item for item in result["profiles"] if item["entity_id"] == self.b)
        self.assertEqual(len(beta["facts"]), 10)
        self.assertTrue(beta["truncated"])
        self.assertGreaterEqual(beta["remaining"], 4)

    def test_anchor_profile_include_flag_is_opt_in(self) -> None:
        plain = anchors.anchor_profile(self.a, max_related=3, db_path=self.db)
        assert plain is not None
        self.assertNotIn("related_profiles", plain)
        expanded = anchors.anchor_profile(
            self.a,
            max_related=3,
            include_related_profiles=True,
            db_path=self.db,
        )
        assert expanded is not None
        self.assertIn("related_profiles", expanded)
        self.assertIn("related_profiles_truncated", expanded)
        self.assertIn("related_profiles_remaining", expanded)
        self.assertEqual(
            {item["entity_id"] for item in expanded["related_profiles"]},
            {self.b, self.x, self.c, self.d},
        )

    def test_shared_neighbor_edges_match_profile_and_neighbors(self) -> None:
        now_dt = datetime.now().astimezone()
        with store.connect(self.db) as connection:
            edges = anchor_relations.iter_neighbor_edges(connection, self.a, now_dt)
            neighbors = anchor_relations.anchor_neighbors(connection, self.a, now_dt)
        self.assertEqual(
            {
                (edge["neighbor_id"], edge["direction"], edge["predicate"])
                for edge in edges
            },
            {
                (self.b, "out", "knows"),
                (self.x, "in", "references"),
            },
        )
        self.assertEqual({item[0] for item in neighbors}, {self.b, self.x})
        profile = anchors.anchor_profile(self.a, max_related=10, db_path=self.db)
        assert profile is not None
        projected: list[dict[str, object]] = []
        seen: set[tuple[str, str]] = set()
        for edge in edges:
            key = (str(edge["neighbor_id"]), str(edge["predicate"]))
            if key in seen:
                continue
            seen.add(key)
            projected.append(
                {
                    "entity_id": str(edge["neighbor_id"]),
                    "name": str(edge["name"] or edge["neighbor_id"]),
                    "kind": str(edge["kind"] or ""),
                    "predicate": str(edge["predicate"]),
                    "supports": int(edge["supports"] or 0),
                }
            )
        self.assertEqual(profile["related"], projected)


if __name__ == "__main__":
    unittest.main()
