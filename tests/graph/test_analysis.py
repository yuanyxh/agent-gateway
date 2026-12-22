"""Scan scope: generated output is skipped and oversized files are not parsed."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.services.graph import analysis
from agent_gateway.services.graph.analysis import (
    MAX_FILE_BYTES,
    ProjectIndex,
    walk_files,
)


class WalkFilesTest(unittest.TestCase):
    def _relative(self, root: str) -> list[str]:
        return sorted(
            os.path.relpath(path, root).replace(os.sep, "/")
            for path in walk_files(root)
        )

    def test_build_output_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            Path(root, "src", "app.py").parent.mkdir(parents=True)
            Path(root, "src", "app.py").write_text("def run():\n    pass\n")
            Path(root, "build-output", "gen.py").parent.mkdir(parents=True)
            Path(root, "build-output", "gen.py").write_text("def gen():\n    pass\n")
            self.assertEqual(self._relative(root), ["src/app.py"])

    def test_platform_output_dirs_are_skipped(self) -> None:
        skipped = ["wms.xcarchive", "Utility.app", "vendor", "target", "out"]
        with tempfile.TemporaryDirectory() as root:
            for name in skipped:
                directory = Path(root, name)
                directory.mkdir()
                (directory / "generated.py").write_text("def gen():\n    pass\n")
            Path(root, "keep.py").write_text("def keep():\n    pass\n")
            self.assertEqual(self._relative(root), ["keep.py"])

    def test_generic_skip_dirs_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for name in ("out", "target", "vendor"):
                Path(root, name).mkdir()
            Path(root, "keep.py").write_text("def keep():\n    pass\n")
            with mock.patch.object(analysis, "logger") as logger:
                list(walk_files(root))
            events = [json.loads(call.args[0]) for call in logger.info.call_args_list]
        reported = sorted(
            item["dir"] for item in events if item["event"] == "skipped_dir"
        )
        self.assertEqual(reported, ["out", "target", "vendor"])


class ProjectIndexLoadTest(unittest.TestCase):
    def test_oversized_file_is_skipped_and_logged(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            big = Path(root, "big.py")
            big.write_bytes(b"#" * (MAX_FILE_BYTES + 1))
            Path(root, "small.py").write_text("def small():\n    pass\n")
            index = ProjectIndex(root)
            with mock.patch.object(analysis, "logger") as logger:
                index.ensure_loaded()
            events = [
                json.loads(call.args[0]) for call in logger.warning.call_args_list
            ]
        self.assertEqual(set(index.analyses), {"small.py"})
        skipped = [item for item in events if item["event"] == "skipped_large"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["file"], "big.py")
        self.assertEqual(skipped[0]["size"], MAX_FILE_BYTES + 1)


if __name__ == "__main__":
    unittest.main()
