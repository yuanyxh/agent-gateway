"""Enterprise storage port regression tests over a SQLite-backed SQL test double."""

from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import psycopg

from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.log_utils import _IdentityFormatter
from agent_gateway.core.memory_domain import AccessPolicy, Diagnostics, MemoryRecord
from agent_gateway.core.observability import validate_event
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage import enterprise_connection
from agent_gateway.services.storage.enterprise_connection import (
    EnterpriseConnection,
    EnterpriseDb,
    enterprise_session,
)
from agent_gateway.services.storage.enterprise_vector import EnterpriseVectorIndex
from agent_gateway.services.storage.enterprise_relational import (
    EnterpriseMemoryStore,
    EnterpriseOutbox,
    EnterpriseSchedulerLease,
)

TRACE_ID = "rt_20270101_010000_a1b2c3"
DIAG = Diagnostics(trace_id=TRACE_ID, request_id="req-p2")
SCOPE = tenant_public_scope_id("acme")
FOREIGN_SCOPE = tenant_public_scope_id("globex")
DSN = "postgresql://local-test@127.0.0.1:5432/synthetic"
BUCKET = "gateway-objects"


class FakeDb(EnterpriseDb):
    """Translates the enterprise SQL dialect to SQLite for deterministic unit tests."""

    def __init__(self, conn: sqlite3.Connection, tenant_id: str, scope_id: str) -> None:
        super().__init__(cast_any(conn), tenant_id, scope_id)
        self._conn = conn
        self.executed: list[str] = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "set_config" in sql:
            return []
        if "<=>" in sql:
            return self._execute_vector(sql, params)
        translated = sql.replace("%s", "?").replace(" FOR UPDATE", "")
        translated = translated.replace("::jsonb", "").replace("::integer", "")
        translated = translated.replace(
            "payload ->> ?", "json_extract(payload, '$.' || ?)"
        )
        self.executed.append(translated)
        try:
            cur = self._conn.execute(translated, params)
        except sqlite3.IntegrityError as exc:
            raise psycopg.errors.UniqueViolation("duplicate key") from exc
        if cur.description is None:
            return []
        columns = [col[0] for col in cur.description]
        return [dict(zip(columns, row, strict=False)) for row in cur.fetchall()]

    def _execute_vector(
        self, sql: str, params: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        query_vec = _parse_vector(str(params[0]))
        size, offset = int(params[-2]), int(params[-1])
        translated = (
            sql.split(" ORDER BY embedding")[0]
            .replace("1 - (embedding <=> %s) AS score", "embedding AS score")
            .replace("%s", "?")
            .replace("::jsonb", "")
            .replace("payload ->> ?", "json_extract(payload, '$.' || ?)")
        )
        self.executed.append(translated)
        cur = self._conn.execute(translated, params[1:-3])
        columns = [col[0] for col in cur.description or []]
        scored: list[dict[str, Any]] = []
        for row in cur.fetchall():
            entry = dict(zip(columns, row, strict=False))
            stored = _parse_vector(str(entry["score"]))
            scored.append(
                {
                    "id": entry["id"],
                    "payload": entry["payload"],
                    "score": round(_cosine(query_vec, stored), 6),
                }
            )
        scored.sort(key=lambda item: (-item["score"], item["id"]))
        return scored[offset : offset + size]

    def commit(self) -> None:
        self.commits += 1
        self._conn.commit()

    def rollback(self) -> None:
        self.rollbacks += 1
        self._conn.rollback()

    def close(self) -> None:
        return None


def cast_any(value: Any) -> Any:
    return value


def _parse_vector(literal: str) -> list[float]:
    return [float(part) for part in literal.strip("[]").split(",") if part.strip()]


def _cosine(left: list[float], right: list[float]) -> float:
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return 0.0
    return sum(a * b for a, b in zip(left, right, strict=False)) / (
        left_norm * right_norm
    )


def _sqlite_schema() -> str:
    path = Path(enterprise_connection.__file__).with_name("enterprise_schema.sql")
    sql = path.read_text(encoding="utf-8")
    lines: list[str] = []
    in_do = False
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("DO $$"):
            in_do = True
            continue
        if in_do:
            if stripped == "END $$;":
                in_do = False
            continue
        if stripped.startswith("--") or stripped.startswith("CREATE EXTENSION"):
            continue
        if stripped.startswith("ALTER TABLE") and "ROW LEVEL SECURITY" in stripped:
            continue
        if stripped.startswith("FORCE ROW LEVEL SECURITY"):
            continue
        if stripped.startswith("CREATE POLICY") or stripped.startswith("CREATE INDEX"):
            continue
        if stripped.startswith("COMMENT ON"):
            continue
        translated = (
            line.replace("TIMESTAMPTZ", "TEXT")
            .replace("JSONB", "TEXT")
            .replace("DOUBLE PRECISION", "REAL")
            .replace(
                "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
                "INTEGER PRIMARY KEY AUTOINCREMENT",
            )
            .replace("VECTOR", "TEXT")
        )
        lines.append(translated)
    return "\n".join(lines)


class _Harness:
    def __init__(self, *, tenant_id: str = "acme", scope_id: str = SCOPE) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        sqlite_path = Path(self.tmp.name) / "enterprise.db"
        self.sqlite = sqlite3.connect(
            str(sqlite_path), isolation_level=None, check_same_thread=False
        )
        self.sqlite.row_factory = sqlite3.Row
        self.sqlite.executescript(_sqlite_schema())
        self.tenant_id = tenant_id
        self.scope_id = scope_id
        self.db: FakeDb | None = None
        self.context = TenantContext(
            tenant_id=tenant_id, user_id="u1", root=self.tmp.name
        )
        object.__setattr__(self.context, "scope_id", scope_id)
        self.notes_patch = patch(
            "agent_gateway.services.storage.local_ports.notes_dir",
            side_effect=lambda ctx: (
                str(Path(ctx.root) / "notes") if ctx is not None else ""
            ),
        )
        self.scope_patch = patch(
            "agent_gateway.services.storage.local_ports.bound_scope_id",
            side_effect=lambda ctx: getattr(ctx, "scope_id", ""),
        )
        self.config_patch = patch.dict(
            "os.environ",
            {
                "STORAGE_BACKEND_DRIVER": "enterprise",
                "STORAGE_PG_DSN": DSN,
                "STORAGE_BUCKET": BUCKET,
            },
        )
        self.notes_patch.start()
        self.scope_patch.start()
        self.config_patch.start()

    def factory(self) -> FakeDb:
        self.sqlite.execute("BEGIN IMMEDIATE")
        self.db = FakeDb(self.sqlite, self.tenant_id, self.scope_id)
        return self.db

    @contextmanager
    def session_factory(self) -> Iterator[EnterpriseDb]:
        with enterprise_session(
            EnterpriseConnection(driver="enterprise", pg_dsn=DSN, bucket=BUCKET),
            self.tenant_id,
            self.scope_id,
            db_factory=self.factory,
        ) as db:
            yield db

    def close(self) -> None:
        self.config_patch.stop()
        self.scope_patch.stop()
        self.notes_patch.stop()
        self.sqlite.close()
        self.tmp.cleanup()


def _access(tenant_id: str = "acme", scope_id: str = SCOPE) -> AccessPolicy:
    return AccessPolicy(
        principal=Principal(
            tenant_id=tenant_id,
            user_id="u1",
            readable_scope_ids=(scope_id,),
            agent_id="agent-1",
        ),
        scope_filter=ScopeFilter(tenant_id=tenant_id, readable_scope_ids=(scope_id,)),
        mode="personal",
        diagnostics=DIAG,
    )


def _record(
    index: int, *, scope: ScopeRef | None = None, content: str = ""
) -> MemoryRecord:
    return MemoryRecord(
        id=f"rec-{index:04d}",
        scope=scope or ScopeRef(tenant_id="acme", scope_id=SCOPE),
        kind="fact",
        layer="hot",
        status="active",
        version=1,
        content=content or f"record content {index}",
        provenance="synthetic",
        evidence=("ev-1",),
        importance=5,
        dimensions={"project": "synthetic"},
        diagnostics=DIAG,
    )


def _out(result: dict[str, JsonValue]) -> dict[str, Any]:
    return dict(result)


class EnterpriseRelationalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.connection = EnterpriseConnection(
            driver="enterprise", pg_dsn=DSN, bucket=BUCKET
        )
        self.store = EnterpriseMemoryStore(
            self.harness.context,
            connection=self.connection,
            session_factory=self.harness.session_factory,
        )
        self.outbox = EnterpriseOutbox(
            self.harness.context,
            connection=self.connection,
            session_factory=self.harness.session_factory,
        )
        self.leases = EnterpriseSchedulerLease(
            self.harness.context,
            connection=self.connection,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_memory_roundtrip_cas_duplicate_and_scope_isolation(self) -> None:
        record = _record(1)
        with self.assertLogs("server", level="INFO") as logs:
            first = _out(self.store.put(record, access=_access(), diagnostics=DIAG))
        self.assertTrue(first["ok"])
        self.assertFalse(first["duplicate"])
        self.assertEqual(first["version"], 1)
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.call"', logs.records[0].getMessage())

        duplicate = _out(self.store.put(record, access=_access(), diagnostics=DIAG))
        self.assertTrue(duplicate["ok"])
        self.assertTrue(duplicate["duplicate"])

        conflict = _out(
            self.store.put(
                record, access=_access(), diagnostics=DIAG, expected_version=7
            )
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason_code"], "version_conflict")

        updated = _record(1, content="updated")
        object.__setattr__(updated, "version", 2)
        ok = _out(
            self.store.put(
                updated, access=_access(), diagnostics=DIAG, expected_version=1
            )
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["version"], 2)

        got = _out(self.store.get("rec-0001", access=_access(), diagnostics=DIAG))
        self.assertTrue(got["ok"])
        self.assertEqual(got["record"]["content"], "updated")
        self.assertEqual(got["record"]["version"], 2)

        foreign = _out(
            self.store.get(
                "rec-0001", access=_access("globex", FOREIGN_SCOPE), diagnostics=DIAG
            )
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["reason_code"], "scope_invalid")

        foreign_put = _out(
            self.store.put(
                _record(2, scope=ScopeRef(tenant_id="globex", scope_id=FOREIGN_SCOPE)),
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign_put["ok"])
        self.assertEqual(foreign_put["reason_code"], "scope_invalid")

    def test_memory_cursor_continuation_and_budget(self) -> None:
        for index in range(5):
            result = _out(
                self.store.put(_record(index), access=_access(), diagnostics=DIAG)
            )
            self.assertTrue(result["ok"])

        with self.assertLogs("server", level="INFO") as logs:
            page = _out(
                self.store.list(access=_access(), diagnostics=DIAG, cursor="", limit=2)
            )
        self.assertTrue(page["ok"])
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["total"], 5)
        self.assertTrue(page["truncated"])
        self.assertEqual(page["next_cursor"], "2")
        self.assertEqual(page["reason_code"], "budget_exceeded")
        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            '"event": "storage.port.budget_exceeded"', logs.records[0].getMessage()
        )

        page2 = _out(
            self.store.list(access=_access(), diagnostics=DIAG, cursor="2", limit=2)
        )
        self.assertEqual(
            [item["id"] for item in page2["items"]], ["rec-0002", "rec-0003"]
        )
        self.assertEqual(page2["next_cursor"], "4")

        page3 = _out(
            self.store.list(access=_access(), diagnostics=DIAG, cursor="4", limit=2)
        )
        self.assertEqual([item["id"] for item in page3["items"]], ["rec-0004"])
        self.assertFalse(page3["truncated"])
        self.assertEqual(page3["next_cursor"], "")

        over = _out(self.store.list(access=_access(), diagnostics=DIAG, limit=999))
        self.assertFalse(over["ok"])
        self.assertEqual(over["reason_code"], "budget_exceeded")

    def test_outbox_idempotency_and_tenant_scope(self) -> None:
        event: dict[str, JsonValue] = {
            "idempotency_key": "evt-1",
            "type": "synthetic",
            "scope": {"tenant_id": "acme", "scope_id": SCOPE, "user_id": "u1"},
        }
        with self.assertLogs("server", level="INFO") as logs:
            first = _out(self.outbox.append(event, access=_access(), diagnostics=DIAG))
        self.assertTrue(first["ok"])
        self.assertFalse(first["duplicate"])
        self.assertEqual(len(logs.records), 1)

        again = _out(self.outbox.append(event, access=_access(), diagnostics=DIAG))
        self.assertTrue(again["ok"])
        self.assertTrue(again["duplicate"])

        listed = _out(self.outbox.list(access=_access(), diagnostics=DIAG))
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["idempotency_key"], "evt-1")

        bad_scope = _out(
            self.outbox.append(
                {
                    "idempotency_key": "evt-2",
                    "scope": {"tenant_id": "globex", "scope_id": FOREIGN_SCOPE},
                },
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(bad_scope["ok"])
        self.assertEqual(bad_scope["reason_code"], "scope_invalid")

        missing_key = _out(
            self.outbox.append(
                {"type": "synthetic"}, access=_access(), diagnostics=DIAG
            )
        )
        self.assertFalse(missing_key["ok"])
        self.assertEqual(missing_key["reason_code"], "invalid_request")

    def test_lease_acquire_heartbeat_release_and_conflict(self) -> None:
        with self.assertLogs("server", level="INFO") as logs:
            first = _out(
                self.leases.acquire(
                    "lease-1",
                    access=_access(),
                    diagnostics=DIAG,
                    owner="owner-a",
                    ttl_s=60.0,
                )
            )
        self.assertTrue(first["ok"])
        self.assertEqual(first["owner"], "owner-a")
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(first["version"], 1)
        self.assertEqual(len(logs.records), 1)

        held = _out(
            self.leases.acquire(
                "lease-1", access=_access(), diagnostics=DIAG, owner="owner-b"
            )
        )
        self.assertFalse(held["ok"])
        self.assertEqual(held["reason_code"], "lease_held")

        version_conflict = _out(
            self.leases.acquire(
                "lease-1",
                access=_access(),
                diagnostics=DIAG,
                owner="owner-a",
                expected_version=9,
            )
        )
        self.assertFalse(version_conflict["ok"])
        self.assertEqual(version_conflict["reason_code"], "version_conflict")

        beat = _out(
            self.leases.heartbeat(
                "lease-1",
                access=_access(),
                diagnostics=DIAG,
                owner="owner-a",
                expected_version=1,
            )
        )
        self.assertTrue(beat["ok"])
        self.assertEqual(beat["version"], 2)

        wrong_owner = _out(
            self.leases.heartbeat(
                "lease-1", access=_access(), diagnostics=DIAG, owner="owner-b"
            )
        )
        self.assertFalse(wrong_owner["ok"])
        self.assertEqual(wrong_owner["reason_code"], "lease_held")

        released = _out(
            self.leases.release(
                "lease-1",
                access=_access(),
                diagnostics=DIAG,
                owner="owner-a",
                expected_version=2,
            )
        )
        self.assertTrue(released["ok"])

        reacquired = _out(
            self.leases.acquire(
                "lease-1", access=_access(), diagnostics=DIAG, owner="owner-b"
            )
        )
        self.assertTrue(reacquired["ok"])
        self.assertEqual(reacquired["attempts"], 1)

    def test_connection_failure_rolls_back_and_emits_reject(self) -> None:
        @contextmanager
        def failing_session() -> Iterator[EnterpriseDb]:
            raise enterprise_connection.EnterpriseDbError("connection reset")
            yield  # pragma: no cover

        store = EnterpriseMemoryStore(
            self.harness.context,
            connection=self.connection,
            session_factory=failing_session,
        )
        with self.assertLogs("server", level="INFO") as logs:
            result = _out(store.put(_record(9), access=_access(), diagnostics=DIAG))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "invalid_request")
        self.assertEqual(result["trace_id"], TRACE_ID)
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.reject"', logs.records[0].getMessage())
        self.assertNotIn(DSN, logs.records[0].getMessage())

        self.assertTrue(
            _out(self.store.get("rec-0009", access=_access(), diagnostics=DIAG))["ok"]
            is False
        )

    def test_audit_payload_never_contains_dsn(self) -> None:
        self.assertNotIn("postgresql://", repr(self.connection))
        record = _record(3, content="secret-body-marker")
        with (
            bind_tenant_context(self.harness.context),
            self.assertLogs("server", level="INFO") as logs,
        ):
            self.store.put(record, access=_access(), diagnostics=DIAG)
        formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
        formatted = formatter.format(logs.records[0])
        payload = json.loads(formatted)
        self.assertEqual(payload["event"], "storage.port.call")
        for identity in IDENTITY_FIELDS:
            self.assertIn(identity, payload)
        self.assertEqual(validate_event("server", "storage.port.call", payload), [])
        self.assertNotIn(DSN, formatted)
        self.assertNotIn("secret-body-marker", formatted)

    def test_registry_selects_enterprise_ports_from_explicit_config(self) -> None:
        from agent_gateway.services.storage import PORT_FACTORIES
        from agent_gateway.services.storage.backend_ports import register_backend_ports

        values = {
            "STORAGE_BACKEND_DRIVER": "enterprise",
            "STORAGE_PG_DSN": DSN,
            "STORAGE_BUCKET": BUCKET,
        }
        try:
            with patch(
                "agent_gateway.services.storage.enterprise_connection.get",
                side_effect=lambda key, default="", **_: values.get(key, default),
            ):
                register_backend_ports()
                self.assertIsInstance(
                    PORT_FACTORIES["MemoryStore"](None), EnterpriseMemoryStore
                )
                self.assertIsInstance(
                    PORT_FACTORIES["VectorIndex"](None), EnterpriseVectorIndex
                )
                self.assertIsInstance(PORT_FACTORIES["Outbox"](None), EnterpriseOutbox)
                self.assertIsInstance(
                    PORT_FACTORIES["SchedulerLease"](None), EnterpriseSchedulerLease
                )
                from agent_gateway.core.storage_ports import PORT_CAPABILITIES
                from agent_gateway.services.storage.enterprise_aux import (
                    EnterpriseEmbedder,
                    EnterpriseGraphStore,
                    EnterprisePolicy,
                    EnterpriseProjectGraphStore,
                    EnterpriseQualityStore,
                    EnterpriseReranker,
                    EnterpriseUsageStore,
                )
                from agent_gateway.services.storage.enterprise_document import (
                    EnterpriseBlobStore,
                    EnterpriseDocumentStore,
                )

                expected = {
                    "MemoryStore": EnterpriseMemoryStore,
                    "VectorIndex": EnterpriseVectorIndex,
                    "GraphStore": EnterpriseGraphStore,
                    "DocumentStore": EnterpriseDocumentStore,
                    "BlobStore": EnterpriseBlobStore,
                    "Outbox": EnterpriseOutbox,
                    "SchedulerLease": EnterpriseSchedulerLease,
                    "UsageStore": EnterpriseUsageStore,
                    "QualityStore": EnterpriseQualityStore,
                    "ProjectGraphStore": EnterpriseProjectGraphStore,
                    "Policy": EnterprisePolicy,
                    "Embedder": EnterpriseEmbedder,
                    "Reranker": EnterpriseReranker,
                }
                self.assertEqual(set(expected), set(PORT_CAPABILITIES))
                for name, cls in expected.items():
                    self.assertIsInstance(PORT_FACTORIES[name](None), cls)
        finally:
            with patch(
                "agent_gateway.services.storage.enterprise_connection.get",
                return_value="",
            ):
                register_backend_ports()


class EnterpriseVectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.index = EnterpriseVectorIndex(
            self.harness.context,
            connection=EnterpriseConnection(
                driver="enterprise", pg_dsn=DSN, bucket=BUCKET
            ),
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_upsert_query_filter_scope_and_cursor(self) -> None:
        points: list[tuple[str, tuple[float, ...], dict[str, JsonValue]]] = [
            ("p1", (1.0, 0.0, 0.0, 0.0), {"category": "alpha"}),
            ("p2", (0.9, 0.1, 0.0, 0.0), {"category": "alpha"}),
            ("p3", (0.0, 1.0, 0.0, 0.0), {"category": "beta"}),
            ("p4", (0.0, 0.0, 1.0, 0.0), {"category": "alpha"}),
        ]
        for point_id, vector, payload in points:
            with self.assertLogs("server", level="INFO") as logs:
                result = _out(
                    self.index.upsert(
                        point_id, vector, payload, access=_access(), diagnostics=DIAG
                    )
                )
            self.assertTrue(result["ok"])
            self.assertEqual(len(logs.records), 1)

        first = _out(
            self.index.query(
                (1.0, 0.0, 0.0, 0.0), access=_access(), diagnostics=DIAG, limit=2
            )
        )
        self.assertTrue(first["ok"])
        self.assertEqual([item["id"] for item in first["items"]], ["p1", "p2"])
        self.assertTrue(first["truncated"])
        self.assertEqual(first["next_cursor"], "2")
        self.assertEqual(first["items"][0]["score"], 1.0)

        second = _out(
            self.index.query(
                (1.0, 0.0, 0.0, 0.0),
                access=_access(),
                diagnostics=DIAG,
                cursor="2",
                limit=2,
            )
        )
        self.assertEqual([item["id"] for item in second["items"]], ["p3", "p4"])
        self.assertFalse(second["truncated"])

        filtered = _out(
            self.index.query(
                (1.0, 0.0, 0.0, 0.0),
                access=_access(),
                diagnostics=DIAG,
                filters={"category": "beta"},
            )
        )
        self.assertEqual([item["id"] for item in filtered["items"]], ["p3"])

        foreign = _out(
            self.index.query(
                (1.0, 0.0, 0.0, 0.0),
                access=_access("globex", FOREIGN_SCOPE),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["reason_code"], "scope_invalid")
        empty = _out(
            self.index.query(
                (1.0, 0.0, 0.0, 0.0),
                access=_access(),
                diagnostics=DIAG,
                filters={"category": "none"},
            )
        )
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["items"], [])

    def test_candidate_cap_reports_truncation_and_cursor(self) -> None:
        from agent_gateway.services.storage import enterprise_vector

        with patch.object(enterprise_vector, "MAX_VECTOR_CANDIDATES", 10):
            for index in range(12):
                vector = (1.0, index / 100.0, 0.0, 0.0)
                result = _out(
                    self.index.upsert(
                        f"v-{index:03d}", vector, {}, access=_access(), diagnostics=DIAG
                    )
                )
                self.assertTrue(result["ok"])
            page = _out(
                self.index.query(
                    (1.0, 0.0, 0.0, 0.0), access=_access(), diagnostics=DIAG, limit=5
                )
            )
            self.assertTrue(page["truncated"])
            self.assertEqual(page["next_cursor"], "5")
            self.assertEqual(page["total_matches"], 12)
            self.assertEqual(page["total"], 10)

    def test_dict_row_execute_preserves_values(self) -> None:
        from agent_gateway.services.storage.enterprise_connection import EnterpriseDb

        class _Cursor:
            description = [("id",), ("version",)]

            def fetchall(self) -> list[dict[str, Any]]:
                return [{"id": "rec-1", "version": 3}]

        class _Conn:
            def execute(self, sql: str, params: tuple[Any, ...]) -> _Cursor:
                return _Cursor()

        db = EnterpriseDb(
            cast_any(_Conn()), "acme", _access().scope_filter.active_scope_id
        )
        self.assertEqual(
            db.execute("SELECT id, version FROM t"), [{"id": "rec-1", "version": 3}]
        )


if __name__ == "__main__":
    unittest.main()
