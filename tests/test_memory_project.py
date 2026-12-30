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

from agent_gateway.services.memory import hot as server_memory  # noqa: E402
from agent_gateway.services.memory.project_infer import (  # noqa: E402
    infer_project,
    single_source_project,
)

SLASH_TMP = "/" + "tmp"

_PROJECTS = ("sample-alpha", "sample-beta", "sample-wms-app")


class InferProjectTest(unittest.TestCase):
    def test_configured_projects_match_path_segments(self) -> None:
        configured = json.dumps(list(_PROJECTS))
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": configured}):
            self.assertEqual(
                infer_project(["/repos/sample-alpha/README.md"]), "sample-alpha"
            )
            self.assertEqual(
                infer_project(["sample-beta/src/service.py"]), "sample-beta"
            )
            self.assertEqual(
                infer_project(["/notes/example/sample-alpha_notes.md"]), "sample-alpha"
            )
            self.assertEqual(
                infer_project(["/notes/mobile/sample-wms-app_feature.md"]),
                "sample-wms-app",
            )

    def test_unknown_or_empty_paths_return_empty(self) -> None:
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": "[]"}):
            self.assertEqual(infer_project([]), "")
            self.assertEqual(infer_project([f"{SLASH_TMP}/random/file.md"]), "")
            self.assertEqual(infer_project([""]), "")
            self.assertEqual(infer_project(["my-sample-alpha-scripts/x.py"]), "")

    def test_generic_roots_and_git_roots_infer_without_config(self) -> None:
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": "[]"}):
            self.assertEqual(infer_project(["/repos/demo-app/file.py"]), "demo-app")
            self.assertEqual(infer_project(["/home/me/projects/notes.md"]), "")
            self.assertEqual(
                infer_project(
                    ["/home/me/Work/SampleApp/app.py"], projects=["SampleApp"]
                ),
                "SampleApp",
            )
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "demo"
                (root / ".git").mkdir(parents=True)
                target = root / "src" / "main.py"
                target.parent.mkdir()
                target.write_text("", encoding="utf-8")
                self.assertEqual(infer_project([str(target)]), "demo")

    def test_cross_project_paths_take_the_first_match(self) -> None:
        configured = json.dumps(list(_PROJECTS))
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": configured}):
            self.assertEqual(
                infer_project(
                    [
                        "/repos/sample-beta/a.py",
                        "/repos/sample-alpha/b.swift",
                    ]
                ),
                "sample-beta",
            )
            self.assertEqual(
                infer_project(
                    [
                        "/repos/sample-alpha/sample-beta/a.py",
                    ]
                ),
                "sample-alpha",
            )

    def test_single_source_project_requires_every_path_to_agree(self) -> None:
        configured = json.dumps(list(_PROJECTS))
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": configured}):
            self.assertEqual(
                single_source_project(
                    ["/repos/sample-alpha/a.py", "/repos/sample-alpha/b.py"]
                ),
                "sample-alpha",
            )
            self.assertEqual(
                single_source_project(
                    ["/repos/sample-alpha/a.py", "/repos/sample-beta/b.py"]
                ),
                "",
            )
            self.assertEqual(single_source_project([f"{SLASH_TMP}/unknown/a.py"]), "")
            self.assertEqual(single_source_project([]), "")


class WritePathTest(unittest.TestCase):
    def test_explicit_project_wins_over_inference(self) -> None:
        dimensions = server_memory._dimensions_of(
            {"project": "custom", "source_files": ["/repos/sample-alpha/a.swift"]}
        )
        self.assertEqual(dimensions["project"], "custom")

    def test_empty_project_is_inferred_from_source_files(self) -> None:
        dimensions = server_memory._dimensions_of(
            {"source_files": ["/repos/sample-beta/a.py"]}
        )
        self.assertEqual(dimensions["project"], "sample-beta")

    def test_empty_project_stays_empty_when_paths_are_unknown(self) -> None:
        with mock.patch.dict(os.environ, {"MEMORY_PROJECTS": "[]"}):
            dimensions = server_memory._dimensions_of(
                {"source_files": [f"{SLASH_TMP}/random/file.md"]}
            )
        self.assertEqual(dimensions["project"], "")


if __name__ == "__main__":
    unittest.main()
