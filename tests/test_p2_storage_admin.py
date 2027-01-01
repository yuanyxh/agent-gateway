"""P2 T6: unified storage administration endpoint regressions."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.log_utils import _IdentityFormatter
from agent_gateway.core.observability import validate_event
from agent_gateway.core.storage_ports import PORT_CAPABILITIES
from agent_gateway.core.tenant import bind_tenant_context
from agent_gateway.services.storage import admin
from agent_gateway.services.storage.enterprise_connection import (
    DRIVER_LOCAL,
    EnterpriseConnection,
)
from tests.test_p2_enterprise_ports import BUCKET, DSN, _Harness


def _out(result: dict[str, Any]) -> dict[str, Any]:
    return result


def _record_line(index: int) -> str:
    return json.dumps(
        {
            "id": f"mig-{index:04d}",
            "scope": {"tenant_id": "acme", "scope_id": "public:acme", "user_id": "u1"},
            "kind": "fact",
            "layer": "hot",
            "status": "active",
            "version": 1,
            "content": f"synthetic content {index}",
            "provenance": "synthetic",
            "evidence": ["ev-1"],
            "importance": 5,
            "dimensions": {"project": "synthetic"},
        }
    )


class StorageAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.connection = EnterpriseConnection(
            driver="enterprise", pg_dsn=DSN, bucket=BUCKET
        )
        self.state = admin.StorageAdminState()

    def tearDown(self) -> None:
        self.harness.close()

    def test_health_ready_and_three_consecutive_failures(self) -> None:
        with self.assertLogs("server", level="INFO") as logs:
            ok = _out(
                admin.admin_health(
                    connection=self.connection,
                    check=lambda _: True,
                    state=self.state,
                    trace_id="rt_20270101_010000_a1b2c3",
                )
            )
        self.assertTrue(ok["ok"])
        self.assertTrue(ok["ready"])
        self.assertEqual(ok["failures"], 0)
        formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
        payload = json.loads(formatter.format(logs.records[0]))
        self.assertEqual(payload["event"], "storage.admin.audit")
        self.assertEqual(payload["action"], "health")
        self.assertEqual(validate_event("server", "storage.admin.audit", payload), [])

        failed = _out(
            admin.admin_health(
                connection=self.connection,
                check=lambda _: False,
                state=self.state,
            )
        )
        self.assertTrue(failed["ready"])
        self.assertEqual(failed["failures"], 1)
        for _ in range(2):
            failed = _out(
                admin.admin_health(
                    connection=self.connection,
                    check=lambda _: False,
                    state=self.state,
                )
            )
        self.assertFalse(failed["ready"])
        self.assertEqual(failed["failures"], 3)
        recovered = _out(
            admin.admin_health(
                connection=self.connection,
                check=lambda _: True,
                state=self.state,
            )
        )
        self.assertTrue(recovered["ready"])
        self.assertEqual(recovered["failures"], 0)

    def test_capabilities_covers_all_thirteen_ports(self) -> None:
        result = _out(admin.admin_capabilities(connection=self.connection))
        self.assertTrue(result["ok"])
        self.assertEqual(set(result["ports"]), set(PORT_CAPABILITIES))
        self.assertEqual(result["driver"], "enterprise")

    def test_migrate_cursor_backup_and_idempotent_replay(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            source = Path(tmp) / "memory.jsonl"
            source.write_text(
                "\n".join(_record_line(i) for i in range(3)) + "\n",
                encoding="utf-8",
            )
            first = _out(
                admin.admin_migrate(
                    {
                        "source": os.path.relpath(source, Path.cwd()),
                        "cursor": "",
                        "limit": 2,
                    },
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertTrue(first["ok"])
            self.assertEqual(first["processed"], 2)
            self.assertTrue(first["truncated"])
            self.assertEqual(first["next_cursor"], "2")
            self.assertTrue(Path(str(first["backup"])).is_file())

            second = _out(
                admin.admin_migrate(
                    {
                        "source": os.path.relpath(source, Path.cwd()),
                        "cursor": "2",
                        "limit": 2,
                    },
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertTrue(second["ok"])
            self.assertEqual(second["processed"], 1)
            self.assertFalse(second["truncated"])

            replay = _out(
                admin.admin_migrate(
                    {
                        "source": os.path.relpath(source, Path.cwd()),
                        "cursor": "",
                        "limit": 3,
                    },
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertTrue(replay["ok"])
            self.assertEqual(replay["processed"], 3)

            over = _out(
                admin.admin_migrate(
                    {"source": os.path.relpath(source, Path.cwd()), "limit": 999},
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertFalse(over["ok"])
            self.assertEqual(over["reason_code"], "budget_exceeded")

    def test_backup_and_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            source = Path(tmp) / "memory.jsonl"
            source.write_text(_record_line(1) + "\n", encoding="utf-8")
            migrated = _out(
                admin.admin_migrate(
                    {"source": os.path.relpath(source, Path.cwd())},
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertTrue(migrated["ok"])
            backup = _out(
                admin.admin_backup(
                    {"limit": 10},
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertTrue(backup["ok"])
            self.assertEqual(backup["total"], 1)
            self.assertEqual(backup["items"][0]["id"], "mig-0001")

            self.harness.sqlite.execute("DELETE FROM gateway_memory_records")
            self.harness.sqlite.commit()
            restored = _out(
                admin.admin_restore(
                    {"items": backup["items"]},
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertTrue(restored["ok"])
            self.assertEqual(restored["processed"], 1)
            after = _out(
                admin.admin_backup(
                    {},
                    connection=self.connection,
                    session_factory=self.harness.session_factory,
                )
            )
            self.assertEqual(after["items"][0]["content"], "synthetic content 1")

    def test_local_driver_rejects_admin_operations(self) -> None:
        local = EnterpriseConnection(driver=DRIVER_LOCAL, pg_dsn="", bucket="")
        for result in (
            _out(admin.admin_migrate({"source": "x"}, connection=local)),
            _out(admin.admin_backup({}, connection=local)),
            _out(admin.admin_restore({"items": []}, connection=local)),
        ):
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason_code"], "capability_unsupported")

    def test_audit_identity_and_no_secret_leak(self) -> None:
        with (
            bind_tenant_context(self.harness.context),
            self.assertLogs("server", level="INFO") as logs,
        ):
            admin.admin_capabilities(connection=self.connection)
        formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
        formatted = formatter.format(logs.records[0])
        payload = json.loads(formatted)
        for identity in IDENTITY_FIELDS:
            self.assertIn(identity, payload)
        self.assertEqual(validate_event("server", "storage.admin.audit", payload), [])
        self.assertNotIn(DSN, formatted)


if __name__ == "__main__":
    unittest.main()
