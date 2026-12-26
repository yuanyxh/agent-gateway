"""Tests for unified project config loading, filtering and migration."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from agent_gateway.core import project_config, project_paths
from agent_gateway.services.graph import indexer, project_scan


class ProjectConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _write(self, payload: object, *, raw: bool = False) -> Path:
        state = self.root / project_paths.DEFAULT_STATE_DIR
        state.mkdir(parents=True, exist_ok=True)
        path = state / project_paths.PROJECT_CONFIG
        text = payload if raw and isinstance(payload, str) else json.dumps(payload)
        path.write_text(text, encoding="utf-8")
        return path

    def test_v2_reads_graph_and_metadata(self) -> None:
        self._write(
            {
                "version": 2,
                "project": {"id": "proj-1", "name": "Demo"},
                "ownership": {
                    "tenant": "acme",
                    "organization": "Acme",
                    "department": "platform",
                    "owner": "alice",
                },
                "memory": {"scope": "personal", "retrievalMode": "authorized"},
                "graph": {
                    "includes": ["src/**"],
                    "excludes": ["**/*.gen.py"],
                    "languages": ["python"],
                },
                "custom": {"flag": True},
            }
        )
        v2 = project_config.load_project_config(str(self.root))
        self.assertEqual(v2.version, 2)
        self.assertEqual(v2.graph_includes, ("src/**",))
        self.assertEqual(v2.graph_excludes, ("**/*.gen.py",))
        self.assertEqual(v2.graph_languages, ("python",))
        self.assertEqual(v2.project_id, "proj-1")
        self.assertEqual(v2.project_name, "Demo")
        self.assertEqual(v2.tenant, "acme")
        self.assertEqual(v2.department, "platform")
        self.assertEqual(v2.retrieval_mode, "authorized")
        self.assertEqual(v2.unknown, {"custom": {"flag": True}})

    def test_v1_top_level_payload_is_rejected(self) -> None:
        self._write(
            {
                "includes": ["src/**"],
                "excludes": ["**/*.gen.py"],
                "languages": ["python"],
            }
        )
        with self.assertLogs("graph", level="WARNING") as captured:
            config = project_config.load_project_config(str(self.root))
        self.assertEqual(config, project_config.ProjectConfig())
        self.assertTrue(
            any("project_config_invalid" in line for line in captured.output)
        )

    def test_invalid_json_returns_default_and_logs(self) -> None:
        self._write("{not json", raw=True)
        with self.assertLogs("graph", level="WARNING") as captured:
            config = project_config.load_project_config(str(self.root))
        self.assertEqual(config, project_config.ProjectConfig())
        self.assertTrue(
            any("project_config_invalid" in line for line in captured.output)
        )

    def test_secret_keys_are_rejected_recursively(self) -> None:
        self._write(
            {
                "version": 2,
                "project": {"id": "p", "name": "n", "Token": "abc"},
                "extras": {
                    "authorization": "Bearer x",
                    "keep": 1,
                    "apiKey": "sk-secret",
                },
                "graphs": {
                    "password": "p",
                    "mySecret": "s",
                    "api_key": "k",
                    "accessKey": "ak",
                    "private_key": "pk",
                    "credentials": "c",
                },
            }
        )
        with self.assertLogs("graph", level="WARNING") as captured:
            config = project_config.load_project_config(str(self.root))
        joined = "\n".join(captured.output)
        self.assertIn("project_config_secret_rejected", joined)
        self.assertNotIn("sk-secret", joined)
        self.assertEqual(config.project_id, "p")
        self.assertEqual(config.unknown, {"extras": {"keep": 1}, "graphs": {}})

    def test_nested_unknown_sections_round_trip(self) -> None:
        self._write(
            {
                "version": 2,
                "project": {"id": "p", "name": "n", "customField": 1},
                "graph": {"includes": ["src/**"], "extra": "keep"},
                "memory": {"scope": "personal", "future": True},
                "topExtra": {"a": 1},
            }
        )
        config = project_config.load_project_config(str(self.root))
        self.assertEqual(config.section_unknown.get("project"), {"customField": 1})
        self.assertEqual(config.section_unknown.get("graph"), {"extra": "keep"})
        self.assertEqual(config.section_unknown.get("memory"), {"future": True})
        self.assertEqual(config.unknown, {"topExtra": {"a": 1}})
        target = project_config.write_project_config(str(self.root), config)
        written = json.loads(Path(target).read_text(encoding="utf-8"))
        self.assertEqual(written["project"]["customField"], 1)
        self.assertEqual(written["graph"]["extra"], "keep")
        self.assertEqual(written["memory"]["future"], True)
        self.assertEqual(written["topExtra"], {"a": 1})

    def test_invalid_memory_scope_falls_back_to_default(self) -> None:
        self._write({"version": 2, "memory": {"scope": "bad scope/x"}})
        with self.assertLogs("graph", level="WARNING") as captured:
            config = project_config.load_project_config(str(self.root))
        self.assertEqual(config, project_config.ProjectConfig())
        self.assertTrue(
            any("project_config_invalid" in line for line in captured.output)
        )

    def test_top_level_graph_fields_are_ignored(self) -> None:
        self._write(
            {
                "version": 2,
                "graph": {"includes": ["graph/**"]},
                "includes": ["top/**"],
                "languages": ["python"],
            }
        )
        config = project_config.load_project_config(str(self.root))
        self.assertEqual(config.graph_includes, ("graph/**",))
        self.assertEqual(config.graph_languages, ())

    def test_hot_reload_uses_mtime_and_size(self) -> None:
        path = self._write({"version": 2, "graph": {"includes": ["a/**"]}})
        first = project_config.load_project_config(str(self.root))
        self.assertEqual(first.graph_includes, ("a/**",))
        self._write({"version": 2, "graph": {"includes": ["b/**"]}})
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        second = project_config.load_project_config(str(self.root))
        self.assertEqual(second.graph_includes, ("b/**",))

    def test_writer_emits_v2_only(self) -> None:
        config = project_config.ProjectConfig(
            project_id="id",
            graph_includes=("src/**",),
            graph_excludes=("dist/**",),
            graph_languages=("Python",),
        )
        payload = project_config.project_config_payload(config)
        self.assertEqual(payload["version"], 2)
        graph = payload["graph"]
        self.assertIsInstance(graph, dict)
        assert isinstance(graph, dict)
        self.assertEqual(graph["includes"], ["src/**"])
        self.assertNotIn("includes", payload)
        self.assertNotIn("excludes", payload)
        self.assertNotIn("languages", payload)
        target = project_config.write_project_config(str(self.root), config)
        loaded = project_config.load_project_config(str(self.root))
        self.assertEqual(loaded.graph_includes, ("src/**",))
        self.assertTrue(Path(target).is_file())

    def test_full_sync_and_incremental_share_filter(self) -> None:
        (self.root / "src").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "src" / "app.py").write_text("def a():\n    return 1\n")
        (self.root / "src" / "skip.gen.py").write_text("def b():\n    return 2\n")
        (self.root / "src" / "web.ts").write_text("export const x = 1\n")
        (self.root / "tests" / "test_app.py").write_text("def t():\n    pass\n")
        self._write(
            {
                "version": 2,
                "graph": {
                    "includes": ["src/**"],
                    "excludes": ["**/*.gen.py"],
                    "languages": ["python"],
                },
            }
        )
        discovered = set(project_scan._discover(str(self.root)))
        self.assertEqual(discovered, {"src/app.py"})
        req = {"root": str(self.root), "path": "src/app.py"}
        included = indexer._index_file(req)
        self.assertFalse(included.get("skipped"))
        skipped = indexer._index_file({"root": str(self.root), "path": "src/web.ts"})
        self.assertTrue(skipped["skipped"])
        skipped = indexer._index_file(
            {"root": str(self.root), "path": "src/skip.gen.py"}
        )
        self.assertTrue(skipped["skipped"])


if __name__ == "__main__":
    unittest.main()
