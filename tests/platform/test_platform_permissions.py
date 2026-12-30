"""Owner-only permission helpers across POSIX and Windows."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import platform as plat


class PlatformPermissionsTest(unittest.TestCase):
    @unittest.skipIf(plat.WINDOWS, "POSIX mode bits are not enforced on Windows")
    def test_private_file_and_dir(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "secret"
            target.write_text("x", encoding="utf-8")
            plat.private_file(target)
            plat.private_dir(root)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)

    def test_windows_permissions_are_noop(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True), mock.patch("os.chmod") as chmod:
            plat.private_file("C:/x")
            plat.private_dir("C:/x")
            plat.readonly_dir("C:/x")
            chmod.assert_not_called()

    def test_is_privileged_user_matches_platform(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            self.assertFalse(plat.is_privileged_user())
        with (
            mock.patch.object(plat, "WINDOWS", False),
            mock.patch("os.geteuid", return_value=0, create=True),
        ):
            self.assertTrue(plat.is_privileged_user())


if __name__ == "__main__":
    unittest.main()
