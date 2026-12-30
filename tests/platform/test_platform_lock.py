"""Cross-platform file lock behavior and error paths."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_gateway.core import platform as plat


class PlatformLockTest(unittest.TestCase):
    def test_nonblocking_contention_raises_busy(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "lock"
            with plat.file_lock(path, blocking=False):
                with self.assertRaises(plat.PlatformLockBusy):
                    with plat.file_lock(path, blocking=False):
                        pass
            with plat.file_lock(path, blocking=False) as acquired:
                self.assertTrue(acquired)

    def test_timeout_busy_raises(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "lock"
            with plat.file_lock(path, blocking=False):
                with self.assertRaises(plat.PlatformLockBusy):
                    with plat.file_lock(path, timeout=0.05, blocking=True):
                        pass


if __name__ == "__main__":
    unittest.main()
