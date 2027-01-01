"""Regressions for P1 follow-up contract consistency gaps."""

from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    WikiPage,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.storage_ports import DocumentStore
from agent_gateway.core.platform import file_lock
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.storage.backend_ports import BackendVectorIndex
from agent_gateway.services.storage.document import (
    DOCUMENT_STORE_LOCK,
    LocalDocumentStore,
)

TRACE_ID = "rt_20261231_210500_a1b2c3"
DIAG = Diagnostics(
    trace_id=TRACE_ID, request_id="req-followup", reason_code="", negotiation=()
)
SCOPE = tenant_public_scope_id("local")
ACCESS = AccessPolicy(
    principal=Principal(tenant_id="local", user_id="u1", readable_scope_ids=(SCOPE,)),
    scope_filter=ScopeFilter(tenant_id="local", readable_scope_ids=(SCOPE,)),
    mode="personal",
    diagnostics=DIAG,
)


def _page(version: int = 1) -> WikiPage:
    evidence = Evidence(
        id="ev-1",
        excerpt="source excerpt",
        source_ref="sources/example.md",
        status="active",
        diagnostics=DIAG,
    )
    claim = Claim(
        id="claim-1",
        claim="Example claim",
        confidence=0.9,
        source="sources/example.md",
        updated="2026-12-31T00:00:00Z",
        status=ClaimStatus.ACTIVE,
        evidence=(evidence,),
        diagnostics=DIAG,
    )
    return WikiPage(
        id="page-1",
        path="sources/example.md",
        title="Example",
        scope=ScopeRef(tenant_id="local", scope_id=SCOPE),
        owner="owner-1",
        acl=("local",),
        version=version,
        content_hash="",
        claims=(claim,),
        status="active",
        diagnostics=DIAG,
    )


class P1FollowupFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "wiki" / "sources").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_document_store_cas_version_conflict_and_success(self) -> None:
        self.assertIn(
            "expected_version", inspect.signature(DocumentStore.put).parameters
        )
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir", return_value=str(self.root)
        ):
            store = LocalDocumentStore()
            first = store.put(
                _page(), access=ACCESS, diagnostics=DIAG, expected_version=0
            )
            self.assertTrue(first.ok)
            with self.assertLogs("server", level="INFO") as logs:
                conflict = store.put(
                    replace(_page(2), title="Second"),
                    access=ACCESS,
                    diagnostics=DIAG,
                    expected_version=0,
                )
            reject = json.loads(logs.records[-1].getMessage())
            self.assertEqual(reject["event"], "storage.port.reject")
            self.assertEqual(reject["reason_code"], "version_conflict")
            self.assertFalse(conflict.ok)
            self.assertEqual(conflict.reason_code, "version_conflict")
            self.assertEqual(conflict.trace_id, TRACE_ID)
            self.assertEqual(
                store.get("page-1", access=ACCESS, diagnostics=DIAG).version, 1
            )
            updated = store.put(
                replace(_page(2), title="Second"),
                access=ACCESS,
                diagnostics=DIAG,
                expected_version=1,
            )
            self.assertTrue(updated.ok)
            self.assertEqual(
                store.get("page-1", access=ACCESS, diagnostics=DIAG).version, 2
            )

    def test_document_get_ignores_md_directories(self) -> None:
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir", return_value=str(self.root)
        ):
            store = LocalDocumentStore()
            (self.root / "wiki" / "sources" / "Fake.md").mkdir()
            with self.assertRaises(KeyError):
                store.get("missing", access=ACCESS, diagnostics=DIAG)

    def test_backend_delegate_propagates_diagnostics(self) -> None:
        ctx = TenantContext(tenant_id="local", user_id="u1", root=str(self.root))
        port = BackendVectorIndex(ctx)
        provider = SimpleNamespace(get_qdrant=lambda: "fake-client")
        with self.assertLogs("server", level="INFO") as logs:
            client = port.backend_client(provider, diagnostics=DIAG)
        self.assertEqual(client, "fake-client")
        payload = json.loads(logs.records[-1].getMessage())
        self.assertEqual(payload["event"], "storage.port.call")
        self.assertEqual(payload["trace_id"], TRACE_ID)
        self.assertEqual(payload["request_id"], "req-followup")

    def test_document_put_lock_busy_fails_closed(self) -> None:
        budget = SimpleNamespace(
            trace_id=TRACE_ID,
            request_id="req-followup",
            max_item_chars=131072,
            max_batch_size=128,
            timeout_seconds=0.2,
        )
        with (
            patch(
                "agent_gateway.services.storage.wiki.notes_dir",
                return_value=str(self.root),
            ),
            patch(
                "agent_gateway.services.storage.document.calibrated_budget",
                return_value=budget,
            ),
        ):
            store = LocalDocumentStore()
            lock_path = self.root / "wiki" / DOCUMENT_STORE_LOCK
            with file_lock(lock_path, timeout=1):
                with self.assertLogs("server", level="INFO") as logs:
                    result = store.put(_page(), access=ACCESS, diagnostics=DIAG)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason_code, "lock_busy")
        self.assertEqual(result.trace_id, TRACE_ID)
        payload = json.loads(logs.records[-1].getMessage())
        self.assertEqual(payload["event"], "storage.port.reject")
        self.assertEqual(payload["reason_code"], "lock_busy")

    def test_document_put_uses_single_store_lock(self) -> None:
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir",
            return_value=str(self.root),
        ):
            store = LocalDocumentStore()
            result = store.put(_page(), access=ACCESS, diagnostics=DIAG)
        self.assertTrue(result.ok)
        self.assertEqual(list((self.root / "wiki").rglob("*.md.lock")), [])
        self.assertTrue((self.root / "wiki" / DOCUMENT_STORE_LOCK).is_file())

    def test_memory_store_module_proxy_propagates_diagnostics(self) -> None:
        from agent_gateway.services.storage.backend_ports import memory_store_port

        with patch(
            "agent_gateway.services.memory.store.get_node", return_value=None
        ) as get_node:
            with self.assertLogs("server", level="INFO") as logs:
                self.assertIsNone(
                    memory_store_port.get_node("missing", diagnostics=DIAG)
                )
        get_node.assert_called_once_with("missing")
        payload = json.loads(logs.records[-1].getMessage())
        self.assertEqual(payload["event"], "storage.port.call")
        self.assertEqual(payload["trace_id"], TRACE_ID)
        self.assertEqual(payload["request_id"], "req-followup")


if __name__ == "__main__":
    unittest.main()
