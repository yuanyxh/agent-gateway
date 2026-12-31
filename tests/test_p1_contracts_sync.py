"""P1 port completeness, isolation matrix, AST guard and contract/doc sync."""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from agent_gateway.cli import contracts
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    MemoryRecord,
    WikiPage,
)
from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.log_utils import _IdentityFormatter
from agent_gateway.core.observability import validate_event
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
)
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.core.types import JsonValue
from agent_gateway.core.storage_ports import (
    PORT_CAPABILITIES,
    PORT_OBSERVABILITY_EVENTS,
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
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.local_ports import register_local_ports

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "agent_gateway"
UTILITY_GATEWAY = ROOT.parent / "utility" / "Sources" / "Gateway"
TRACE_ID = "rt_20261231_180200_a1b2c3"
DIAG = Diagnostics(trace_id=TRACE_ID, request_id="req-sync")

PORT_PROTOCOLS = {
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

TARGET_SERVICE_FILES = (
    "services/memory/service.py",
    "services/memory/hot.py",
    "services/memory/runtime.py",
    "services/memory/write_sync.py",
    "services/scheduler/worker.py",
    "services/quality/service.py",
)
DIRECT_BACKEND_CALLS = {
    "sqlite3.connect",
    "QdrantClient(",
    "Memory.from_config",
    "TextEmbedding(",
    "SparseTextEmbedding(",
    "os.walk",
    "get_qdrant(",
    "SyncStore(",
    "LeaseStore(",
    "QualityStore(",
    "readonly_queue_stats(",
    "sync_store(",
}
# 检查点 C 目标：目标服务直连后端调用为 0（含真实主路径调用模式）。
CHECKPOINT_C_DIRECT_BACKEND_TARGET: dict[str, dict[str, int]] = {
    relpath: {} for relpath in TARGET_SERVICE_FILES
}


def _context(root: str, *, tenant_id: str, scope_id: str = "") -> TenantContext:
    ctx = TenantContext(tenant_id=tenant_id, user_id="u1", root=root)
    object.__setattr__(ctx, "scope_id", scope_id)
    return ctx


def _out(result: dict[str, JsonValue]) -> dict[str, Any]:
    return cast(dict[str, Any], result)


def _access(tenant_id: str, scope_id: str) -> AccessPolicy:
    scope = scope_id or tenant_public_scope_id(tenant_id)
    principal = Principal(
        tenant_id=tenant_id,
        user_id="u1",
        readable_scope_ids=(scope,),
        agent_id="agent-1",
    )
    return AccessPolicy(
        principal=principal,
        scope_filter=ScopeFilter(tenant_id=tenant_id, readable_scope_ids=(scope,)),
        mode="personal",
        diagnostics=DIAG,
    )


def _direct_backend_call_key(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return f"{func.id}("
    if isinstance(func, ast.Attribute):
        if func.attr in {"get_qdrant", "sync_store"}:
            return f"{func.attr}("
        if func.attr in {
            "QdrantClient",
            "TextEmbedding",
            "SparseTextEmbedding",
            "SyncStore",
            "LeaseStore",
            "QualityStore",
        }:
            return f"{func.attr}("
        return ast.unparse(func)
    return ""


def _direct_backend_call_counts(path: Path) -> dict[str, int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        key = _direct_backend_call_key(node.func)
        if key in DIRECT_BACKEND_CALLS:
            counts[key] = counts.get(key, 0) + 1
    return counts


def _swallowed_probe_handlers(tree: ast.AST) -> list[ast.Try]:
    """Detect try bodies that call storage ports but swallow all exceptions with pass."""
    found: list[ast.Try] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        if not node.handlers or not all(
            len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass)
            for handler in node.handlers
        ):
            continue
        body_tree = ast.Module(body=node.body, type_ignores=[])
        port_names: set[str] = set()
        for sub in ast.walk(body_tree):
            if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Call):
                callee = ast.dump(sub.value.func)
                if "port" in callee.lower() or "create_local_storage" in callee:
                    for target in sub.targets:
                        if isinstance(target, ast.Name):
                            port_names.add(target.id)
        for sub in ast.walk(body_tree):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                receiver = ast.dump(sub.func.value)
                if (
                    "port" in receiver.lower()
                    or "create_local_storage" in receiver
                    or any(f"id='{name}'" in receiver for name in port_names)
                ):
                    found.append(node)
                    break
    return found


class P1ContractsSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        register_local_ports()
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_all_thirteen_ports_are_registered_and_conform(self) -> None:
        context = _context(str(self.base / "local"), tenant_id="local")
        ports = create_local_storage(context)
        self.assertEqual(set(ports), set(PORT_CAPABILITIES))
        self.assertEqual(set(ports), set(PORT_PROTOCOLS))
        for name, protocol in PORT_PROTOCOLS.items():
            instance = ports.get(name)
            self.assertIsNotNone(instance, name)
            self.assertIsInstance(instance, protocol, name)

    def test_domain_service_direct_backend_inventory_and_probe_removal(self) -> None:
        """Checkpoint C: zero direct backend calls in target services and no probes."""
        inventory = {
            relpath: _direct_backend_call_counts(SRC / relpath)
            for relpath in TARGET_SERVICE_FILES
        }
        for relpath in TARGET_SERVICE_FILES:
            tree = ast.parse((SRC / relpath).read_text(encoding="utf-8"))
            self.assertEqual(
                _swallowed_probe_handlers(tree),
                [],
                f"{relpath} still has a swallowed port probe",
            )
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom):
                    continue
                module = node.module or ""
                self.assertNotEqual(module, "agent_gateway.services.memory.store")
                if module == "agent_gateway.services.memory":
                    self.assertNotIn("store", [alias.name for alias in node.names])
        self.assertEqual(inventory, CHECKPOINT_C_DIRECT_BACKEND_TARGET)
        service_source = (SRC / "services/memory/service.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("_local_port", service_source)
        self.assertIn("create_local_storage", service_source)
        local_ports_path = SRC / "services" / "storage" / "local_ports.py"
        tree = ast.parse(local_ports_path.read_text(encoding="utf-8"))
        imports = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        ]
        imports += [
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        ]
        for forbidden in ("sqlite3", "qdrant_client", "mem0", "fastembed"):
            self.assertNotIn(forbidden, imports)
        for relpath in TARGET_SERVICE_FILES:
            source = (SRC / relpath).read_text(encoding="utf-8")
            self.assertIn("create_local_storage(", source)

    def test_port_events_validate_against_contract(self) -> None:
        context = _context(str(self.base / "local"), tenant_id="local")
        ports = create_local_storage(context)
        embedder = ports.get("Embedder")
        assert isinstance(embedder, Embedder)
        with (
            bind_tenant_context(context),
            self.assertLogs("server", level="INFO") as logs,
        ):
            embedder.embed(("sample",), access=_access("local", ""), diagnostics=DIAG)
        formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
        payload = json.loads(formatter.format(logs.records[-1]))
        self.assertEqual(payload["event"], "storage.port.call")
        for identity in IDENTITY_FIELDS:
            self.assertIn(identity, payload)
        self.assertEqual(validate_event("server", "storage.port.call", payload), [])
        self.assertEqual(
            set(PORT_OBSERVABILITY_EVENTS),
            {
                "storage.port.call",
                "storage.port.reject",
                "storage.port.budget_exceeded",
            },
        )

    def test_dual_tenant_dual_scope_isolation_matrix(self) -> None:
        scope_a1 = tenant_public_scope_id("acme")
        scope_a2 = personal_scope_id("acme", "u1")
        scope_b1 = tenant_public_scope_id("globex")
        contexts = [
            _context(str(self.base / "acme"), tenant_id="acme", scope_id=scope_a1),
            _context(str(self.base / "acme"), tenant_id="acme", scope_id=scope_a2),
            _context(str(self.base / "globex"), tenant_id="globex", scope_id=scope_b1),
        ]
        access_map = [
            _access("acme", scope_a1),
            _access("acme", scope_a2),
            _access("globex", scope_b1),
        ]
        with (
            patch(
                "agent_gateway.services.storage.local_ports.notes_dir",
                side_effect=lambda ctx: str(Path(ctx.root) / "notes" / ctx.scope_id),
            ),
            patch(
                "agent_gateway.services.storage.local_ports.bound_scope_id",
                side_effect=lambda ctx: getattr(ctx, "scope_id", ""),
            ),
            patch(
                "agent_gateway.services.storage.wiki.notes_dir",
                side_effect=lambda ctx: str(Path(ctx.root) / "notes" / ctx.scope_id),
            ),
        ):
            stores = []
            for ctx, access in zip(contexts, access_map, strict=True):
                scope_id = str(getattr(ctx, "scope_id", ""))
                ports = create_local_storage(ctx)
                memory = ports.get("MemoryStore")
                assert isinstance(memory, MemoryStore)
                result = memory.put(
                    MemoryRecord(
                        id="shared-id",
                        scope=ScopeRef(tenant_id=ctx.tenant_id, scope_id=scope_id),
                        kind="fact",
                        layer="hot",
                        status="active",
                        version=1,
                        content=f"content for {ctx.tenant_id}:{scope_id}",
                        provenance="synthetic",
                        evidence=(),
                        importance=5,
                        dimensions={},
                        diagnostics=DIAG,
                    ),
                    access=access,
                    diagnostics=DIAG,
                )
                self.assertTrue(result["ok"])
                stores.append((ctx, access, memory))
                doc = LocalDocumentStore(ctx)
                page = WikiPage(
                    id="page-shared",
                    path="sources/shared.md",
                    title=f"Title {ctx.tenant_id}",
                    scope=ScopeRef(tenant_id=ctx.tenant_id, scope_id=scope_id),
                    owner="u1",
                    acl=(ctx.tenant_id,),
                    version=1,
                    content_hash="",
                    claims=(
                        Claim(
                            id="claim-1",
                            claim=f"Claim {ctx.tenant_id}",
                            confidence=0.9,
                            source="sources/shared.md",
                            updated="2026-12-31T00:00:00.000Z",
                            status=ClaimStatus.ACTIVE,
                            evidence=(
                                Evidence(
                                    id="ev-1",
                                    excerpt="excerpt",
                                    source_ref="sources/shared.md",
                                    status="active",
                                    diagnostics=DIAG,
                                ),
                            ),
                            diagnostics=DIAG,
                        ),
                    ),
                    status="active",
                    diagnostics=DIAG,
                )
                self.assertTrue(doc.put(page, access=access, diagnostics=DIAG).ok)
            for ctx, access, memory in stores:
                scope_id = str(getattr(ctx, "scope_id", ""))
                other = access_map[0] if ctx is not contexts[0] else access_map[2]
                blocked = _out(memory.get("shared-id", access=other, diagnostics=DIAG))
                self.assertEqual(blocked["reason_code"], "scope_invalid")
                self.assertEqual(blocked["trace_id"], TRACE_ID)
                own = _out(memory.get("shared-id", access=access, diagnostics=DIAG))
                self.assertIn(
                    f"content for {ctx.tenant_id}:{scope_id}",
                    own["record"]["content"],
                )
            roots = [
                Path(ctx.root) / "notes" / str(getattr(ctx, "scope_id", "")) / "wiki"
                for ctx in contexts
            ]
            self.assertEqual(len({str(root) for root in roots}), 3)
            self.assertEqual(
                len({str(getattr(ctx, "scope_id", "")) for ctx in contexts}), 3
            )
            for root in roots:
                files = list(root.rglob("*.md"))
                self.assertEqual(len(files), 1)
                self.assertIn("Title", files[0].read_text(encoding="utf-8"))

    def test_gateway_and_utility_contracts_are_byte_identical(self) -> None:
        self.assertEqual(contracts.check_contracts(), [])
        for _, filename in contracts.CONTRACT_FILES:
            gateway = (ROOT / "contracts" / filename).read_bytes()
            utility = UTILITY_GATEWAY / filename
            self.assertTrue(utility.exists(), filename)
            self.assertEqual(gateway, utility.read_bytes(), filename)

    def test_bilingual_docs_describe_p1_ports_without_internal_fields(self) -> None:
        zh = (ROOT / "docs" / "zh" / "architecture.md").read_text(encoding="utf-8")
        en = (ROOT / "docs" / "en" / "architecture.md").read_text(encoding="utf-8")
        zh_contracts = (ROOT / "docs" / "zh" / "contracts.md").read_text(
            encoding="utf-8"
        )
        en_contracts = (ROOT / "docs" / "en" / "contracts.md").read_text(
            encoding="utf-8"
        )
        for text in (zh, en, zh_contracts, en_contracts):
            self.assertIn("13", text)
            self.assertIn("wiki", text)
            self.assertNotIn("Extracts", text)


if __name__ == "__main__":
    unittest.main()
