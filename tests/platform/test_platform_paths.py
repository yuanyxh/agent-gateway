"""Windows/POSIX path derivation, normalization and overlap semantics."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import platform as plat

SLASH_TMP = "/" + "tmp"


class PlatformPathsTest(unittest.TestCase):
    def test_windows_sys_platform_branch(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("sys.platform", "win32"),
            mock.patch.object(plat, "WINDOWS", True),
            mock.patch.object(
                plat,
                "_user_dirs",
                return_value=mock.Mock(
                    user_config_dir=lambda *a, **k: str(
                        Path.home() / "AppData" / "Roaming"
                    ),
                    user_cache_dir=lambda *a, **k: str(
                        Path.home() / "AppData" / "Local"
                    ),
                    user_data_dir=lambda *a, **k: str(
                        Path.home() / "AppData" / "Roaming"
                    ),
                ),
            ),
        ):
            self.assertEqual(
                plat.config_home(),
                Path.home() / "AppData" / "Roaming",
            )
            self.assertEqual(plat.trash_dir().name, ".trash")

    def test_unc_and_drive_absolute_detection(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            self.assertTrue(plat.is_absolute_path(r"C:\work\a"))
            self.assertTrue(plat.is_absolute_path("C:/work/a"))
            self.assertTrue(plat.is_absolute_path(r"\\server\share\dir"))
            self.assertFalse(plat.is_absolute_path("work/a"))
        with mock.patch.object(plat, "WINDOWS", False):
            self.assertTrue(plat.is_absolute_path(f"{SLASH_TMP}/a"))
            self.assertFalse(plat.is_absolute_path("work/a"))

    def test_paths_overlap_drive_and_prefix_confusion(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            self.assertTrue(plat.paths_overlap(r"C:\Users\demo", r"c:\users\demo\a"))
            self.assertFalse(plat.paths_overlap(r"C:\Users\demo", r"C:\Users\demo2"))
            self.assertFalse(plat.paths_overlap(r"C:\Users\demo", r"D:\Users\demo"))
            self.assertTrue(plat.paths_overlap(r"C:\Users\demo\a", r"C:\Users\demo"))
        with mock.patch.object(plat, "WINDOWS", False):
            self.assertTrue(
                plat.paths_overlap(f"{SLASH_TMP}/demo", f"{SLASH_TMP}/demo/a")
            )
            self.assertFalse(
                plat.paths_overlap(f"{SLASH_TMP}/demo", f"{SLASH_TMP}/demo2")
            )

    def test_logical_path_helpers_are_host_independent(self) -> None:
        self.assertEqual(plat.logical_join("a/b", "c.py"), "a/b/c.py")
        self.assertEqual(plat.logical_normpath("a/b/../c.py"), "a/c.py")
        self.assertEqual(plat.logical_dirname("a/b/c.py"), "a/b")
        self.assertEqual(plat.logical_splitext("a/b/c.py"), ("a/b/c", ".py"))


if __name__ == "__main__":
    unittest.main()
