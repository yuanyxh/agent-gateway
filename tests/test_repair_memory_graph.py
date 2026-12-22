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
        with mock.patch.dict(os.environ, {"GATEWAY_HOME": "/tmp/gh"}, clear=False):
            self.assertEqual(repair.default_db(), "/tmp/gh/memory_graph.sqlite")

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


if __name__ == "__main__":
    unittest.main()
