"""Project-local state directory resolution."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import config_loader, project_paths


class ProjectPathsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        config_loader.reset_cache()

    def tearDown(self) -> None:
        config_loader.reset_cache()
        self._tmp.cleanup()

    def test_defaults_to_agent_gateway(self) -> None:
        with mock.patch.dict(os.environ, {"GATEWAY_HOME": str(self.root)}):
            self.assertEqual(
                project_paths.project_state_dir(str(self.root)),
                self.root / ".agent-gateway",
            )

    def test_env_overrides_directory_name(self) -> None:
        env = {"GATEWAY_HOME": str(self.root), "GATEWAY_PROJECT_DIR": ".state"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(
                project_paths.project_state_dir("/tmp/project"),
                Path("/tmp/project/.state"),
            )

    def test_env_accepts_absolute_path(self) -> None:
        custom = str(self.root / "custom")
        env = {"GATEWAY_HOME": str(self.root), "GATEWAY_PROJECT_DIR": custom}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(
                project_paths.project_state_dir("/tmp/project"), Path(custom)
            )


if __name__ == "__main__":
    unittest.main()
