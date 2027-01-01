"""Regression tests for the remaining seven enterprise storage ports."""

from __future__ import annotations

import json
import unittest
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from unittest.mock import patch

from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.log_utils import _IdentityFormatter
from agent_gateway.core.memory_domain import AccessPolicy
from agent_gateway.core.observability import validate_event
from agent_gateway.core.storage_ports import (
    PORT_CAPABILITIES,
    BlobStore,
    DocumentStore,
    Embedder,
    GraphStore,
    MemoryStore,
    Outbox,
    Policy,
    ProjectGraphStore,
    QualityStore,
    Reranker,
    SchedulerLease,
    UsageStore,
    VectorIndex,
)
from agent_gateway.core.tenant import bind_tenant_context
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage import enterprise_connection
from agent_gateway.services.storage.enterprise_aux import (
    EnterpriseEmbedder,
    EnterpriseGraphStore,
    EnterprisePolicy,
    EnterpriseProjectGraphStore,
    EnterpriseQualityStore,
    EnterpriseReranker,
    EnterpriseUsageStore,
)
from agent_gateway.services.storage.enterprise_connection import (
    EnterpriseConnection,
    EnterpriseDb,
)
from agent_gateway.services.storage.enterprise_document import (
    EnterpriseBlobStore,
    EnterpriseDocumentStore,
)
from agent_gateway.services.storage.enterprise_relational import (
    EnterpriseMemoryStore,
    EnterpriseOutbox,
    EnterpriseSchedulerLease,
    _EnterprisePort,
)
from agent_gateway.services.storage.enterprise_vector import EnterpriseVectorIndex
from tests.test_p2_enterprise_ports import (
    BUCKET,
    DIAG,
    DSN,
    FOREIGN_SCOPE,
    SCOPE,
    TRACE_ID,
    _Harness,
    _access,
    _record,
)

PORT_CLASSES: dict[str, type[_EnterprisePort]] = {
    "MemoryStore": EnterpriseMemoryStore,
    "VectorIndex": EnterpriseVectorIndex,
    "GraphStore": EnterpriseGraphStore,
    "DocumentStore": EnterpriseDocumentStore,
    "BlobStore": EnterpriseBlobStore,
    "Outbox": EnterpriseOutbox,
    "SchedulerLease": EnterpriseSchedulerLease,
    "Embedder": EnterpriseEmbedder,
    "Reranker": EnterpriseReranker,
    "Policy": EnterprisePolicy,
    "UsageStore": EnterpriseUsageStore,
    "QualityStore": EnterpriseQualityStore,
    "ProjectGraphStore": EnterpriseProjectGraphStore,
}

PORT_PROTOCOLS: dict[str, Any] = {
    "MemoryStore": MemoryStore,
    "VectorIndex": VectorIndex,
    "GraphStore": GraphStore,
    "DocumentStore": DocumentStore,
    "BlobStore": BlobStore,
    "Outbox": Outbox,
    "SchedulerLease": SchedulerLease,
    "Embedder": Embedder,
    "Reranker": Reranker,
    "Policy": Policy,
    "UsageStore": UsageStore,
    "QualityStore": QualityStore,
    "ProjectGraphStore": ProjectGraphStore,
}

PORT_EVENTS = frozenset(
    {
        "storage.port.call",
        "storage.port.reject",
        "storage.port.budget_exceeded",
    }
)
BODY_MARKER = "secret-body-marker-aux"
CONNECTION = EnterpriseConnection(driver="enterprise", pg_dsn=DSN, bucket=BUCKET)


def _out(result: dict[str, JsonValue]) -> dict[str, Any]:
    return dict(result)


def _events(logs: Any) -> list[dict[str, Any]]:
    formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
    return [json.loads(formatter.format(entry)) for entry in logs.records]


def _assert_single_event(logs: Any, *, expected: str = "") -> dict[str, Any]:
    events = _events(logs)
    assert len(events) == 1, f"expected one port event, got {events}"
    event = events[0]
    assert event["event"] in PORT_EVENTS
    if expected:
        assert event["event"] == expected
    for field in IDENTITY_FIELDS:
        assert field in event
    assert validate_event("server", str(event["event"]), event) == []
    assert DSN not in json.dumps(event, ensure_ascii=False)
    assert BODY_MARKER not in json.dumps(event, ensure_ascii=False)
    return event


def _primary_call(name: str, port: Any, access: AccessPolicy) -> dict[str, JsonValue]:
    own_scope: dict[str, JsonValue] = {
        "tenant_id": "acme",
        "scope_id": SCOPE,
        "user_id": "u1",
    }
    calls: dict[str, Callable[[], dict[str, JsonValue]]] = {
        "MemoryStore": lambda: port.put(_record(1), access=access, diagnostics=DIAG),
        "VectorIndex": lambda: port.upsert(
            "p1", (1.0, 0.0), {}, access=access, diagnostics=DIAG
        ),
        "GraphStore": lambda: port.add_edge(
            "a", "b", "rel", access=access, diagnostics=DIAG
        ),
        "DocumentStore": lambda: port.search("needle", access=access, diagnostics=DIAG),
        "BlobStore": lambda: port.put(b"bytes", access=access, diagnostics=DIAG),
        "Outbox": lambda: port.append(
            {"idempotency_key": "evt-1", "scope": own_scope},
            access=access,
            diagnostics=DIAG,
        ),
        "SchedulerLease": lambda: port.acquire(
            "lease-1", access=access, diagnostics=DIAG, owner="owner-a"
        ),
        "Embedder": lambda: port.embed(("text",), access=access, diagnostics=DIAG),
        "Reranker": lambda: port.rank(
            (("query", "text"),), access=access, diagnostics=DIAG
        ),
        "Policy": lambda: port.decide(
            {"action": "read"}, access=access, diagnostics=DIAG
        ),
        "UsageStore": lambda: port.record(
            {"event_id": "u-1", "scope": own_scope, "tokens": 3},
            access=access,
            diagnostics=DIAG,
        ),
        "QualityStore": lambda: port.record(
            {"record_id": "q-1", "scope": own_scope, "score": 0.9},
            access=access,
            diagnostics=DIAG,
        ),
        "ProjectGraphStore": lambda: port.upsert(
            "sym:1", {"kind": "function"}, access=access, diagnostics=DIAG
        ),
    }
    return calls[name]()


class EnterprisePortMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.empty_s3 = patch.dict(
            "os.environ",
            {
                "STORAGE_S3_ENDPOINT": "",
                "STORAGE_S3_ACCESS_KEY": "",
                "STORAGE_S3_SECRET_KEY": "",
            },
        )
        self.empty_s3.start()
        self.ports: dict[str, _EnterprisePort] = {}
        for name, adapter in PORT_CLASSES.items():
            self.ports[name] = adapter(
                self.harness.context,
                connection=CONNECTION,
                session_factory=self.harness.session_factory,
            )

    def tearDown(self) -> None:
        self.empty_s3.stop()
        self.harness.close()

    def test_thirteen_ports_have_explicit_enterprise_owners(self) -> None:
        self.assertEqual(set(PORT_CLASSES), set(PORT_CAPABILITIES))
        self.assertEqual(set(PORT_PROTOCOLS), set(PORT_CAPABILITIES))
        for name, port in self.ports.items():
            with self.subTest(port=name):
                self.assertIsInstance(port, _EnterprisePort)
                self.assertEqual(port.PORT, name)
                self.assertIsInstance(port, PORT_PROTOCOLS[name])
                self.assertTrue(PORT_CAPABILITIES[name].capabilities)

    def test_each_port_call_emits_one_event_and_supports_or_refuses(self) -> None:
        for name, port in self.ports.items():
            with self.subTest(port=name):
                with self.assertLogs("server", level="INFO") as logs:
                    result = _out(_primary_call(name, port, _access()))
                _assert_single_event(logs)
                if not result["ok"]:
                    self.assertEqual(result["reason_code"], "capability_unsupported")
                    self.assertEqual(result["trace_id"], TRACE_ID)
                self.assertEqual(
                    result["reason_code"] in ("", "capability_unsupported"), True
                )


class EnterpriseGraphStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.store = EnterpriseGraphStore(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_add_edge_neighbors_cursor_and_scope_isolation(self) -> None:
        for source, target, relation in (
            ("a", "c", "rel-c"),
            ("a", "b", "rel-b"),
            ("d", "a", "rel-in"),
            ("a", "e", "rel-e"),
        ):
            with self.assertLogs("server", level="INFO") as logs:
                result = _out(
                    self.store.add_edge(
                        source, target, relation, access=_access(), diagnostics=DIAG
                    )
                )
            self.assertTrue(result["ok"])
            _assert_single_event(logs, expected="storage.port.call")

        with self.assertLogs("server", level="INFO") as logs:
            first = _out(
                self.store.neighbors("a", access=_access(), diagnostics=DIAG, limit=2)
            )
        self.assertTrue(first["ok"])
        self.assertEqual(first["total"], 4)
        self.assertEqual(
            first["items"],
            [
                {"neighbor": "b", "relation": "rel-b", "direction": "out"},
                {"neighbor": "c", "relation": "rel-c", "direction": "out"},
            ],
        )
        self.assertTrue(first["truncated"])
        self.assertEqual(first["reason_code"], "budget_exceeded")
        self.assertEqual(first["next_cursor"], "2")
        _assert_single_event(logs, expected="storage.port.budget_exceeded")

        second = _out(
            self.store.neighbors(
                "a", access=_access(), diagnostics=DIAG, cursor="2", limit=2
            )
        )
        self.assertEqual(
            second["items"],
            [
                {"neighbor": "d", "relation": "rel-in", "direction": "in"},
                {"neighbor": "e", "relation": "rel-e", "direction": "out"},
            ],
        )
        self.assertFalse(second["truncated"])
        self.assertEqual(second["next_cursor"], "")

        over = _out(
            self.store.neighbors("a", access=_access(), diagnostics=DIAG, limit=300)
        )
        self.assertFalse(over["ok"])
        self.assertEqual(over["reason_code"], "budget_exceeded")
        self.assertEqual(over["next_cursor"], "0")
        self.assertEqual(over["clamped_to"], 256)

        foreign = _out(
            self.store.neighbors(
                "a", access=_access("globex", FOREIGN_SCOPE), diagnostics=DIAG
            )
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["reason_code"], "scope_invalid")

        foreign_edge = _out(
            self.store.add_edge(
                "a",
                "b",
                "rel",
                access=_access("globex", FOREIGN_SCOPE),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign_edge["ok"])
        self.assertEqual(foreign_edge["reason_code"], "scope_invalid")

        rows = self.harness.sqlite.execute(
            "SELECT tenant_id, scope_id FROM gateway_graph_edges"
        ).fetchall()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row[0] == "acme" and row[1] == SCOPE for row in rows))


class _RecordPortTestMixin:
    harness: _Harness
    port: Any
    id_key: str
    table: str

    def test_record_cas_cursor_and_scope_isolation(self: Any) -> None:
        def entry(index: int, scope: Any = None) -> dict[str, JsonValue]:
            row: dict[str, JsonValue] = {
                self.id_key: f"item-{index:04d}",
                "scope": scope or {"tenant_id": "acme", "scope_id": SCOPE},
                "amount": index,
                "body": BODY_MARKER,
            }
            return row

        with self.assertLogs("server", level="INFO") as logs:
            first = _out(
                self.port.record(
                    entry(1), access=_access(), diagnostics=DIAG, expected_version=0
                )
            )
        self.assertTrue(first["ok"])
        self.assertEqual(first["version"], 1)
        self.assertEqual(first["count"], 1)
        _assert_single_event(logs, expected="storage.port.call")

        conflict = _out(
            self.port.record(
                entry(1), access=_access(), diagnostics=DIAG, expected_version=0
            )
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason_code"], "version_conflict")

        updated = _out(
            self.port.record(
                entry(1, {"tenant_id": "acme", "scope_id": SCOPE}),
                access=_access(),
                diagnostics=DIAG,
                expected_version=1,
            )
        )
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["count"], 1)

        for index in range(2, 6):
            saved = _out(
                self.port.record(entry(index), access=_access(), diagnostics=DIAG)
            )
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["count"], index)

        page = _out(self.port.list(access=_access(), diagnostics=DIAG, limit=2))
        self.assertEqual(page["total"], 5)
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["next_cursor"], "2")
        self.assertTrue(page["truncated"])
        rest = _out(
            self.port.list(access=_access(), diagnostics=DIAG, cursor="2", limit=2)
        )
        self.assertEqual(len(rest["items"]), 2)
        self.assertEqual(rest["next_cursor"], "4")
        last = _out(
            self.port.list(access=_access(), diagnostics=DIAG, cursor="4", limit=2)
        )
        self.assertEqual(len(last["items"]), 1)
        self.assertFalse(last["truncated"])
        self.assertEqual(last["items"][0]["version"], 1)

        over = _out(self.port.list(access=_access(), diagnostics=DIAG, limit=300))
        self.assertFalse(over["ok"])
        self.assertEqual(over["reason_code"], "budget_exceeded")
        self.assertEqual(over["next_cursor"], "0")
        self.assertEqual(over["clamped_to"], 256)

        foreign = _out(
            self.port.record(
                entry(9, {"tenant_id": "globex", "scope_id": FOREIGN_SCOPE}),
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["reason_code"], "scope_invalid")

        foreign_list = _out(
            self.port.list(access=_access("globex", FOREIGN_SCOPE), diagnostics=DIAG)
        )
        self.assertFalse(foreign_list["ok"])
        self.assertEqual(foreign_list["reason_code"], "scope_invalid")

        rows = self.harness.sqlite.execute(
            f"SELECT tenant_id, scope_id FROM {self.table}"
        ).fetchall()
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(row[0] == "acme" and row[1] == SCOPE for row in rows))


class EnterpriseUsageStoreTests(_RecordPortTestMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.id_key = "event_id"
        self.table = "gateway_usage_events"
        self.port = EnterpriseUsageStore(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()


class EnterpriseQualityStoreTests(_RecordPortTestMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.id_key = "record_id"
        self.table = "gateway_quality_records"
        self.port = EnterpriseQualityStore(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()


class EnterpriseProjectGraphStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.store = EnterpriseProjectGraphStore(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_upsert_cas_query_fulltext_cursor_and_scope(self) -> None:
        entries: tuple[tuple[str, dict[str, JsonValue]], ...] = (
            ("pkg.alpha", {"body": BODY_MARKER, "kind": "module"}),
            ("pkg.beta", {"body": "beta notes"}),
            ("pkg.gamma", {"body": "gamma notes"}),
            ("other.delta", {"body": "delta notes"}),
        )
        for symbol, entry in entries:
            with self.assertLogs("server", level="INFO") as logs:
                result = _out(
                    self.store.upsert(symbol, entry, access=_access(), diagnostics=DIAG)
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result["version"], 1)
            _assert_single_event(logs, expected="storage.port.call")

        conflict = _out(
            self.store.upsert(
                "pkg.alpha",
                {"body": "changed"},
                access=_access(),
                diagnostics=DIAG,
                expected_version=5,
            )
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason_code"], "version_conflict")

        updated = _out(
            self.store.upsert(
                "pkg.alpha",
                {"body": "changed", "kind": "module"},
                access=_access(),
                diagnostics=DIAG,
                expected_version=1,
            )
        )
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["version"], 2)

        with self.assertLogs("server", level="INFO") as logs:
            page = _out(
                self.store.query("pkg", access=_access(), diagnostics=DIAG, limit=2)
            )
        self.assertTrue(page["ok"])
        self.assertEqual(page["total"], 3)
        self.assertEqual(
            [item["symbol"] for item in page["items"]], ["pkg.alpha", "pkg.beta"]
        )
        self.assertEqual(page["next_cursor"], "2")
        _assert_single_event(logs, expected="storage.port.budget_exceeded")

        second = _out(
            self.store.query(
                "pkg", access=_access(), diagnostics=DIAG, cursor="2", limit=2
            )
        )
        self.assertEqual([item["symbol"] for item in second["items"]], ["pkg.gamma"])
        self.assertFalse(second["truncated"])

        fulltext = _out(
            self.store.query(
                "gamma notes",
                access=_access(),
                diagnostics=DIAG,
                fulltext=True,
            )
        )
        self.assertEqual([item["symbol"] for item in fulltext["items"]], ["pkg.gamma"])

        over = _out(self.store.query("", access=_access(), diagnostics=DIAG, limit=300))
        self.assertFalse(over["ok"])
        self.assertEqual(over["reason_code"], "budget_exceeded")
        self.assertEqual(over["next_cursor"], "0")
        self.assertEqual(over["clamped_to"], 256)

        foreign = _out(
            self.store.query(
                "pkg", access=_access("globex", FOREIGN_SCOPE), diagnostics=DIAG
            )
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["reason_code"], "scope_invalid")

        foreign_upsert = _out(
            self.store.upsert(
                "pkg.x",
                {"body": "foreign"},
                access=_access("globex", FOREIGN_SCOPE),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign_upsert["ok"])
        self.assertEqual(foreign_upsert["reason_code"], "scope_invalid")

        rows = self.harness.sqlite.execute(
            "SELECT tenant_id, scope_id FROM gateway_project_graph"
        ).fetchall()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row[0] == "acme" and row[1] == SCOPE for row in rows))


class EnterprisePolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.policy = EnterprisePolicy(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_policy_crud_cas_decide_and_scope(self) -> None:
        with self.assertLogs("server", level="INFO") as logs:
            saved = _out(
                self.policy.set_policy(
                    "deny-write",
                    {
                        "decision": "deny",
                        "action": "write",
                        "filters": {"tier": "restricted"},
                        "body": BODY_MARKER,
                    },
                    access=_access(),
                    diagnostics=DIAG,
                    expected_version=0,
                )
            )
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["version"], 1)
        _assert_single_event(logs, expected="storage.port.call")

        conflict = _out(
            self.policy.set_policy(
                "deny-write",
                {"decision": "allow"},
                access=_access(),
                diagnostics=DIAG,
                expected_version=0,
            )
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason_code"], "version_conflict")

        got = _out(
            self.policy.get_policy("deny-write", access=_access(), diagnostics=DIAG)
        )
        self.assertTrue(got["ok"])
        self.assertEqual(got["version"], 1)
        self.assertEqual(got["document"]["action"], "write")

        allowed = _out(
            self.policy.decide(
                {"action": "read", "scope": {"tenant_id": "acme", "scope_id": SCOPE}},
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["decision"], "allow")
        self.assertEqual(allowed["policy_id"], "")

        denied = _out(
            self.policy.decide(
                {
                    "action": "write",
                    "filters": {"tier": "restricted"},
                    "scope": {"tenant_id": "acme", "scope_id": SCOPE},
                },
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertTrue(denied["ok"])
        self.assertEqual(denied["decision"], "deny")
        self.assertEqual(denied["policy_id"], "deny-write")

        other_tier = _out(
            self.policy.decide(
                {"action": "write", "filters": {"tier": "public"}},
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertEqual(other_tier["decision"], "allow")

        foreign = _out(
            self.policy.decide(
                {
                    "action": "read",
                    "scope": {"tenant_id": "globex", "scope_id": FOREIGN_SCOPE},
                },
                access=_access(),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign["ok"])
        self.assertEqual(foreign["reason_code"], "scope_invalid")

        foreign_read = _out(
            self.policy.get_policy(
                "deny-write",
                access=_access("globex", FOREIGN_SCOPE),
                diagnostics=DIAG,
            )
        )
        self.assertFalse(foreign_read["ok"])
        self.assertEqual(foreign_read["reason_code"], "scope_invalid")

        bad_delete = _out(
            self.policy.delete_policy(
                "deny-write",
                access=_access(),
                diagnostics=DIAG,
                expected_version=9,
            )
        )
        self.assertFalse(bad_delete["ok"])
        self.assertEqual(bad_delete["reason_code"], "version_conflict")

        deleted = _out(
            self.policy.delete_policy(
                "deny-write",
                access=_access(),
                diagnostics=DIAG,
                expected_version=1,
            )
        )
        self.assertTrue(deleted["ok"])

        missing = _out(
            self.policy.get_policy("deny-write", access=_access(), diagnostics=DIAG)
        )
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason_code"], "not_found")

        rows = self.harness.sqlite.execute(
            "SELECT tenant_id, scope_id FROM gateway_policy_docs"
        ).fetchall()
        self.assertEqual(rows, [])


class EnterpriseModelPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        self.embedder = EnterpriseEmbedder(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )
        self.reranker = EnterpriseReranker(
            self.harness.context,
            connection=CONNECTION,
            session_factory=self.harness.session_factory,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_embedder_and_reranker_explicitly_refuse_inference(self) -> None:
        with self.assertLogs("server", level="INFO") as logs:
            embedded = _out(
                self.embedder.embed(("sample",), access=_access(), diagnostics=DIAG)
            )
        self.assertFalse(embedded["ok"])
        self.assertEqual(embedded["reason_code"], "capability_unsupported")
        self.assertEqual(embedded["trace_id"], TRACE_ID)
        _assert_single_event(logs, expected="storage.port.reject")

        with self.assertLogs("server", level="INFO") as logs:
            ranked = _out(
                self.reranker.rank(
                    (("query", "document"),), access=_access(), diagnostics=DIAG
                )
            )
        self.assertFalse(ranked["ok"])
        self.assertEqual(ranked["reason_code"], "capability_unsupported")
        self.assertEqual(ranked["trace_id"], TRACE_ID)
        _assert_single_event(logs, expected="storage.port.reject")
        self.assertIsNone(self.harness.db)


class EnterpriseAuxDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()

    def tearDown(self) -> None:
        self.harness.close()

    def _port(self, adapter: type[_EnterprisePort], session_factory: Any = None) -> Any:
        return adapter(
            self.harness.context,
            connection=CONNECTION,
            session_factory=session_factory or self.harness.session_factory,
        )

    def test_audit_events_never_leak_dsn_or_payload_body(self) -> None:
        calls: tuple[tuple[str, Callable[[Any], dict[str, JsonValue]]], ...] = (
            (
                "GraphStore",
                lambda port: port.add_edge(
                    "a", BODY_MARKER, "rel", access=_access(), diagnostics=DIAG
                ),
            ),
            (
                "UsageStore",
                lambda port: port.record(
                    {"event_id": "u-1", "body": BODY_MARKER},
                    access=_access(),
                    diagnostics=DIAG,
                ),
            ),
            (
                "QualityStore",
                lambda port: port.record(
                    {"record_id": "q-1", "body": BODY_MARKER},
                    access=_access(),
                    diagnostics=DIAG,
                ),
            ),
            (
                "ProjectGraphStore",
                lambda port: port.upsert(
                    "sym-1", {"body": BODY_MARKER}, access=_access(), diagnostics=DIAG
                ),
            ),
            (
                "Policy",
                lambda port: port.set_policy(
                    "p-1", {"body": BODY_MARKER}, access=_access(), diagnostics=DIAG
                ),
            ),
        )
        for name, call in calls:
            with self.subTest(port=name):
                port = self._port(PORT_CLASSES[name])
                with (
                    bind_tenant_context(self.harness.context),
                    self.assertLogs("server", level="INFO") as logs,
                ):
                    result = _out(call(port))
                self.assertTrue(result["ok"])
                _assert_single_event(logs, expected="storage.port.call")

    def test_connection_failure_is_sanitized_and_rolls_back(self) -> None:
        @contextmanager
        def failing_session() -> Iterator[EnterpriseDb]:
            raise enterprise_connection.EnterpriseDbError("connection reset")
            yield  # pragma: no cover

        port = self._port(EnterpriseProjectGraphStore, failing_session)
        with self.assertLogs("server", level="INFO") as logs:
            result = _out(
                port.upsert(
                    "sym-1", {"body": BODY_MARKER}, access=_access(), diagnostics=DIAG
                )
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "invalid_request")
        self.assertEqual(result["trace_id"], TRACE_ID)
        _assert_single_event(logs, expected="storage.port.reject")
        self.assertEqual(
            self.harness.sqlite.execute(
                "SELECT COUNT(*) FROM gateway_project_graph"
            ).fetchone()[0],
            0,
        )


if __name__ == "__main__":
    unittest.main()
