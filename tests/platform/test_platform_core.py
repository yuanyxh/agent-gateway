"""Tests for the unified platform capability layer."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import platform as plat

SLASH_TMP = "/" + "tmp"


class PlatformPathsTest(unittest.TestCase):
    def test_home_env_override(self) -> None:
        with mock.patch.dict(
            os.environ, {"GATEWAY_HOME": f"{SLASH_TMP}/gh"}, clear=True
        ):
            self.assertEqual(plat.config_home(), Path(f"{SLASH_TMP}/gh"))
        with mock.patch.dict(
            os.environ, {"GATEWAY_CACHE": f"{SLASH_TMP}/gc"}, clear=True
        ):
            self.assertEqual(plat.cache_home(), Path(f"{SLASH_TMP}/gc"))

    @unittest.skipIf(plat.WINDOWS, "POSIX defaults do not apply on Windows")
    def test_posix_defaults_unchanged(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(plat, "WINDOWS", False),
        ):
            self.assertEqual(
                plat.config_home(), Path(os.path.expanduser("~/.config/agent-gateway"))
            )
            self.assertEqual(
                plat.cache_home(), Path(os.path.expanduser("~/.cache/agent-gateway"))
            )
            self.assertEqual(plat.trash_dir(), Path(os.path.expanduser("~")) / ".Trash")

    def test_temp_dir_uses_system_temp(self) -> None:
        self.assertEqual(plat.temp_dir(), Path(os.path.abspath(tempfile.gettempdir())))

    def test_windows_defaults_and_trash(self) -> None:
        with (
            mock.patch.object(plat, "WINDOWS", True),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                plat,
                "_user_dirs",
                return_value=mock.Mock(
                    user_config_dir=lambda *a, **k: (
                        r"C:\Users\demo\AppData\Roaming\agent-gateway"
                    ),
                    user_cache_dir=lambda *a, **k: (
                        r"C:\Users\demo\AppData\Local\agent-gateway\Cache"
                    ),
                    user_data_dir=lambda *a, **k: (
                        r"C:\Users\demo\AppData\Roaming\agent-gateway"
                    ),
                ),
            ),
        ):
            self.assertEqual(
                plat.config_home(),
                Path(r"C:\Users\demo\AppData\Roaming\agent-gateway"),
            )
            self.assertEqual(
                plat.cache_home(),
                Path(r"C:\Users\demo\AppData\Local\agent-gateway\Cache"),
            )
            self.assertEqual(
                plat.trash_dir(),
                Path(r"C:\Users\demo\AppData\Roaming\agent-gateway") / ".trash",
            )


class PlatformPathSemanticsTest(unittest.TestCase):
    def test_absolute_paths_on_posix(self) -> None:
        with mock.patch.object(plat, "WINDOWS", False):
            self.assertTrue(plat.is_absolute_path(f"{SLASH_TMP}/a"))
            self.assertFalse(plat.is_absolute_path(r"C:\Users\demo"))
            self.assertEqual(plat.normalize_separators(r"a\b/c"), "a/b/c")

    def test_absolute_paths_on_windows(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            self.assertTrue(plat.is_absolute_path(r"C:\Users\demo"))
            self.assertTrue(plat.is_absolute_path(r"\\server\share\dir"))
            self.assertFalse(plat.is_absolute_path("relative/dir"))

    def test_path_within_prefix_confusion(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            self.assertTrue(plat.path_within(r"C:\Users\demo", r"C:\Users\demo\notes"))
            self.assertFalse(plat.path_within(r"C:\Users\demo", r"C:\Users\demo2"))
            self.assertTrue(plat.path_within(r"C:\Users\Demo", r"c:\users\demo\notes"))
        with mock.patch.object(plat, "WINDOWS", False):
            self.assertTrue(
                plat.path_within(f"{SLASH_TMP}/demo", f"{SLASH_TMP}/demo/notes")
            )
            self.assertFalse(
                plat.path_within(f"{SLASH_TMP}/demo", f"{SLASH_TMP}/demo2")
            )


class PlatformLockTest(unittest.TestCase):
    def test_nonblocking_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "test.lock"
            with plat.file_lock(path, blocking=False):
                with self.assertRaises(plat.PlatformLockBusy):
                    with plat.file_lock(path, blocking=False):
                        pass
            with plat.file_lock(path, blocking=False) as acquired:
                self.assertTrue(acquired)

    def test_blocking_lock_serializes(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "test.lock"
            with plat.file_lock(path, timeout=1.0):
                pass
            with plat.file_lock(path, timeout=1.0) as acquired:
                self.assertTrue(acquired)


class PlatformPermissionsTest(unittest.TestCase):
    def test_private_file_and_dir_on_posix(self) -> None:
        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.object(plat, "WINDOWS", False),
        ):
            target = Path(root) / "secret"
            target.write_text("x", encoding="utf-8")
            plat.private_file(target)
            plat.private_dir(root)
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(root).st_mode & 0o777, 0o700)

    def test_private_noop_on_windows(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True), mock.patch("os.chmod") as chmod:
            plat.private_file("C:/x")
            plat.private_dir("C:/x")
            chmod.assert_not_called()


class PlatformProcessTest(unittest.TestCase):
    def test_pid_alive_current_process(self) -> None:
        self.assertTrue(plat.pid_alive(os.getpid()))
        self.assertFalse(plat.pid_alive(-1))

    def test_port_available_helpers(self) -> None:
        self.assertIsInstance(plat.listener_pids(1), list)
        self.assertIsInstance(plat.process_rss_mb(), float)
        self.assertGreaterEqual(plat.process_rss_mb(), 0.0)

    def test_spawn_flags_on_windows(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            flags = plat.spawn_flags()
            self.assertIn("creationflags", flags)
        with mock.patch.object(plat, "WINDOWS", False):
            self.assertEqual(plat.spawn_flags(), {})

    def test_decode_output_replaces_invalid_bytes(self) -> None:
        self.assertEqual(plat.decode_output(b"ok\xff"), "ok�")


class PlatformTimezoneTest(unittest.TestCase):
    def test_system_timezone_returns_zone(self) -> None:
        tz, name = plat.system_timezone()
        self.assertTrue(name)
        self.assertIsNotNone(tz)

    def test_windows_skips_etc_paths(self) -> None:
        with (
            mock.patch.object(plat, "WINDOWS", True),
            mock.patch(
                "pathlib.Path.read_text", side_effect=AssertionError("should not read")
            ),
        ):
            tz, name = plat.system_timezone()
            self.assertTrue(name)
            self.assertIsNotNone(tz)


class PlatformCommandTest(unittest.TestCase):
    def test_split_command_posix(self) -> None:
        self.assertEqual(
            plat.split_command("python -c 'print(1)'"), ["python", "-c", "print(1)"]
        )


if __name__ == "__main__":
    unittest.main()
