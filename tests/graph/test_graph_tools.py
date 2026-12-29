"""project_lookup / project_impact over a temporary graph.sqlite."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from agent_gateway.core import config_loader, project_paths
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.graph import tools as graph_tools

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE files (
  path TEXT PRIMARY KEY, lang TEXT NOT NULL, size INTEGER NOT NULL,
  mtime REAL NOT NULL, content_hash TEXT NOT NULL,
  line_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE symbols (
  sym_key TEXT PRIMARY KEY, path TEXT NOT NULL, name TEXT NOT NULL,
  kind TEXT NOT NULL, signature TEXT, start_line INTEGER NOT NULL,
  end_line INTEGER NOT NULL
);
CREATE INDEX idx_symbols_name ON symbols(name);
CREATE TABLE edges (
  id INTEGER PRIMARY KEY AUTOINCREMENT, from_key TEXT NOT NULL,
  to_key TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL,
  start_line INTEGER, end_line INTEGER, confidence REAL NOT NULL,
  resolver TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ok'
);
CREATE TABLE unresolved (
  path TEXT NOT NULL, raw_name TEXT NOT NULL, kind TEXT NOT NULL,
  line INTEGER, reason TEXT NOT NULL
);
"""


def _db_path(project_root: str) -> str:
    ctx = TenantContext("local", "", os.path.join(project_root, "home"))
    return str(project_paths.graph_db_path(project_root, ctx))


def _create_db(project_root: str) -> str:
    os.environ["GATEWAY_HOME"] = os.path.join(project_root, "home")
    config_loader.reset_cache()
    db_path = _db_path(project_root)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(SCHEMA)
        connection.execute(
            "INSERT INTO meta VALUES ('built_at', '2026-11-01T00:00:00Z')"
        )
        connection.executemany(
            "INSERT INTO files VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Sources/Scanner/ProjectScanner.swift", "swift", 10, 0, "h1", 130),
                ("Sources/App/AppDelegate.swift", "swift", 10, 0, "h2", 60),
            ],
        )
        connection.executemany(
            "INSERT INTO symbols VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "s1",
                    "Sources/Scanner/ProjectScanner.swift",
                    "ProjectScanner",
                    "class",
                    None,
                    5,
                    120,
                ),
                (
                    "s2",
                    "Sources/Scanner/ProjectScanner.swift",
                    "scan",
                    "method",
                    None,
                    20,
                    30,
                ),
                (
                    "s3",
                    "Sources/App/AppDelegate.swift",
                    "applicationDidFinishLaunching",
                    "function",
                    None,
                    40,
                    50,
                ),
                ("s4", "Sources/Old.swift", "oldCaller", "function", None, 10, 12),
            ],
        )
        connection.executemany(
            "INSERT INTO edges (from_key,to_key,kind,path,start_line,end_line,"
            "confidence,resolver,status) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    "sym:s3",
                    "sym:s1",
                    "call",
                    "Sources/App/AppDelegate.swift",
                    42,
                    42,
                    0.9,
                    "import_scoped",
                    "ok",
                ),
                (
                    "sym:s4",
                    "sym:s1",
                    "call",
                    "Sources/Old.swift",
                    10,
                    10,
                    0.7,
                    "global_unique",
                    "stale",
                ),
                (
                    "sym:s1",
                    "sym:s2",
                    "call",
                    "Sources/Scanner/ProjectScanner.swift",
                    20,
                    20,
                    1.0,
                    "local",
                    "ok",
                ),
            ],
        )
        connection.commit()
    finally:
        connection.close()
    return db_path


_SAVED_ENV: dict[str, str | None] = {}


def setUpModule() -> None:
    _SAVED_ENV["GATEWAY_HOME"] = os.environ.get("GATEWAY_HOME")


def tearDownModule() -> None:
    saved = _SAVED_ENV.get("GATEWAY_HOME")
    if saved is None:
        os.environ.pop("GATEWAY_HOME", None)
    else:
        os.environ["GATEWAY_HOME"] = saved
    config_loader.reset_cache()


class LookupTest(unittest.TestCase):
    def test_returns_definition_and_caller_context(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(root, "ProjectScanner")
        self.assertEqual(result["status"], "ok")
        hit = result["results"][0]
        self.assertEqual(hit["name"], "ProjectScanner")
        self.assertEqual(hit["kind"], "class")
        self.assertEqual(hit["file"], "Sources/Scanner/ProjectScanner.swift")
        self.assertEqual(hit["startLine"], 5)
        self.assertEqual(hit["endLine"], 120)
        self.assertEqual(hit["callerCount"], 1)
        self.assertNotIn("topCallers", hit)
        self.assertEqual(hit["resolver"], "treesitter")
        self.assertTrue(result["trace_id"].startswith("gl_"))

    def test_include_callers_returns_top_callers(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(
                root, "ProjectScanner", include_callers=True
            )
        self.assertEqual(result["status"], "ok")
        hit = result["results"][0]
        self.assertEqual(hit["topCallers"][0]["file"], "Sources/App/AppDelegate.swift")

    def test_falls_back_to_file_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(root, "ProjectScanner.swift")
        self.assertEqual(result["status"], "ok")
        hit = result["results"][0]
        self.assertEqual(hit["kind"], "file")
        self.assertEqual(hit["startLine"], 1)
        self.assertEqual(hit["endLine"], 130)

    def test_empty_query_returns_overview(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(root, "")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["overview"]["files"], 2)
        self.assertEqual(result["overview"]["builtAt"], "2026-11-01T00:00:00Z")
        self.assertIn("call", result["overview"]["edgeKinds"])

    def test_file_path_without_query_lists_files(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(
                root, "", file_path="Sources/Scanner"
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            [row["file"] for row in result["results"]],
            ["Sources/Scanner/ProjectScanner.swift"],
        )
        self.assertEqual(result["results"][0]["kind"], "file")

    def test_file_path_without_query_misses_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(root, "", file_path="nope")
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["results"], [])

    def test_no_match_reports_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _create_db(root)
            result = graph_tools.tool_project_lookup(root, "NoSuchSymbol")
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["searched"], ["symbols", "files"])
        self.assertEqual(result["coverage"]["files"], 2)

    def test_missing_database_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            result = graph_tools.tool_project_lookup(root, "x")
        self.assertEqual(result["status"], "error")
        self.assertIn("graph database not found", result["error"])

    def test_missing_project_directory_is_an_error(self) -> None:
        result = graph_tools.tool_project_lookup("/nonexistent/project", "x")
        self.assertEqual(result["status"], "error")
        self.assertIn("project directory not found", result["error"])


class ImpactTest(unittest.TestCase):
    def _project(self, root: str) -> str:
        _create_db(root)
        return root

    def test_callers_group_by_resolver_and_exclude_stale(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            result = graph_tools.tool_project_impact(project, "ProjectScanner")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            result["target"],
            {"name": "ProjectScanner", "file": "Sources/Scanner/ProjectScanner.swift"},
        )
        self.assertEqual(result["stale"], 1)
        self.assertFalse(result["truncated"])
        self.assertEqual(len(result["groups"]), 1)
        group = result["groups"][0]
        self.assertEqual(group["resolver"], "import_scoped")
        self.assertFalse(group["weak"])
        self.assertEqual(group["confidence"], 0.9)
        item = group["items"][0]
        self.assertEqual(item["file"], "Sources/App/AppDelegate.swift")
        self.assertEqual(item["symbol"], "applicationDidFinishLaunching")
        self.assertEqual(item["line"], 42)
        self.assertEqual(item["kind"], "call")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["hop"], 1)
        self.assertTrue(result["trace_id"].startswith("gi_"))

    def test_include_stale_keeps_stale_items(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            result = graph_tools.tool_project_impact(
                project, "ProjectScanner", include_stale=True
            )
        statuses = [
            item["status"] for group in result["groups"] for item in group["items"]
        ]
        self.assertIn("stale", statuses)

    def test_callees_and_depth(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            result = graph_tools.tool_project_impact(
                project, "ProjectScanner", direction="callees", depth=1
            )
        names = [
            item["symbol"] for group in result["groups"] for item in group["items"]
        ]
        self.assertIn("scan", names)

    def test_reports_coverage_and_build_time(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            result = graph_tools.tool_project_impact(project, "ProjectScanner")
        self.assertIn("call", result["coverage"]["edges"])
        self.assertIn("multi_hop_re_export", result["coverage"]["not_covered"])
        self.assertEqual(result["builtAt"], "2026-11-01T00:00:00Z")

    def test_file_import_edge_is_traversed(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            db_path = _db_path(project)
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    "INSERT INTO edges (from_key,to_key,kind,path,start_line,"
                    "end_line,confidence,resolver,status) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        "file:Sources/App/AppDelegate.swift",
                        "file:Sources/Scanner/ProjectScanner.swift",
                        "import",
                        "Sources/App/AppDelegate.swift",
                        1,
                        1,
                        1.0,
                        "import_path",
                        "ok",
                    ),
                )
            result = graph_tools.tool_project_impact(project, "ProjectScanner", depth=1)
        imports = [
            item
            for group in result["groups"]
            for item in group["items"]
            if item["kind"] == "import"
        ]
        self.assertEqual(imports[0]["file"], "Sources/App/AppDelegate.swift")

    def test_unknown_target_is_no_match(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            result = graph_tools.tool_project_impact(project, "NoSuchSymbol")
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["groups"], [])

    def test_duplicate_names_surface_alternatives(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project = self._project(root)
            db_path = _db_path(project)
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    "INSERT INTO symbols VALUES (?,?,?,?,?,?,?)",
                    (
                        "s5",
                        "Sources/Other.swift",
                        "ProjectScanner",
                        "class",
                        None,
                        1,
                        9,
                    ),
                )
            result = graph_tools.tool_project_impact(project, "ProjectScanner")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            [row["file"] for row in result["alternatives"]],
            ["Sources/Other.swift"],
        )


if __name__ == "__main__":
    unittest.main()
