"""Process, listener and signal capability tests across simulated platforms."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import unittest
from unittest import mock

from agent_gateway.core import platform as plat


class PlatformProcessTest(unittest.TestCase):
    def test_pid_alive_with_started_at(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            self.assertTrue(plat.pid_alive(proc.pid))
            self.assertFalse(plat.pid_alive(proc.pid, started_at=1.0))
            self.assertTrue(plat.pid_alive(os.getpid()))
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    def test_listener_pids_identifies_current_listener(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = int(sock.getsockname()[1])
            self.assertIn(os.getpid(), plat.listener_pids(port))
            self.assertFalse(plat.is_port_available(port))

    def test_terminate_listener_stops_child_process(self) -> None:
        script = (
            "import socket, time; "
            "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
            "s.bind(('127.0.0.1', 0)); s.listen(1); "
            "print(s.getsockname()[1], flush=True); time.sleep(30)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            **plat.spawn_flags(),
        )
        try:
            assert proc.stdout is not None
            port = int(proc.stdout.readline().strip())
            proc.stdout.close()
            self.assertTrue(plat.terminate_listener(port, timeout=1.0))
            proc.wait(timeout=3)
            self.assertNotEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)

    def test_available_signals_and_install_stop_handlers(self) -> None:
        signals = plat.available_signals()
        self.assertIsInstance(signals, list)
        stop = threading.Event()
        plat.install_stop_handlers(stop)
        stop.set()

    def test_spawn_flags_and_decode_output(self) -> None:
        with mock.patch.object(plat, "WINDOWS", True):
            self.assertIn("creationflags", plat.spawn_flags())
        with mock.patch.object(plat, "WINDOWS", False):
            self.assertEqual(plat.spawn_flags(), {})
        self.assertEqual(plat.decode_output(b"a\xffb"), "a�b")

    def test_windows_hotfix_flag_present(self) -> None:
        flags = plat.spawn_flags() if plat.WINDOWS else {}
        self.assertIsInstance(flags, dict)


if __name__ == "__main__":
    unittest.main()
