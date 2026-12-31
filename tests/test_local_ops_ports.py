"""Local operational and model-side port regressions (T7 and T8)."""

from __future__ import annotations

import base64
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from agent_gateway.core.memory_domain import AccessPolicy, Diagnostics
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    personal_scope_id,
    tenant_public_scope_id,
)
from agent_gateway.core.storage_ports import (
    BlobStore,
    Embedder,
    Outbox,
    Policy,
    ProjectGraphStore,
    QualityStore,
    Reranker,
    SchedulerLease,
    UsageStore,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.local_ports import (
    LocalBlobStore,
    LocalEmbedder,
    LocalOutbox,
    LocalPolicy,
    LocalProjectGraphStore,
    LocalQualityStore,
    LocalReranker,
    LocalSchedulerLease,
    LocalUsageStore,
    register_local_ports,
)

TRACE_ID = "rt_20261231_180100_a1b2c3"
DIAG = Diagnostics(trace_id=TRACE_ID, request_id="req-ops")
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


class LocalOpsPortsTests(unittest.TestCase):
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

    def test_ports_satisfy_protocols(self) -> None:
        expected = {
            "Outbox": Outbox,
            "SchedulerLease": SchedulerLease,
            "UsageStore": UsageStore,
            "QualityStore": QualityStore,
            "ProjectGraphStore": ProjectGraphStore,
            "Embedder": Embedder,
            "Reranker": Reranker,
            "Policy": Policy,
            "BlobStore": BlobStore,
        }
        for name, protocol in expected.items():
            self.assertIsInstance(self.ports.get(name), protocol)

    def test_outbox_idempotency_and_cursor(self) -> None:
        outbox = self.ports.get("Outbox")
        assert isinstance(outbox, LocalOutbox)
        for index in range(100):
            event: dict[str, JsonValue] = {
                "idempotency_key": f"key-{index}",
                "payload": {"seq": index},
                "scope": {"tenant_id": "local", "scope_id": SCOPE},
            }
            first = _out(outbox.append(event, access=ACCESS, diagnostics=DIAG))
            self.assertTrue(first["ok"])
            self.assertFalse(first["duplicate"])
            retry = _out(outbox.append(event, access=ACCESS, diagnostics=DIAG))
            self.assertTrue(retry["duplicate"])
        first_page = _out(outbox.list(access=ACCESS, diagnostics=DIAG))
        self.assertEqual(first_page["reason_code"], "budget_exceeded")
        self.assertEqual(len(first_page["items"]), 64)
        self.assertTrue(first_page["next_cursor"])
        second_page = _out(
            outbox.list(
                cursor=first_page["next_cursor"], access=ACCESS, diagnostics=DIAG
            )
        )
        self.assertEqual(len(first_page["items"]) + len(second_page["items"]), 100)
        denied = _out(
            outbox.append(
                {
                    "idempotency_key": "foreign",
                    "scope": {"tenant_id": "other", "scope_id": FOREIGN_SCOPE},
                },
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(denied["reason_code"], "scope_invalid")
        self.assertEqual(denied["trace_id"], TRACE_ID)

    def test_lease_acquire_heartbeat_and_expiry(self) -> None:
        lease = self.ports.get("SchedulerLease")
        assert isinstance(lease, LocalSchedulerLease)
        first = _out(
            lease.acquire(
                "job-1", access=ACCESS, diagnostics=DIAG, owner="owner-a", ttl_s=10.0
            )
        )
        self.assertTrue(first["ok"])
        self.assertEqual(first["owner"], "owner-a")
        blocked = _out(
            lease.acquire(
                "job-1", access=ACCESS, diagnostics=DIAG, owner="owner-b", ttl_s=10.0
            )
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason_code"], "lease_held")
        heartbeat = _out(
            lease.heartbeat(
                "job-1", access=ACCESS, diagnostics=DIAG, owner="owner-a", ttl_s=10.0
            )
        )
        self.assertTrue(heartbeat["ok"])
        with patch(
            "agent_gateway.services.storage.local_ports.time.time",
            return_value=time.time() + 120.0,
        ):
            current = _out(
                lease.acquire(
                    "job-1",
                    access=ACCESS,
                    diagnostics=DIAG,
                    owner="owner-b",
                    ttl_s=10.0,
                )
            )
        self.assertTrue(current["ok"])
        self.assertEqual(current["owner"], "owner-b")

    def test_usage_quality_and_project_graph_cursor_reconcile(self) -> None:
        usage = self.ports.get("UsageStore")
        quality = self.ports.get("QualityStore")
        graph = self.ports.get("ProjectGraphStore")
        assert isinstance(usage, LocalUsageStore)
        assert isinstance(quality, LocalQualityStore)
        assert isinstance(graph, LocalProjectGraphStore)
        for index in range(100):
            self.assertTrue(
                _out(
                    usage.record(
                        {
                            "seq": index,
                            "scope": {"tenant_id": "local", "scope_id": SCOPE},
                        },
                        access=ACCESS,
                        diagnostics=DIAG,
                    )
                )["ok"]
            )
            self.assertTrue(
                _out(
                    quality.record(
                        {
                            "seq": index,
                            "scope": {"tenant_id": "local", "scope_id": SCOPE},
                        },
                        access=ACCESS,
                        diagnostics=DIAG,
                    )
                )["ok"]
            )
            self.assertTrue(
                _out(
                    graph.upsert(
                        f"symbol-{index:04d}",
                        {"symbol": f"symbol-{index:04d}", "kind": "function"},
                        access=ACCESS,
                        diagnostics=DIAG,
                    )
                )["ok"]
            )
        for store in (usage, quality):
            first = _out(store.list(access=ACCESS, diagnostics=DIAG))
            self.assertEqual(first["reason_code"], "budget_exceeded")
            second = _out(
                store.list(cursor=first["next_cursor"], access=ACCESS, diagnostics=DIAG)
            )
            self.assertEqual(len(first["items"]) + len(second["items"]), 100)
        first = _out(graph.query("symbol", access=ACCESS, diagnostics=DIAG))
        self.assertEqual(first["reason_code"], "budget_exceeded")
        second = _out(
            graph.query(
                "symbol", cursor=first["next_cursor"], access=ACCESS, diagnostics=DIAG
            )
        )
        self.assertEqual(len(first["items"]) + len(second["items"]), 100)

    def test_model_side_ports_embed_rank_decide_and_blob(self) -> None:
        embedder = self.ports.get("Embedder")
        reranker = self.ports.get("Reranker")
        policy = self.ports.get("Policy")
        blob = self.ports.get("BlobStore")
        assert isinstance(embedder, LocalEmbedder)
        assert isinstance(reranker, LocalReranker)
        assert isinstance(policy, LocalPolicy)
        assert isinstance(blob, LocalBlobStore)
        vectors = _out(
            embedder.embed(
                ("alpha beta", "beta gamma"), access=ACCESS, diagnostics=DIAG
            )
        )
        self.assertTrue(vectors["ok"])
        self.assertEqual(len(vectors["vectors"]), 2)
        rejected = _out(
            embedder.embed(
                tuple("x" for _ in range(65)), access=ACCESS, diagnostics=DIAG
            )
        )
        self.assertEqual(rejected["reason_code"], "budget_exceeded")
        self.assertNotIn("next_cursor", rejected)
        ranked = _out(
            reranker.rank(
                (("q", "alpha beta"), ("q", "gamma delta")),
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertTrue(ranked["ok"])
        self.assertEqual(len(ranked["items"]), 2)
        allowed = _out(
            policy.decide(
                {"action": "read", "scope": {"tenant_id": "local", "scope_id": SCOPE}},
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(allowed["decision"], "allow")
        denied = _out(
            policy.decide(
                {
                    "action": "read",
                    "scope": {"tenant_id": "other", "scope_id": FOREIGN_SCOPE},
                },
                access=ACCESS,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(denied["reason_code"], "scope_invalid")
        self.assertEqual(denied["trace_id"], TRACE_ID)
        stored = _out(blob.put(b"payload-bytes", access=ACCESS, diagnostics=DIAG))
        self.assertTrue(stored["ok"])
        loaded = _out(blob.get(str(stored["digest"]), access=ACCESS, diagnostics=DIAG))
        self.assertEqual(loaded["encoding"], "base64")
        self.assertEqual(base64.b64decode(loaded["blob"]), b"payload-bytes")
        oversize = _out(blob.put(b"z" * 40000, access=ACCESS, diagnostics=DIAG))
        self.assertEqual(oversize["reason_code"], "budget_exceeded")

    def test_cross_scope_request_is_rejected_for_scope_bound_ports(self) -> None:
        foreign_scope = personal_scope_id("local", "u2")
        foreign_access = AccessPolicy(
            principal=Principal(
                tenant_id="local", user_id="u2", readable_scope_ids=(foreign_scope,)
            ),
            scope_filter=ScopeFilter(
                tenant_id="local", readable_scope_ids=(foreign_scope,)
            ),
            mode="personal",
            diagnostics=DIAG,
        )
        outbox = self.ports.get("Outbox")
        assert isinstance(outbox, LocalOutbox)
        result = _out(
            outbox.append(
                {
                    "idempotency_key": "k",
                    "scope": {"tenant_id": "local", "scope_id": SCOPE},
                },
                access=foreign_access,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(result["reason_code"], "scope_invalid")
        self.assertEqual(result["trace_id"], TRACE_ID)

    def test_local_dual_scope_outbox_lease_and_blob_isolation(self) -> None:
        scope_b = personal_scope_id("local", "u2")
        ctx_b = _context(str(self.root), tenant_id="local", scope_id=scope_b)
        access_b = AccessPolicy(
            principal=Principal(
                tenant_id="local", user_id="u2", readable_scope_ids=(scope_b,)
            ),
            scope_filter=ScopeFilter(tenant_id="local", readable_scope_ids=(scope_b,)),
            mode="personal",
            diagnostics=DIAG,
        )
        with patch(
            "agent_gateway.services.storage.local_ports.bound_scope_id",
            return_value="",
        ):
            ports_a = create_local_storage(self.context)
            ports_b = create_local_storage(ctx_b)
            outbox_a = ports_a.get("Outbox")
            outbox_b = ports_b.get("Outbox")
            lease_a = ports_a.get("SchedulerLease")
            lease_b = ports_b.get("SchedulerLease")
            blob_a = ports_a.get("BlobStore")
            blob_b = ports_b.get("BlobStore")
            assert isinstance(outbox_a, LocalOutbox)
            assert isinstance(outbox_b, LocalOutbox)
            assert isinstance(lease_a, LocalSchedulerLease)
            assert isinstance(lease_b, LocalSchedulerLease)
            assert isinstance(blob_a, LocalBlobStore)
            assert isinstance(blob_b, LocalBlobStore)
            self.assertNotEqual(
                outbox_a._dir(create=False).name, outbox_b._dir(create=False).name
            )
            event: dict[str, JsonValue] = {
                "idempotency_key": "shared-key",
                "scope": {"tenant_id": "local", "scope_id": SCOPE},
            }
            first_a = _out(outbox_a.append(event, access=ACCESS, diagnostics=DIAG))
            first_b = _out(
                outbox_b.append(
                    {
                        "idempotency_key": "shared-key",
                        "scope": {"tenant_id": "local", "scope_id": scope_b},
                    },
                    access=access_b,
                    diagnostics=DIAG,
                )
            )
            self.assertFalse(first_a["duplicate"])
            self.assertFalse(first_b["duplicate"])
            self.assertEqual(
                len(_out(outbox_a.list(access=ACCESS, diagnostics=DIAG))["items"]), 1
            )
            self.assertEqual(
                len(_out(outbox_b.list(access=access_b, diagnostics=DIAG))["items"]), 1
            )
            self.assertTrue(
                _out(
                    lease_a.acquire(
                        "job-1", access=ACCESS, diagnostics=DIAG, owner="owner-a"
                    )
                )["ok"]
            )
            self.assertTrue(
                _out(
                    lease_b.acquire(
                        "job-1", access=access_b, diagnostics=DIAG, owner="owner-b"
                    )
                )["ok"]
            )
            self.assertTrue(
                _out(
                    lease_a.release(
                        "job-1", access=ACCESS, diagnostics=DIAG, owner="owner-a"
                    )
                )["ok"]
            )
            self.assertTrue(
                _out(
                    lease_b.heartbeat(
                        "job-1", access=access_b, diagnostics=DIAG, owner="owner-b"
                    )
                )["ok"]
            )
            stored = _out(
                blob_a.put(bytes(range(256)), access=ACCESS, diagnostics=DIAG)
            )
            digest = str(stored["digest"])
            self.assertEqual(
                _out(blob_a.get(digest, access=access_b, diagnostics=DIAG))[
                    "reason_code"
                ],
                "scope_invalid",
            )
            loaded = _out(blob_b.get(digest, access=access_b, diagnostics=DIAG))
            self.assertEqual(loaded["reason_code"], "not_found")
            self.assertEqual(
                base64.b64decode(
                    _out(blob_a.get(digest, access=ACCESS, diagnostics=DIAG))["blob"]
                ),
                bytes(range(256)),
            )

    def test_lease_cas_version_and_corrupt_state_fails_closed(self) -> None:
        lease = self.ports.get("SchedulerLease")
        assert isinstance(lease, LocalSchedulerLease)
        first = _out(
            lease.acquire(
                "job-2", access=ACCESS, diagnostics=DIAG, owner="owner-a", ttl_s=30.0
            )
        )
        self.assertTrue(first["ok"])
        self.assertEqual(first["version"], 1)
        conflict = _out(
            lease.acquire(
                "job-2",
                access=ACCESS,
                diagnostics=DIAG,
                owner="owner-a",
                expected_version=9,
            )
        )
        self.assertEqual(conflict["reason_code"], "version_conflict")
        heartbeat = _out(
            lease.heartbeat("job-2", access=ACCESS, diagnostics=DIAG, owner="owner-a")
        )
        self.assertTrue(heartbeat["ok"])
        self.assertEqual(heartbeat["version"], 2)
        corrupted = lease._dir(create=True) / "leases.json"
        corrupted.write_text("{not json", encoding="utf-8")
        denied = _out(
            lease.acquire("job-3", access=ACCESS, diagnostics=DIAG, owner="owner-a")
        )
        self.assertEqual(denied["reason_code"], "state_corrupt")
        self.assertEqual(corrupted.read_text(encoding="utf-8"), "{not json")

    def test_lease_acquire_is_atomic_under_concurrency(self) -> None:
        lease = self.ports.get("SchedulerLease")
        assert isinstance(lease, LocalSchedulerLease)
        results: list[dict[str, Any]] = []
        barrier = threading.Barrier(4)

        def worker(index: int) -> None:
            barrier.wait()
            results.append(
                _out(
                    lease.acquire(
                        "race",
                        access=ACCESS,
                        diagnostics=DIAG,
                        owner=f"owner-{index}",
                        ttl_s=30.0,
                    )
                )
            )

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [item for item in results if item["ok"]]
        losers = [item for item in results if not item["ok"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 3)
        self.assertTrue(all(item["reason_code"] == "lease_held" for item in losers))


if __name__ == "__main__":
    unittest.main()
