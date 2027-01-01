"""T1: enterprise storage driver selection and explicit configuration."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.config_schema import _build_keys
from agent_gateway.core.memory_domain import DomainBoundaryError
from agent_gateway.services.storage.enterprise_connection import (
    DRIVER_ENTERPRISE,
    DRIVER_LOCAL,
    EnterpriseConnection,
)


class EnterpriseConfigTests(unittest.TestCase):
    def test_schema_registers_storage_backend_keys(self) -> None:
        keys = _build_keys()
        self.assertIn("storage.backend.driver", keys)
        self.assertIn("storage.backend.pgDsn", keys)
        self.assertIn("storage.backend.bucket", keys)
        self.assertEqual(
            keys["storage.backend.driver"]["enum"], ["local", "enterprise"]
        )

    def test_default_driver_is_local(self) -> None:
        with patch(
            "agent_gateway.services.storage.enterprise_connection.get", return_value=""
        ):
            conn = EnterpriseConnection.from_config()
        self.assertEqual(conn.driver, DRIVER_LOCAL)
        self.assertEqual(conn.pg_dsn, "")
        self.assertEqual(conn.bucket, "")

    def test_unknown_driver_rejected_with_stable_reason(self) -> None:
        with patch(
            "agent_gateway.services.storage.enterprise_connection.get",
            return_value="mysql",
        ):
            with self.assertRaises(DomainBoundaryError) as caught:
                EnterpriseConnection.from_config()
        self.assertEqual(caught.exception.reason_code, "invalid_request")
        self.assertTrue(caught.exception.trace_id.startswith("rt_"))

    def test_enterprise_requires_dsn_and_bucket(self) -> None:
        values = {
            "STORAGE_BACKEND_DRIVER": DRIVER_ENTERPRISE,
            "STORAGE_PG_DSN": "postgresql://example.invalid/db",
            "STORAGE_BUCKET": "",
        }
        with patch(
            "agent_gateway.services.storage.enterprise_connection.get",
            side_effect=lambda key, default="", **_: values.get(key, default),
        ):
            with self.assertRaises(DomainBoundaryError) as caught:
                EnterpriseConnection.from_config()
        self.assertEqual(caught.exception.reason_code, "capability_unsupported")
        self.assertTrue(caught.exception.trace_id.startswith("rt_"))

    def test_enterprise_connection_reads_explicit_values(self) -> None:
        values = {
            "STORAGE_BACKEND_DRIVER": DRIVER_ENTERPRISE,
            "STORAGE_PG_DSN": "postgresql://example.invalid/db",
            "STORAGE_BUCKET": "synthetic-bucket",
        }
        with patch(
            "agent_gateway.services.storage.enterprise_connection.get",
            side_effect=lambda key, default="", **_: values.get(key, default),
        ):
            conn = EnterpriseConnection.from_config()
        self.assertEqual(conn.driver, DRIVER_ENTERPRISE)
        self.assertEqual(conn.pg_dsn, values["STORAGE_PG_DSN"])
        self.assertEqual(conn.bucket, values["STORAGE_BUCKET"])
        self.assertNotIn(values["STORAGE_PG_DSN"], repr(conn))

    def test_storage_import_without_psycopg(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        code = (
            "import sys; sys.modules['psycopg'] = None; "
            "import agent_gateway.services.storage as s; "
            "assert len(s.PORT_FACTORIES) == 13"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
