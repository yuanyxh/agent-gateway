"""Tests for project inference from source paths and the write path using it."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.memory.project_infer import infer_project  # noqa: E402

_PROJECTS = ("utility", "agent-gateway", "demo-wms-app")


class InferProjectTest(unittest.TestCase):
    def test_configured_projects_match_path_segments(self):
        configured = json.dumps(list(_PROJECTS))
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": configured}):
            self.assertEqual(
                infer_project(
                    ["/Users/x/Documents/demo-workspace/projects/utility/README.md"]
                ),
                "utility",
            )
            self.assertEqual(
                infer_project(
                    ["agent-gateway/src/agent_gateway/services/memory/store.py"]
                ),
                "agent-gateway",
            )
            self.assertEqual(
                infer_project(
                    ["/notes/Extracts/Utility工具集/utility_token_proxy_开发.md"]
                ),
                "utility",
            )
            self.assertEqual(
                infer_project(["/notes/实践经验/移动端/demo-wms-app_功能移植.md"]),
                "demo-wms-app",
            )

    def test_unknown_or_empty_paths_return_empty(self):
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": "[]"}):
            self.assertEqual(infer_project([]), "")
            self.assertEqual(infer_project(["/tmp/random/file.md"]), "")
            self.assertEqual(infer_project([""]), "")
            self.assertEqual(infer_project(["my-utility-scripts/x.py"]), "")

    def test_generic_roots_and_git_roots_infer_without_config(self):
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": "[]"}):
            self.assertEqual(infer_project(["/repos/utility/file.py"]), "utility")
            self.assertEqual(infer_project(["/home/me/projects/notes.md"]), "")
            self.assertEqual(
                infer_project(["/home/me/Work/Utility/app.py"], projects=["Utility"]),
                "Utility",
            )
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "demo"
                (root / ".git").mkdir(parents=True)
                target = root / "src" / "main.py"
                target.parent.mkdir()
                target.write_text("", encoding="utf-8")
                self.assertEqual(infer_project([str(target)]), "demo")

    def test_cross_project_paths_take_the_first_match(self):
        configured = json.dumps(list(_PROJECTS))
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": configured}):
            self.assertEqual(
                infer_project(
                    [
                        "/Users/x/Documents/demo-workspace/projects/agent-gateway/a.py",
                        "/Users/x/Documents/demo-workspace/projects/utility/b.swift",
                    ]
                ),
                "agent-gateway",
            )
            self.assertEqual(
                infer_project(
                    [
                        "/Users/x/Documents/demo-workspace/projects/utility/agent-gateway/a.py",
                    ]
                ),
                "utility",
            )


class WritePathTest(unittest.TestCase):
    def test_explicit_project_wins_over_inference(self):
        dimensions = server_memory._dimensions_of(
            {"project": "custom", "source_files": ["/repos/utility/a.swift"]}
        )
        self.assertEqual(dimensions["project"], "custom")

    def test_empty_project_is_inferred_from_source_files(self):
        dimensions = server_memory._dimensions_of(
            {"source_files": ["/repos/agent-gateway/a.py"]}
        )
        self.assertEqual(dimensions["project"], "agent-gateway")

    def test_empty_project_stays_empty_when_paths_are_unknown(self):
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": "[]"}):
            dimensions = server_memory._dimensions_of(
                {"source_files": ["/tmp/random/file.md"]}
            )
        self.assertEqual(dimensions["project"], "")


if __name__ == "__main__":
    unittest.main()
