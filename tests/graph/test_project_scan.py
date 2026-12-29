"""Standalone graph build: scan, write, incremental update, removal."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import config_loader
from agent_gateway.core.types import JsonValue, require_object
from agent_gateway.services.graph import indexer, project_scan
from agent_gateway.services.graph.analysis import MAX_FILE_BYTES
from agent_gateway.services.graph.store import GraphStore
from agent_gateway.services.graph.constants import ENGINE_VERSION, SCHEMA_VERSION


def _stats(result: dict[str, object]) -> dict[str, JsonValue]:
    return require_object(result["stats"], "stats")


class ProjectScanTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = {
            "GATEWAY_HOME": str(self.root / "home"),
            "GATEWAY_PROJECT_DIR": ".agent-gateway",
        }
        self._saved = {key: os.environ.get(key) for key in self._env}
        os.environ.update(self._env)
        config_loader.reset_cache()
        (self.root / "a.py").write_text("def helper():\n    return 1\n")
        (self.root / "b.py").write_text(
            "from a import helper\n\ndef main():\n    return helper()\n"
        )

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        config_loader.reset_cache()
        self._tmp.cleanup()

    def test_sync_builds_agent_gateway_db(self) -> None:
        result = project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        self.assertTrue(result["ok"])
        stats = _stats(result)
        self.assertEqual(stats["files"], 2)
        self.assertEqual(stats["symbols"], 2)
        self.assertEqual(stats["edges"], 2)
        db_path = self.root / "home" / ".agent-gateway" / "graph.sqlite"
        self.assertTrue(db_path.is_file())
        conn = sqlite3.connect(db_path)
        try:
            rows = dict(conn.execute("SELECT path, line_count FROM files"))
        finally:
            conn.close()
        self.assertEqual(rows["a.py"], 2)
        self.assertEqual(rows["b.py"], 4)

    def test_sync_is_idempotent(self) -> None:
        project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        before = (
            (self.root / "home" / ".agent-gateway" / "graph.sqlite").stat().st_mtime_ns
        )
        project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        after = (
            (self.root / "home" / ".agent-gateway" / "graph.sqlite").stat().st_mtime_ns
        )
        self.assertEqual(before, after)

    def test_head_change_forces_rebuild(self) -> None:
        with mock.patch.object(project_scan, "_git_head", return_value="aaa"):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        with mock.patch.object(project_scan, "_git_head", return_value="bbb"):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        conn = sqlite3.connect(self.root / "home" / ".agent-gateway" / "graph.sqlite")
        try:
            value = conn.execute(
                "SELECT value FROM meta WHERE key='git_head'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(value, "bbb")

    def _meta(self, key: str) -> object:
        conn = sqlite3.connect(self.root / "home" / ".agent-gateway" / "graph.sqlite")
        try:
            value: object = conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()[0]
            return value
        finally:
            conn.close()

    def test_same_head_keeps_graph(self) -> None:
        with mock.patch.object(project_scan, "_git_head", return_value="aaa"):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
            first = self._meta("built_at")
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
            second = self._meta("built_at")
        self.assertEqual(first, second)

    def test_index_file_writes_and_remove_deletes(self) -> None:
        project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        response = indexer.handle_line(
            json.dumps({"op": "index_file", "root": str(self.root), "path": "b.py"})
        )
        self.assertTrue(response["ok"])
        removed = indexer.handle_line(
            json.dumps({"op": "remove_file", "root": str(self.root), "path": "b.py"})
        )
        self.assertTrue(removed["ok"])
        status = indexer.handle_line(
            json.dumps({"op": "status", "root": str(self.root)})
        )
        self.assertEqual(status["stats"]["files"], 1)
        self.assertEqual(status["stats"]["edges"], 0)

    def test_index_file_refreshes_freshness_meta(self) -> None:
        with mock.patch.object(project_scan, "_git_head", return_value="aaa"):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        built_at = self._meta("built_at")
        with mock.patch.object(project_scan, "_git_head", return_value="bbb"):
            response = indexer.handle_line(
                json.dumps({"op": "index_file", "root": str(self.root), "path": "b.py"})
            )
        self.assertTrue(response["ok"])
        self.assertEqual(self._meta("git_head"), "aaa")
        self.assertEqual(self._meta("git_clean"), "0")
        self.assertEqual(self._meta("built_at"), built_at)
        self.assertTrue(self._meta("updated_at"))

    def test_missing_git_head_forces_rebuild(self) -> None:
        stamps = iter(["2026-01-01T00:00:00.000Z", "2026-01-01T00:00:01.000Z"])
        with (
            mock.patch.object(project_scan, "_git_head", return_value=""),
            mock.patch.object(project_scan, "format_utc_timestamp", side_effect=stamps),
        ):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
            first = self._meta("built_at")
        with (
            mock.patch.object(project_scan, "_git_head", return_value="aaa"),
            mock.patch.object(project_scan, "format_utc_timestamp", side_effect=stamps),
        ):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        self.assertEqual(self._meta("git_head"), "aaa")
        self.assertNotEqual(first, self._meta("built_at"))

    def test_tree_change_forces_rebuild(self) -> None:
        stamps = iter(["2026-01-01T00:00:00.000Z", "2026-01-01T00:00:01.000Z"])
        with (
            mock.patch.object(project_scan, "_git_head", return_value="aaa"),
            mock.patch.object(project_scan, "_git_tree", return_value="tree-1"),
            mock.patch.object(project_scan, "format_utc_timestamp", side_effect=stamps),
        ):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
            first = self._meta("built_at")
        with (
            mock.patch.object(project_scan, "_git_head", return_value="aaa"),
            mock.patch.object(project_scan, "_git_tree", return_value="tree-2"),
            mock.patch.object(project_scan, "format_utc_timestamp", side_effect=stamps),
        ):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        self.assertEqual(self._meta("git_tree"), "tree-2")
        self.assertNotEqual(first, self._meta("built_at"))

    def test_head_matches_requires_clean_full_build(self) -> None:
        with (
            mock.patch.object(project_scan, "_git_head", return_value="aaa"),
            mock.patch.object(project_scan, "_git_tree", return_value="tree-1"),
            mock.patch.object(project_scan, "_worktree_clean", return_value=True),
        ):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
            db = GraphStore(str(self.root / "home" / ".agent-gateway" / "graph.sqlite"))
            try:
                self.assertTrue(project_scan.head_matches(db, str(self.root)))
                project_scan.stamp_freshness(db, str(self.root))
                self.assertFalse(project_scan.head_matches(db, str(self.root)))
            finally:
                db.close()

    def test_head_matches_rejects_dirty_worktree(self) -> None:
        with (
            mock.patch.object(project_scan, "_git_head", return_value="aaa"),
            mock.patch.object(project_scan, "_git_tree", return_value="tree-1"),
            mock.patch.object(project_scan, "_worktree_clean", return_value=True),
        ):
            project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        db = GraphStore(str(self.root / "home" / ".agent-gateway" / "graph.sqlite"))
        try:
            with (
                mock.patch.object(project_scan, "_git_head", return_value="aaa"),
                mock.patch.object(project_scan, "_git_tree", return_value="tree-1"),
                mock.patch.object(project_scan, "_worktree_clean", return_value=False),
            ):
                self.assertFalse(project_scan.head_matches(db, str(self.root)))
        finally:
            db.close()

    def test_status_reports_missing_db(self) -> None:
        status = indexer.handle_line(
            json.dumps({"op": "status", "root": str(self.root)})
        )
        self.assertFalse(status["up_to_date"])
        self.assertEqual(status["stats"]["files"], 0)

    def test_sync_log_reports_graph_counts(self) -> None:
        with mock.patch.object(indexer, "logger") as logger:
            response = indexer.handle_line(
                json.dumps({"op": "sync", "root": str(self.root)})
            )
            indexer.handle_line(json.dumps({"op": "sync", "root": str(self.root)}))
        self.assertTrue(response["ok"])
        entries = [json.loads(call.args[0]) for call in logger.info.call_args_list]
        sync_entries = [entry for entry in entries if entry.get("op") == "sync"]
        self.assertEqual(len(sync_entries), 2)
        stats = _stats(response)
        self.assertEqual(sync_entries[0]["edge_count"], stats["edges"])
        self.assertEqual(sync_entries[0]["unresolved_count"], stats["unresolved"])
        self.assertGreater(sync_entries[0]["edge_count"], 0)
        self.assertEqual(sync_entries[1]["edge_count"], stats["edges"])

    def test_sync_skips_oversized_file(self) -> None:
        (self.root / "big.py").write_bytes(b"#" * (MAX_FILE_BYTES + 1))
        with mock.patch.object(project_scan, "logger") as logger:
            result = project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        self.assertTrue(result["ok"])
        self.assertEqual(_stats(result)["files"], 2)
        events = [json.loads(call.args[0]) for call in logger.warning.call_args_list]
        skipped = [item for item in events if item["event"] == "skipped_large"]
        self.assertEqual(len(skipped), 1)
        row = skipped[0]
        self.assertEqual(row["event"], "skipped_large")
        self.assertEqual(row["msg"], "skipped_large")
        self.assertEqual(row["file"], "big.py")
        self.assertEqual(row["size"], MAX_FILE_BYTES + 1)
        self.assertIn("ts", row)

    def test_partial_parse_is_recorded_in_diagnostics(self) -> None:
        (self.root / "broken.py").write_text("def broken(:\n    pass\n")
        result = project_scan.sync(str(self.root), ENGINE_VERSION, SCHEMA_VERSION)
        self.assertEqual(result["partial_parse_files"], 1)
        conn = sqlite3.connect(self.root / "home" / ".agent-gateway" / "graph.sqlite")
        try:
            value = conn.execute(
                "SELECT value FROM diagnostics WHERE key='partial_parse_files'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(json.loads(value), ["broken.py"])


if __name__ == "__main__":
    unittest.main()
