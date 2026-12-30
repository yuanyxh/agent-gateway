import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest

from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

SLASH_TMP = "/" + "tmp"


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "repair_memory_graph.py"
_spec = importlib.util.spec_from_file_location("repair_memory_graph", _SCRIPT)
assert _spec is not None and _spec.loader is not None
repair: ModuleType = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repair)

SCHEMA = """
CREATE TABLE memory_nodes (
  node_id TEXT PRIMARY KEY, layer TEXT, status TEXT, title TEXT, metadata TEXT
);
CREATE TABLE entities (entity_id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE memory_edges (
  edge_id INTEGER PRIMARY KEY AUTOINCREMENT, from_id TEXT, to_id TEXT,
  type TEXT, predicate TEXT, metadata TEXT
);
"""


class RepairMemoryGraphTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "graph.sqlite"
        self.trash = Path(self._tmp.name) / "trash"
        connection = sqlite3.connect(self.db)
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO memory_nodes VALUES (?, '', 'active', ?, ?)",
            [
                ("n1", "长" * 130, json.dumps({"importance": 9})),
                ("n2", "short", json.dumps({"importance": 5})),
            ],
        )
        connection.execute("INSERT INTO entities VALUES ('e1', 'entity')")
        connection.executemany(
            "INSERT INTO memory_edges (from_id, to_id, type) VALUES (?, ?, 'fact')",
            [("n1", "e1"), ("missing-a", "e1"), ("n1", "missing-b")],
        )
        connection.commit()
        connection.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def metadata(self, node_id: str) -> dict[str, Any]:
        connection = sqlite3.connect(self.db)
        try:
            raw = connection.execute(
                "SELECT metadata FROM memory_nodes WHERE node_id=?", (node_id,)
            ).fetchone()[0]
        finally:
            connection.close()
        metadata: dict[str, Any] = json.loads(raw)
        return metadata

    def test_default_db_prefers_gateway_home(self) -> None:
        with mock.patch.dict(
            os.environ, {"GATEWAY_HOME": f"{SLASH_TMP}/gh"}, clear=False
        ):
            self.assertEqual(repair.default_db(), f"{SLASH_TMP}/gh/memory_graph.sqlite")

    def test_default_db_requires_gateway_home(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "GATEWAY_HOME"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(SystemExit):
                repair.default_db()

    def test_dry_run_reports_without_changing(self) -> None:
        report = repair.run(self.db, apply=False, trash_dir=self.trash)

        self.assertEqual(report["dangling_edges"], 2)
        self.assertEqual(report["metadata_importance_missing"], 2)
        connection = sqlite3.connect(self.db)
        try:
            edges = connection.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[
                0
            ]
        finally:
            connection.close()
        self.assertEqual(edges, 3)

    def test_apply_removes_dangling_and_backfills(self) -> None:
        report = repair.run(self.db, apply=True, trash_dir=self.trash)

        self.assertEqual(report["deleted_edges"], 2)
        self.assertEqual(report["dangling_after"], 0)
        self.assertTrue(Path(report["backup"]).is_file())
        self.assertEqual(self.metadata("n1")["importance_source"], "scored")
        self.assertTrue(self.metadata("n1")["title_truncated"])
        self.assertEqual(self.metadata("n2")["importance_source"], "default")
        self.assertFalse(self.metadata("n2")["title_truncated"])
        connection = sqlite3.connect(self.db)
        try:
            edges = connection.execute(
                "SELECT from_id, to_id FROM memory_edges"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(edges, [("n1", "e1")])


RICH_SCHEMA = """
CREATE TABLE memory_nodes (
  node_id TEXT PRIMARY KEY, layer TEXT, status TEXT, title TEXT,
  metadata TEXT, source_file TEXT DEFAULT '', owner_scope_id TEXT DEFAULT '',
  created_at TEXT DEFAULT '', updated_at TEXT DEFAULT ''
);
CREATE TABLE entities (entity_id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE memory_edges (
  edge_id INTEGER PRIMARY KEY AUTOINCREMENT, from_id TEXT NOT NULL,
  to_id TEXT NOT NULL, type TEXT NOT NULL, predicate TEXT NOT NULL DEFAULT '',
  weight REAL DEFAULT 1.0, created_at TEXT NOT NULL, metadata TEXT,
  scope_id TEXT NOT NULL DEFAULT '',
  UNIQUE(from_id, to_id, type, predicate)
);
"""


class RepairMemoryGraphRichTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "graph.sqlite"
        self.trash = self.root / "trash"
        self.alpha = self.root / "alpha"
        self.beta = self.root / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()
        self.projects = self.root / "projects.json"
        self.projects.write_text(
            json.dumps(
                {
                    "projects": [
                        {"root": str(self.alpha)},
                        {"root": str(self.beta)},
                    ]
                }
            ),
            encoding="utf-8",
        )
        connection = sqlite3.connect(self.db)
        connection.executescript(RICH_SCHEMA)
        nodes = [
            (
                "a",
                "hot",
                "active",
                "fact-a",
                json.dumps(
                    {
                        "importance": 8,
                        "importance_source": "default",
                        "project": "alpha",
                        "source_files": [str(self.beta / "src" / "x.py")],
                        "point_id": "point-a",
                    }
                ),
                "",
                "local",
                "2026-01-01T00:00:00",
                "",
            ),
            (
                "b",
                "hot",
                "active",
                "fact-b",
                json.dumps({"importance": 5, "point_id": "point-b"}),
                "",
                "local",
                "2026-01-02T00:00:00",
                "",
            ),
            (
                "c",
                "cold",
                "archived",
                "fact-c",
                json.dumps({"point_id": "point-c"}),
                "",
                "local",
                "2025-12-01T00:00:00",
                "",
            ),
            (
                "d",
                "hot",
                "active",
                "fact-d",
                json.dumps({"legacy_ids": ["legacy-x"], "point_id": "point-d"}),
                "",
                "local",
                "2026-01-03T00:00:00",
                "",
            ),
            (
                "e",
                "hot",
                "active",
                "fact-e",
                json.dumps({"supersedes": ["c"], "point_id": "point-e"}),
                "",
                "local",
                "2026-01-04T00:00:00",
                "",
            ),
            (
                "x",
                "hot",
                "active",
                "fact-x",
                json.dumps({"importance": 5, "point_id": "point-x"}),
                "",
                "local",
                "2026-01-01T00:00:00",
                "",
            ),
            (
                "y",
                "hot",
                "active",
                "fact-y",
                json.dumps({"importance": 5, "point_id": "point-y"}),
                "",
                "local",
                "2026-01-05T00:00:00",
                "",
            ),
            (
                "g",
                "hot",
                "active",
                "fact-g",
                json.dumps({"importance": 5, "point_id": "point-g"}),
                "",
                "local",
                "2026-01-01T00:00:00",
                "",
            ),
            (
                "h",
                "hot",
                "active",
                "fact-h",
                json.dumps({"importance": 5, "point_id": "point-h"}),
                "",
                "local",
                "2026-01-01T00:00:00",
                "",
            ),
            (
                "i",
                "cold",
                "active",
                "fact-i",
                json.dumps({"importance": 5, "point_id": "point-i"}),
                "",
                "local",
                "2026-01-01T00:00:00",
                "",
            ),
            (
                "j",
                "cold",
                "active",
                "fact-j",
                json.dumps({"importance": 5, "point_id": "point-j"}),
                "",
                "local",
                "2026-01-06T00:00:00",
                "",
            ),
            (
                "k",
                "hot",
                "active",
                "fact-k",
                json.dumps(
                    {
                        "importance": 5,
                        "disputed": True,
                        "disputed_by": "missing-peer",
                        "dispute_reason": "stale",
                        "point_id": "point-k",
                    }
                ),
                "",
                "local",
                "2026-01-07T00:00:00",
                "",
            ),
        ]
        connection.executemany(
            "INSERT INTO memory_nodes VALUES (?,?,?,?,?,?,?,?,?)", nodes
        )
        connection.execute("INSERT INTO entities VALUES ('ent', 'entity')")
        connection.executemany(
            "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
            "VALUES (?, ?, ?, '2026-01-01T00:00:00')",
            [
                ("a", "legacy-x", "supersedes"),
                ("missing-dispute", "ent", "disputes"),
                ("missing-fact", "ent", "fact"),
                ("x", "y", "disputes"),
                ("g", "h", "disputes"),
                ("i", "j", "disputes"),
            ],
        )
        connection.commit()
        connection.close()

    def run_repair(self, **kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = repair.run(
            self.db,
            trash_dir=self.trash,
            projects_file=str(self.projects),
            **kwargs,
        )
        return result

    def node(self, node_id: str) -> dict[str, Any]:
        connection = sqlite3.connect(self.db)
        try:
            row = connection.execute(
                "SELECT status, metadata FROM memory_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
        finally:
            connection.close()
        return {"status": row[0], "meta": json.loads(row[1] or "{}")}

    def edges(self) -> set[tuple[str, str, str]]:
        connection = sqlite3.connect(self.db)
        try:
            rows = connection.execute(
                "SELECT from_id, to_id, type FROM memory_edges"
            ).fetchall()
        finally:
            connection.close()
        return {(str(a), str(b), str(kind)) for a, b, kind in rows}

    def edge_scopes(self) -> dict[tuple[str, str, str], str]:
        connection = sqlite3.connect(self.db)
        try:
            rows = connection.execute(
                "SELECT from_id, to_id, type, scope_id FROM memory_edges"
            ).fetchall()
        finally:
            connection.close()
        return {
            (str(a), str(b), str(kind)): str(scope or "") for a, b, kind, scope in rows
        }

    def test_dry_run_reports_plan_without_changing_graph(self) -> None:
        report = self.run_repair(apply=False)

        self.assertEqual(report["dangling_edges"], 3)
        self.assertEqual(report["resolvable_supersedes"], 1)
        self.assertEqual(report["dispute_retire"], 2)
        self.assertEqual(report["dispute_retire_hot"], 1)
        self.assertEqual(report["dispute_retire_cold"], 1)
        self.assertEqual(report["dispute_skipped"], {"same_created_at": 1})
        self.assertEqual(report["importance_source_mismatch"], 1)
        self.assertEqual(report["disputed_flags_to_clear"], 1)
        self.assertEqual(report["project_updates"], 1)
        self.assertEqual(self.node("a")["status"], "active")
        self.assertIn(("a", "legacy-x", "supersedes"), self.edges())
        self.assertEqual(self.node("i")["status"], "active")

    def test_apply_repairs_edges_metadata_projects_and_disputes(self) -> None:
        async def fake_call(
            _socket: str, db: str, method: str, params: dict[str, Any]
        ) -> dict[str, Any]:
            if method == "rest.memories.status":
                body = params["body"]
                connection = sqlite3.connect(db)
                for older in body["memory_ids"]:
                    row = connection.execute(
                        "SELECT metadata FROM memory_nodes WHERE node_id=?", (older,)
                    ).fetchone()
                    meta = json.loads(row[0] or "{}")
                    meta["status"] = "superseded"
                    meta["superseded_by"] = body["superseded_by"]
                    connection.execute(
                        "UPDATE memory_nodes SET status='superseded', metadata=? "
                        "WHERE node_id=?",
                        (json.dumps(meta, ensure_ascii=False), older),
                    )
                    connection.execute(
                        "INSERT OR IGNORE INTO memory_edges "
                        "(from_id, to_id, type, predicate, created_at) "
                        "VALUES (?, ?, 'supersedes', '', '2026-01-01T00:00:00')",
                        (body["superseded_by"], older),
                    )
                connection.commit()
                connection.close()
                return {
                    "status_code": 200,
                    "body": {
                        "updated": len(body["memory_ids"]),
                        "failed": 0,
                        "failed_ids": [],
                    },
                }
            return {"updated": 1, "failed": []}

        with mock.patch.object(
            repair, "_worker_call", side_effect=fake_call
        ) as worker_call:
            report = self.run_repair(
                apply=True, worker_socket=str(self.root / "worker.sock")
            )

        self.assertEqual(report["resolved_edges"], 1)
        self.assertEqual(report["deleted_edges"], 2)
        self.assertEqual(report["restored_supersedes_edges"], 1)
        self.assertEqual(report["retired_disputes"], 1)
        self.assertEqual(report["retired_disputes_cold"], 1)
        self.assertEqual(report["dangling_after"], 0)
        self.assertTrue(Path(report["backup"]).is_file())
        edges = self.edges()
        self.assertIn(("a", "d", "supersedes"), edges)
        self.assertIn(("e", "c", "supersedes"), edges)
        self.assertIn(("y", "x", "supersedes"), edges)
        self.assertIn(("j", "i", "supersedes"), edges)
        scopes = self.edge_scopes()
        self.assertEqual(scopes[("a", "d", "supersedes")], "local")
        self.assertEqual(scopes[("e", "c", "supersedes")], "local")
        self.assertEqual(scopes[("j", "i", "supersedes")], "local")
        self.assertNotIn(("missing-dispute", "ent", "disputes"), edges)
        self.assertNotIn(("missing-fact", "ent", "fact"), edges)
        self.assertEqual(self.node("x")["status"], "superseded")
        self.assertEqual(self.node("x")["meta"]["superseded_by"], "y")
        self.assertEqual(self.node("i")["status"], "superseded")
        self.assertEqual(self.node("i")["meta"]["superseded_by"], "j")
        self.assertFalse(self.node("k")["meta"]["disputed"])
        self.assertEqual(self.node("k")["meta"]["disputed_by"], "")
        self.assertEqual(self.node("k")["meta"]["importance_source"], "default")
        self.assertFalse(self.node("k")["meta"]["title_truncated"])
        self.assertEqual(self.node("g")["status"], "active")
        self.assertEqual(self.node("a")["meta"]["importance_source"], "scored")
        self.assertEqual(self.node("a")["meta"]["project"], "beta")
        self.assertFalse(self.node("e")["meta"]["title_truncated"])
        methods = [call.args[2] for call in worker_call.await_args_list]
        self.assertIn("rest.memories.status", methods)
        self.assertIn("maintenance.patch_memory_payload", methods)
        payload_call = next(
            call
            for call in worker_call.await_args_list
            if call.args[2] == "maintenance.patch_memory_payload"
        )
        items = payload_call.args[3]["items"]
        by_id = {item["point_id"]: item["payload"] for item in items}
        self.assertEqual(by_id["point-a"]["importance_source"], "scored")
        self.assertEqual(by_id["point-a"]["project"], "beta")
        self.assertIn("title_truncated", by_id["point-a"])
        self.assertEqual(by_id["point-i"]["status"], "superseded")
        self.assertEqual(by_id["point-i"]["superseded_by"], "j")
        self.assertFalse(by_id["point-k"]["disputed"])
        self.assertEqual(by_id["point-k"]["disputed_by"], "")

    def test_skip_metadata_leaves_provenance_for_payload_sync_later(self) -> None:
        async def fake_call(
            _socket: str, _db: str, method: str, _params: dict[str, Any]
        ) -> dict[str, Any]:
            if method == "rest.memories.status":
                return {
                    "status_code": 200,
                    "body": {"updated": 1, "failed": 0, "failed_ids": []},
                }
            return {"updated": 1, "failed": []}

        with mock.patch.object(repair, "_worker_call", side_effect=fake_call) as call:
            report = self.run_repair(
                apply=True,
                skip_metadata=True,
                worker_socket=str(self.root / "worker.sock"),
            )

        self.assertEqual(report["dangling_after"], 0)
        self.assertEqual(self.node("a")["meta"]["importance_source"], "default")
        self.assertEqual(self.node("a")["meta"]["project"], "alpha")
        self.assertIn("title_truncated", self.node("e")["meta"])
        self.assertNotIn("importance_source", self.node("e")["meta"])
        self.assertTrue(self.node("k")["meta"]["disputed"])
        methods = [item.args[2] for item in call.await_args_list]
        self.assertNotIn("maintenance.patch_memory_payload", methods)

    def test_payload_sync_failure_rolls_back_graph_changes(self) -> None:
        async def failing_call(
            _socket: str, _db: str, method: str, _params: dict[str, Any]
        ) -> dict[str, Any]:
            if method == "rest.memories.status":
                return {
                    "status_code": 200,
                    "body": {"updated": 1, "failed": 0, "failed_ids": []},
                }
            return {"error": "unknown method"}

        with mock.patch.object(repair, "_worker_call", side_effect=failing_call):
            report = self.run_repair(
                apply=True, worker_socket=str(self.root / "worker.sock")
            )

        self.assertIn("graph changes not applied", report.get("error", ""))
        self.assertEqual(self.node("a")["meta"]["importance_source"], "default")
        self.assertIn(("a", "legacy-x", "supersedes"), self.edges())

    def test_apply_without_worker_socket_refuses_unsynced_metadata(self) -> None:
        report = self.run_repair(apply=True)

        self.assertIn("requires --worker-socket", report.get("error", ""))
        self.assertEqual(self.node("a")["meta"]["importance_source"], "default")
        self.assertIn(("a", "legacy-x", "supersedes"), self.edges())

    def test_cross_layer_dispute_retires_older_hot(self) -> None:
        connection = sqlite3.connect(self.db)
        try:
            connection.execute(
                "INSERT INTO memory_nodes VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "m1",
                    "hot",
                    "active",
                    "fact-m1",
                    json.dumps({"importance": 5, "point_id": "point-m1"}),
                    "",
                    "local",
                    "2026-01-01T00:00:00",
                    "",
                ),
            )
            connection.execute(
                "INSERT INTO memory_nodes VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "m2",
                    "cold",
                    "active",
                    "fact-m2",
                    json.dumps({"importance": 5, "point_id": "point-m2"}),
                    "",
                    "local",
                    "2026-01-02T00:00:00",
                    "",
                ),
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
                "VALUES ('m1', 'm2', 'disputes', '2026-01-01T00:00:00')"
            )
            connection.commit()
            plan = repair.plan_disputes(connection, protect_importance=9)
        finally:
            connection.close()
        self.assertEqual(plan["retire"].get("m1"), "m2")
        self.assertNotIn("m1", plan["cold_retire"])

    def test_protect_importance_threshold_and_malformed_metadata(self) -> None:
        path = self.root / "disputes.sqlite"
        connection = sqlite3.connect(path)
        try:
            connection.executescript(RICH_SCHEMA)
            rows = [
                ("p1", "hot", "active", "p1", json.dumps({"importance": "bad"})),
                ("p2", "hot", "active", "p2", json.dumps({"importance": 5})),
                ("q1", "hot", "active", "q1", json.dumps({"importance": 7})),
                ("q2", "hot", "active", "q2", json.dumps({"importance": 5})),
            ]
            connection.executemany(
                "INSERT INTO memory_nodes (node_id, layer, status, title, metadata, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (node_id, layer, status, title, meta, f"2026-01-0{index}T00:00:00")
                    for index, (node_id, layer, status, title, meta) in enumerate(
                        rows, start=1
                    )
                ],
            )
            connection.executemany(
                "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
                "VALUES (?, ?, 'disputes', '2026-01-01T00:00:00')",
                [("p1", "p2"), ("q1", "q2")],
            )
            connection.commit()
            plan = repair.plan_disputes(connection, protect_importance=6)
        finally:
            connection.close()
        self.assertEqual(plan["retire"].get("p1"), "p2")
        self.assertNotIn("q1", plan["retire"])
        self.assertEqual(plan["skipped"].get("high_importance"), 1)

    def test_cold_dispute_without_point_id_is_skipped(self) -> None:
        path = self.root / "cold-dispute.sqlite"
        connection = sqlite3.connect(path)
        try:
            connection.executescript(RICH_SCHEMA)
            connection.executemany(
                "INSERT INTO memory_nodes (node_id, layer, status, title, metadata, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("c1", "cold", "active", "c1", "{}", "2026-01-01T00:00:00"),
                    (
                        "c2",
                        "cold",
                        "active",
                        "c2",
                        json.dumps({"point_id": "point-c2"}),
                        "2026-01-02T00:00:00",
                    ),
                ],
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
                "VALUES ('c1', 'c2', 'disputes', '2026-01-01T00:00:00')"
            )
            connection.commit()
            plan = repair.plan_disputes(connection, protect_importance=9)
        finally:
            connection.close()
        self.assertNotIn("c1", plan["cold_retire"])
        self.assertEqual(plan["skipped"].get("missing_point_id"), 1)

    def test_cross_scope_dispute_is_skipped(self) -> None:
        path = self.root / "cross-scope.sqlite"
        connection = sqlite3.connect(path)
        try:
            connection.executescript(RICH_SCHEMA)
            connection.executemany(
                "INSERT INTO memory_nodes (node_id, layer, status, title, metadata, "
                "owner_scope_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "s1",
                        "hot",
                        "active",
                        "s1",
                        json.dumps({"point_id": "point-s1"}),
                        "personal:alice",
                        "2026-01-01T00:00:00",
                    ),
                    (
                        "s2",
                        "hot",
                        "active",
                        "s2",
                        json.dumps({"point_id": "point-s2"}),
                        "personal:bob",
                        "2026-01-02T00:00:00",
                    ),
                ],
            )
            connection.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, created_at, scope_id) "
                "VALUES ('s1', 's2', 'disputes', '2026-01-01T00:00:00', '')"
            )
            connection.commit()
            plan = repair.plan_disputes(connection, protect_importance=9)
        finally:
            connection.close()
        self.assertNotIn("s1", plan["retire"])
        self.assertEqual(plan["skipped"].get("cross_scope"), 1)

    def test_load_project_roots_supports_registry_shapes(self) -> None:
        path = self.root / "registry.json"
        path.write_text(
            json.dumps(
                {
                    "tenant_id": "local",
                    "projects": [
                        {"project_id": "alpha-proj", "path": str(self.alpha)},
                        {"id": "beta-proj", "root": str(self.beta), "tenant_id": "you"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        roots = repair.load_project_roots(str(path))
        self.assertEqual(roots, [(os.path.realpath(str(self.alpha)), "alpha-proj")])


if __name__ == "__main__":
    unittest.main()
