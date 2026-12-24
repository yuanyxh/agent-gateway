"""Backoff scheduling and diagnostics for hot-layer initialization."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.settings import StorageLayout  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402
from agent_gateway.services.memory import hot as server_memory  # noqa: E402


class HotRetryDelayTest(unittest.TestCase):
    def test_delay_doubles_and_caps(self) -> None:
        delays = [server_memory._hot_retry_delay(i) for i in range(5)]

        self.assertEqual(delays, [0.5, 1.0, 2.0, 4.0, 8.0])


class HotInitDiagnosticsTest(unittest.TestCase):
    def test_failure_logs_qdrant_path(self) -> None:
        with (
            mock.patch.object(server_memory, "Memory") as memory,
            mock.patch.object(time, "sleep"),
            mock.patch.object(server_memory.logger, "error") as error,
        ):
            memory.from_config.side_effect = RuntimeError("lock held")
            ok = server_memory._init_hot_memory()

        self.assertFalse(ok)
        expected = StorageLayout.from_config(
            TenantContext.default_local()
        ).mem0_qdrant_path
        self.assertIn(expected, error.call_args.args[0])
