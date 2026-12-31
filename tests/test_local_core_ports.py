"""Local core storage port regressions: MemoryStore, VectorIndex, GraphStore."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from agent_gateway.core.memory_domain import AccessPolicy, Diagnostics, MemoryRecord
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
)
from agent_gateway.core.storage_ports import (
    GraphStore,
    MemoryStore,
    VectorIndex,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage import PORT_FACTORIES, create_local_storage
from agent_gateway.services.storage.local_ports import (
    LocalGraphStore,
    LocalMemoryStore,
    LocalVectorIndex,
    register_local_ports,
)

TRACE_ID = "rt_20261231_180000_a1b2c3"
DIAG = Diagnostics(trace_id=TRACE_ID, request_id="req-core")
SCOPE = tenant_public_scope_id("local")
FOREIGN_SCOPE = tenant_public_scope_id("other")
PRINCIPAL = Principal(
    tenant_id="local", user_id="u1", readable_scope_ids=(SCOPE,), agent_id="agent-1"
)
ACCESS = AccessPolicy(
    principal=PRINCIPAL,
    scope_filter=ScopeFilter(tenant_id="local", readable_scope_ids=(SCOPE,)),
    mode="personal",
    diagnostics=DIAG,
)


def _context(
    root: str, *, tenant_id: str = "local", scope_id: str = ""
) -> TenantContext:
    ctx = TenantContext(tenant_id=tenant_id, user_id="u1", root=root)
    object.__setattr__(ctx, "scope_id", scope_id)
    return ctx


def _out(result: dict[str, JsonValue]) -> dict[str, Any]:
    return cast(dict[str, Any], result)


def _access(tenant_id: str, scope_id: str) -> AccessPolicy:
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
        scope=scope or ScopeRef(tenant_id="local", scope_id=SCOPE),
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


class LocalCorePortsTests(unittest.TestCase):
    def setUp(self) -> None:
        register_local_ports()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.context = _context(str(self.root))
        self.notes_patch = patch(
            "agent_gateway.services.storage.local_ports.notes_dir",
            side_effect=lambda ctx: str(Path(ctx.root) / "notes"),
        )
        self.scope_patch = patch(
            "agent_gateway.services.storage.local_ports.bound_scope_id",
            side_effect=lambda ctx: getattr(ctx, "scope_id", ""),
        )
        self.notes_patch.start()
        self.scope_patch.start()
        self.ports = create_local_storage(self.context)

    def tearDown(self) -> None:
        self.scope_patch.stop()
        self.notes_patch.stop()
        self.tmp.cleanup()

    def test_registered_core_ports_satisfy_protocols(self) -> None:
        self.assertEqual(
            set(PORT_FACTORIES),
            {
                "MemoryStore",
                "VectorIndex",
                "GraphStore",
                "DocumentStore",
                "BlobStore",
                "Outbox",
                "SchedulerLease",
                "Embedder",
                "Reranker",
                "Policy",
                "UsageStore",
                "QualityStore",
                "ProjectGraphStore",
            },
        )
        self.assertIsInstance(self.ports.get("MemoryStore"), MemoryStore)
        self.assertIsInstance(self.ports.get("VectorIndex"), VectorIndex)
        self.assertIsInstance(self.ports.get("GraphStore"), GraphStore)
        self.assertIsInstance(self.ports.get("MemoryStore"), LocalMemoryStore)
        self.assertIsInstance(self.ports.get("VectorIndex"), LocalVectorIndex)
        self.assertIsInstance(self.ports.get("GraphStore"), LocalGraphStore)

    def test_memory_store_put_get_and_cursor_continuation(self) -> None:
        store = self.ports.get("MemoryStore")
        assert isinstance(store, LocalMemoryStore)
        for index in range(100):
            result = _out(store.put(_record(index), access=ACCESS, diagnostics=DIAG))
            self.assertEqual(result["reason_code"], "")
            self.assertTrue(result["ok"])
        single = _out(store.get("rec-0010", access=ACCESS, diagnostics=DIAG))
        self.assertEqual(single["record"]["id"], "rec-0010")
        first = _out(store.list(access=ACCESS, diagnostics=DIAG))
        self.assertEqual(first["reason_code"], "budget_exceeded")
        self.assertEqual(first["trace_id"], TRACE_ID)
        self.assertTrue(first["truncated"])
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        seen = {item["id"] for item in first["items"]}
        second = _out(store.list(cursor=cursor, access=ACCESS, diagnostics=DIAG))
        seen.update(item["id"] for item in second["items"])
        self.assertEqual(len(seen), 100)
        self.assertEqual(second["reason_code"], "")
        self.assertFalse(second["truncated"])

    def test_memory_store_rejects_oversize_and_cross_scope(self) -> None:
        store = self.ports.get("MemoryStore")
        assert isinstance(store, LocalMemoryStore)
        oversize = _out(
            store.put(_record(1, content="x" * 40000), access=ACCESS, diagnostics=DIAG)
        )
        self.assertEqual(oversize["reason_code"], "budget_exceeded")
        self.assertEqual(oversize["trace_id"], TRACE_ID)
        foreign = _out(
            store.put(
                _record(2, scope=ScopeRef(tenant_id="other", scope_id=FOREIGN_SCOPE)),
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(foreign["reason_code"], "scope_invalid")
        self.assertEqual(foreign["trace_id"], TRACE_ID)

    def test_vector_index_query_and_cursor_continuation(self) -> None:
        index = self.ports.get("VectorIndex")
        assert isinstance(index, LocalVectorIndex)
        for item in range(100):
            vector = tuple(1.0 if (item % 4) == axis else 0.0 for axis in range(4))
            result = _out(
                index.upsert(
                    f"vec-{item:04d}",
                    vector,
                    {"group": item % 4},
                    access=ACCESS,
                    diagnostics=DIAG,
                )
            )
            self.assertTrue(result["ok"])
        first = _out(index.query((1.0, 1.0, 1.0, 1.0), access=ACCESS, diagnostics=DIAG))
        self.assertEqual(first["reason_code"], "budget_exceeded")
        self.assertTrue(first["truncated"])
        self.assertTrue(first["next_cursor"])
        second = _out(
            index.query(
                (1.0, 1.0, 1.0, 1.0),
                cursor=first["next_cursor"],
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(second["reason_code"], "")
        self.assertEqual(len(first["items"]) + len(second["items"]), 100)

    def test_graph_store_neighbors_and_cursor_continuation(self) -> None:
        graph = self.ports.get("GraphStore")
        assert isinstance(graph, LocalGraphStore)
        for item in range(100):
            ok = _out(
                graph.add_edge(
                    "node-root",
                    f"node-{item:04d}",
                    "related",
                    access=ACCESS,
                    diagnostics=DIAG,
                )
            )
            self.assertTrue(ok["ok"])
        first = _out(graph.neighbors("node-root", access=ACCESS, diagnostics=DIAG))
        self.assertEqual(first["reason_code"], "budget_exceeded")
        self.assertTrue(first["next_cursor"])
        second = _out(
            graph.neighbors(
                "node-root",
                cursor=first["next_cursor"],
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(len(first["items"]) + len(second["items"]), 100)

    def test_port_events_carry_identity_and_reason(self) -> None:
        store = self.ports.get("MemoryStore")
        assert isinstance(store, LocalMemoryStore)
        with self.assertLogs("server", level="INFO") as call_log:
            store.put(_record(0), access=ACCESS, diagnostics=DIAG)
        payload = json.loads(call_log.records[-1].getMessage())
        self.assertEqual(payload["event"], "storage.port.call")
        self.assertEqual(payload["trace_id"], TRACE_ID)
        self.assertEqual(payload["request_id"], "req-core")
        self.assertEqual(payload["reason_code"], "")
        with self.assertLogs("server", level="INFO") as reject_log:
            store.put(
                _record(1, scope=ScopeRef(tenant_id="other", scope_id=FOREIGN_SCOPE)),
                access=ACCESS,
                diagnostics=DIAG,
            )
        rejected = json.loads(reject_log.records[-1].getMessage())
        self.assertEqual(rejected["event"], "storage.port.reject")
        self.assertEqual(rejected["reason_code"], "scope_invalid")
        with self.assertLogs("server", level="INFO") as budget_log:
            store.put(_record(2, content="y" * 40000), access=ACCESS, diagnostics=DIAG)
        exceeded = json.loads(budget_log.records[-1].getMessage())
        self.assertEqual(exceeded["event"], "storage.port.budget_exceeded")
        self.assertEqual(exceeded["reason_code"], "budget_exceeded")
        self.assertEqual(exceeded["trace_id"], TRACE_ID)

    def test_read_paths_do_not_create_port_directories(self) -> None:
        store = self.ports.get("MemoryStore")
        assert isinstance(store, LocalMemoryStore)
        result = _out(store.list(access=ACCESS, diagnostics=DIAG))
        self.assertEqual(result["items"], [])
        self.assertEqual(result["total"], 0)
        self.assertFalse((self.root / "_ports").exists())

    def test_local_tenant_multi_scope_isolation_matrix(self) -> None:
        """Production local tenant: bound_scope_id == '' and shared notes_dir."""
        scope_a = tenant_public_scope_id("local")
        scope_b = personal_scope_id("local", "u2")
        ctx_a = _context(str(self.root), tenant_id="local", scope_id=scope_a)
        ctx_b = _context(str(self.root), tenant_id="local", scope_id=scope_b)
        access_a = _access("local", scope_a)
        access_b = _access("local", scope_b)
        with patch(
            "agent_gateway.services.storage.local_ports.bound_scope_id",
            return_value="",
        ):
            ports_a = create_local_storage(ctx_a)
            ports_b = create_local_storage(ctx_b)
            mem_a = ports_a.get("MemoryStore")
            mem_b = ports_b.get("MemoryStore")
            vec_a = ports_a.get("VectorIndex")
            vec_b = ports_b.get("VectorIndex")
            graph_a = ports_a.get("GraphStore")
            graph_b = ports_b.get("GraphStore")
            assert isinstance(mem_a, LocalMemoryStore)
            assert isinstance(mem_b, LocalMemoryStore)
            assert isinstance(vec_a, LocalVectorIndex)
            assert isinstance(vec_b, LocalVectorIndex)
            assert isinstance(graph_a, LocalGraphStore)
            assert isinstance(graph_b, LocalGraphStore)

            self.assertNotEqual(
                mem_a._dir(create=False).name, mem_b._dir(create=False).name
            )
            rec_a = _record(1, scope=ScopeRef("local", scope_a), content="scope-a")
            rec_b = _record(1, scope=ScopeRef("local", scope_b), content="scope-b")
            self.assertTrue(
                _out(mem_a.put(rec_a, access=access_a, diagnostics=DIAG))["ok"]
            )
            self.assertTrue(
                _out(mem_b.put(rec_b, access=access_b, diagnostics=DIAG))["ok"]
            )
            self.assertEqual(
                _out(mem_a.get("rec-0001", access=access_b, diagnostics=DIAG))[
                    "reason_code"
                ],
                "scope_invalid",
            )
            self.assertEqual(
                _out(mem_a.get("rec-0001", access=access_a, diagnostics=DIAG))[
                    "record"
                ]["content"],
                "scope-a",
            )
            self.assertEqual(
                _out(mem_b.get("rec-0001", access=access_b, diagnostics=DIAG))[
                    "record"
                ]["content"],
                "scope-b",
            )
            self.assertEqual(
                _out(mem_a.put(rec_b, access=access_a, diagnostics=DIAG))[
                    "reason_code"
                ],
                "scope_invalid",
            )
            self.assertEqual(
                len(_out(mem_a.list(access=access_a, diagnostics=DIAG))["items"]), 1
            )
            self.assertEqual(
                len(_out(mem_b.list(access=access_b, diagnostics=DIAG))["items"]), 1
            )

            self.assertTrue(
                _out(vec_a.upsert("v1", (1.0, 0.0), access=access_a, diagnostics=DIAG))[
                    "ok"
                ]
            )
            self.assertTrue(
                _out(vec_b.upsert("v1", (0.0, 1.0), access=access_b, diagnostics=DIAG))[
                    "ok"
                ]
            )
            self.assertEqual(
                _out(vec_a.query((1.0, 0.0), access=access_b, diagnostics=DIAG))[
                    "reason_code"
                ],
                "scope_invalid",
            )
            self.assertEqual(
                len(
                    _out(vec_a.query((1.0, 0.0), access=access_a, diagnostics=DIAG))[
                        "items"
                    ]
                ),
                1,
            )
            self.assertEqual(
                len(
                    _out(vec_b.query((0.0, 1.0), access=access_b, diagnostics=DIAG))[
                        "items"
                    ]
                ),
                1,
            )
            self.assertTrue(
                _out(
                    graph_a.add_edge(
                        "n1", "a", "rel", access=access_a, diagnostics=DIAG
                    )
                )["ok"]
            )
            self.assertTrue(
                _out(
                    graph_b.add_edge(
                        "n1", "b", "rel", access=access_b, diagnostics=DIAG
                    )
                )["ok"]
            )
            self.assertEqual(
                _out(graph_a.neighbors("n1", access=access_b, diagnostics=DIAG))[
                    "reason_code"
                ],
                "scope_invalid",
            )
            self.assertEqual(
                _out(graph_a.neighbors("n1", access=access_a, diagnostics=DIAG))[
                    "items"
                ][0]["neighbor"],
                "a",
            )
            self.assertEqual(
                _out(graph_b.neighbors("n1", access=access_b, diagnostics=DIAG))[
                    "items"
                ][0]["neighbor"],
                "b",
            )

    def test_cursor_port_oversize_limit_and_timeout_semantics(self) -> None:
        store = self.ports.get("MemoryStore")
        assert isinstance(store, LocalMemoryStore)
        oversize = _out(
            store.put(_record(1, content="x" * 40000), access=ACCESS, diagnostics=DIAG)
        )
        self.assertEqual(oversize["reason_code"], "budget_exceeded")
        self.assertNotIn("truncated", oversize)
        self.assertNotIn("next_cursor", oversize)
        too_many = _out(store.list(limit=999, access=ACCESS, diagnostics=DIAG))
        self.assertEqual(too_many["reason_code"], "budget_exceeded")
        self.assertEqual(too_many["clamped_to"], 256)
        clock = [0.0]

        def slow_clock() -> float:
            clock[0] += 50.0
            return clock[0]

        with patch(
            "agent_gateway.services.storage.local_ports.time.monotonic",
            side_effect=slow_clock,
        ):
            timed = _out(store.list(access=ACCESS, diagnostics=DIAG))
        self.assertEqual(timed["reason_code"], "budget_exceeded")

    def test_memory_store_cas_version_and_idempotent_retry(self) -> None:
        store = self.ports.get("MemoryStore")
        assert isinstance(store, LocalMemoryStore)
        record = _record(1, content="v1")
        first = _out(
            store.put(record, access=ACCESS, diagnostics=DIAG, expected_version=0)
        )
        self.assertTrue(first["ok"])
        self.assertFalse(first["duplicate"])
        retry = _out(store.put(record, access=ACCESS, diagnostics=DIAG))
        self.assertTrue(retry["ok"])
        self.assertTrue(retry["duplicate"])
        stale = _out(
            store.put(record, access=ACCESS, diagnostics=DIAG, expected_version=7)
        )
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["reason_code"], "version_conflict")
        matching = _out(
            store.put(record, access=ACCESS, diagnostics=DIAG, expected_version=1)
        )
        self.assertTrue(matching["ok"])
        self.assertTrue(matching["duplicate"])
        conflict = _out(
            store.put(
                _record(1, content="v2"),
                access=ACCESS,
                diagnostics=DIAG,
                expected_version=9,
            )
        )
        self.assertEqual(conflict["reason_code"], "version_conflict")
        updated = replace(_record(1, content="v3"), version=2)
        applied = _out(
            store.put(updated, access=ACCESS, diagnostics=DIAG, expected_version=1)
        )
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["duplicate"])
        self.assertEqual(
            _out(store.get("rec-0001", access=ACCESS, diagnostics=DIAG))["record"][
                "version"
            ],
            2,
        )


if __name__ == "__main__":
    unittest.main()
