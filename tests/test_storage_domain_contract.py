"""Contract tests for the narrow-waist domain and storage ports."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_gateway.cli.contracts import CONTRACT_FILES, CONTRACT_VERSION  # noqa: E402
from agent_gateway.cli.storage_contract import storage_contract  # noqa: E402
from agent_gateway.core.conventions import (  # noqa: E402
    ERROR_BUDGET_EXCEEDED,
    ERROR_CAPABILITY_UNSUPPORTED,
    ERROR_INVALID_REQUEST,
    ERROR_NAMESPACES,
    ERROR_SCOPE_INVALID,
    TIMESTAMP_PATTERN,
    TRACE_ID_PATTERN,
)
from agent_gateway.core.identity import IDENTITY_FIELDS  # noqa: E402
from agent_gateway.core.memory_domain import (  # noqa: E402
    DOMAIN_CONTRACT_VERSION,
    RECORD_LAYERS,
    RECORD_STATUSES,
    SLEEP_PHASES,
    SLEEP_PROFILES,
    ClaimStatus,
    Diagnostics,
    DomainBoundaryError,
    MemoryRecord,
    domain_schema,
    validate_claim,
    validate_evidence,
    validate_record,
)
from agent_gateway.core.observability import observability_contract, validate_event  # noqa: E402
from agent_gateway.core.storage_ports import (  # noqa: E402
    BUDGET_CALIBRATION_FIELDS,
    PORT_CAPABILITIES,
    PORT_OBSERVABILITY_EVENTS,
    BudgetPolicyError,
    Capability,
    CapabilityUnsupportedError,
    PortBudget,
    PortCapabilities,
)
from agent_gateway.core.types import BoundaryError  # noqa: E402

TRACE_ID = "rt_20261231_140000_abcdef"
CONTRACTS_DIR = ROOT / "contracts"


def _diagnostics(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "trace_id": TRACE_ID,
        "request_id": "req-synthetic-001",
        "reason_code": "",
        "negotiation": ["scope:tenant"],
    }
    data.update(overrides)
    return data


def _record(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": "mem-synthetic-001",
        "scope": {"tenant_id": "local", "scope_id": "personal:demo", "user_id": "demo"},
        "kind": "fact",
        "layer": "hot",
        "status": "active",
        "version": 1,
        "content": "synthetic content",
        "provenance": "unit-test",
        "evidence": [],
        "importance": 5,
        "dimensions": {},
        "diagnostics": _diagnostics(),
    }
    data.update(overrides)
    return data


class DomainContractTest(unittest.TestCase):
    def test_schema_covers_nine_types_and_diagnostics(self) -> None:
        schema = domain_schema()
        self.assertEqual(
            schema["$schema"], "https://json-schema.org/draft/2020-12/schema"
        )
        self.assertEqual(schema["contract_version"], DOMAIN_CONTRACT_VERSION)
        types = schema["types"]
        self.assertEqual(
            set(types),
            {
                "MemoryRecord",
                "RetrievalRequest",
                "RetrievalResult",
                "AccessPolicy",
                "WikiPage",
                "Claim",
                "Evidence",
                "ConsolidationJob",
                "SleepCycle",
            },
        )
        for name, spec in types.items():
            self.assertEqual(spec["type"], "object", name)
            self.assertIn("diagnostics", spec["properties"], name)
            self.assertEqual(spec["properties"]["diagnostics"]["type"], "object", name)
            self.assertEqual(spec["required"], list(spec["properties"]), name)
        self.assertEqual(schema["scope_modes"], ["personal", "authorized", "global"])
        self.assertEqual(
            set(schema["claim_statuses"]), {status.value for status in ClaimStatus}
        )
        self.assertEqual(
            schema["sleep_phases"], ["repair", "downscale", "clear", "dream", "verify"]
        )
        self.assertEqual(
            schema["sleep_profiles"], ["nightly", "deep", "manual", "idle"]
        )

    def test_validate_record_success(self) -> None:
        record = validate_record(_record())
        self.assertIsInstance(record, MemoryRecord)
        self.assertEqual(record.scope.scope_id, "personal:demo")
        self.assertEqual(record.diagnostics.trace_id, TRACE_ID)

    def test_invalid_scope_and_claim_status_rejected_with_path(self) -> None:
        with self.assertRaises(DomainBoundaryError) as ctx:
            validate_record(
                _record(scope={"tenant_id": "local", "scope_id": "bad/scope"})
            )
        self.assertIn("scope", ctx.exception.where)
        self.assertEqual(ctx.exception.reason_code, "scope_invalid")
        self.assertEqual(ctx.exception.trace_id, TRACE_ID)

        with self.assertRaises(DomainBoundaryError) as layer_ctx:
            validate_record(_record(layer="unknown-layer"))
        self.assertEqual(layer_ctx.exception.trace_id, TRACE_ID)
        self.assertEqual(layer_ctx.exception.reason_code, "invalid_request")

        with self.assertRaises(DomainBoundaryError) as req_ctx:
            validate_record(_record(diagnostics=_diagnostics(request_id="")))
        self.assertIn("MemoryRecord", req_ctx.exception.where)
        self.assertEqual(req_ctx.exception.reason_code, "invalid_request")
        self.assertEqual(req_ctx.exception.trace_id, TRACE_ID)

        with self.assertRaises(BoundaryError) as claim_ctx:
            validate_claim(
                {
                    "id": "claim-1",
                    "claim": "synthetic",
                    "confidence": 0.9,
                    "source": "unit-test",
                    "updated": "2026-12-31T00:00:00.000Z",
                    "status": "unknown",
                    "evidence": [],
                    "diagnostics": _diagnostics(),
                }
            )
        self.assertIn("status", claim_ctx.exception.where)

    def test_diagnostics_trace_id_matches_global_pattern(self) -> None:
        self.assertRegex(TRACE_ID, TRACE_ID_PATTERN)
        with self.assertRaises(BoundaryError) as ctx:
            Diagnostics(trace_id="not-a-trace", request_id="req-1")
        self.assertIn("trace_id", ctx.exception.where)
        with self.assertRaises(BoundaryError):
            Diagnostics(trace_id=TRACE_ID, request_id="")
        with self.assertRaises(BoundaryError):
            Diagnostics(trace_id=TRACE_ID + "\n", request_id="req-1")
        with self.assertRaises(BoundaryError):
            validate_record(_record(diagnostics=_diagnostics(trace_id=TRACE_ID + "\n")))
        with self.assertRaises(BoundaryError):
            validate_claim(
                {
                    "id": "claim-1",
                    "claim": "synthetic",
                    "confidence": 0.9,
                    "source": "unit-test",
                    "updated": "2026-12-31T00:00:00.000Z\n",
                    "status": "active",
                    "evidence": [],
                    "diagnostics": _diagnostics(),
                }
            )


class StoragePortsTest(unittest.TestCase):
    def test_all_ports_declare_capabilities_budget_and_failure_semantics(self) -> None:
        expected = {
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
        }
        self.assertEqual(set(PORT_CAPABILITIES), expected)
        for name, caps in PORT_CAPABILITIES.items():
            self.assertIsInstance(caps, PortCapabilities, name)
            self.assertTrue(caps.capabilities, name)
            self.assertIn(caps.pagination_mode, ("cursor", "offset", "none"), name)
            self.assertIn(caps.truncation_policy, ("continue", "reject"), name)
            if caps.truncation_policy == "continue":
                self.assertEqual(caps.pagination_mode, "cursor", name)
            self.assertTrue(caps.failure_semantics, name)
        self.assertTrue(BUDGET_CALIBRATION_FIELDS)

    def test_unsupported_capability_rejected_explicitly(self) -> None:
        caps = PORT_CAPABILITIES["MemoryStore"]
        unsupported = Capability.GRAPH_TRAVERSAL
        if unsupported in caps.capabilities:
            unsupported = Capability.VECTOR_FILTER
        self.assertNotIn(unsupported, caps.capabilities)
        for requested in (unsupported, unsupported.value, "unknown_capability"):
            with self.assertRaises(CapabilityUnsupportedError) as ctx:
                caps.require(requested, TRACE_ID, "req-synthetic-001")
            self.assertEqual(ctx.exception.code, ERROR_CAPABILITY_UNSUPPORTED)
            self.assertEqual(ctx.exception.trace_id, TRACE_ID)
            self.assertEqual(ctx.exception.request_id, "req-synthetic-001")
            self.assertTrue(ctx.exception.negotiation)
        with self.assertRaises(BoundaryError):
            caps.require(unsupported.value, "not-a-trace", "req-synthetic-001")
        with self.assertRaises(BoundaryError):
            caps.require(unsupported.value, TRACE_ID, "")

    def test_observability_events_declare_four_identity_fields(self) -> None:
        self.assertTrue(PORT_OBSERVABILITY_EVENTS)
        sample = {
            "tenant_id": "local",
            "user_id": "demo",
            "scope_id": "",
            "agent_id": "",
            "trace_id": TRACE_ID,
            "request_id": "req-synthetic-001",
            "reason_code": "capability_unsupported",
            "elapsed_ms": 1.0,
        }
        for event, fields in PORT_OBSERVABILITY_EVENTS.items():
            self.assertTrue(set(IDENTITY_FIELDS) <= set(fields), event)
            self.assertIn("trace_id", fields, event)
            rows = {**sample, "event": event}
            self.assertEqual(
                validate_event("server", event, {key: rows[key] for key in fields}),
                [],
                event,
            )

    def test_failure_semantics_match_capabilities(self) -> None:
        for name, caps in PORT_CAPABILITIES.items():
            retriable = "retry_with_idempotency_key" in caps.failure_semantics
            self.assertEqual(
                retriable, Capability.IDEMPOTENCY in caps.capabilities, name
            )
            self.assertIn("reject", caps.failure_semantics, name)
            self.assertIn("trace_id", caps.failure_semantics, name)

    def test_budget_policy_errors_carry_diagnostics(self) -> None:
        with self.assertRaises(BudgetPolicyError) as ctx:
            PortBudget(0, 0, 0, 0, "cursor", "continue", TRACE_ID, "req-synthetic-001")
        self.assertEqual(ctx.exception.code, ERROR_BUDGET_EXCEEDED)
        self.assertEqual(ctx.exception.reason_code, ERROR_BUDGET_EXCEEDED)
        self.assertEqual(ctx.exception.trace_id, TRACE_ID)
        self.assertEqual(ctx.exception.request_id, "req-synthetic-001")
        caps = PORT_CAPABILITIES["MemoryStore"]
        mismatched = PortBudget(
            1, 2, 3, 4, "none", "reject", TRACE_ID, "req-synthetic-001"
        )
        with self.assertRaises(BudgetPolicyError) as policy_ctx:
            caps.validate_budget(mismatched)
        self.assertEqual(policy_ctx.exception.reason_code, ERROR_BUDGET_EXCEEDED)
        self.assertEqual(policy_ctx.exception.trace_id, TRACE_ID)

    def test_rejection_paths_carry_full_diagnostics(self) -> None:
        with self.assertRaises(DomainBoundaryError) as shape_ctx:
            validate_record(_record(diagnostics=_diagnostics(request_id=123)))
        self.assertEqual(shape_ctx.exception.reason_code, ERROR_INVALID_REQUEST)
        self.assertEqual(shape_ctx.exception.trace_id, TRACE_ID)
        self.assertIn("MemoryRecord", shape_ctx.exception.where)
        with self.assertRaises(DomainBoundaryError) as nan_ctx:
            validate_record(_record(content=float("nan")))
        self.assertEqual(nan_ctx.exception.trace_id, TRACE_ID)
        with self.assertRaises(DomainBoundaryError) as ev_ctx:
            validate_evidence(
                {
                    "id": "ev-1",
                    "excerpt": "synthetic",
                    "source_ref": "unit-test",
                    "status": "unknown",
                    "diagnostics": _diagnostics(),
                }
            )
        self.assertEqual(ev_ctx.exception.trace_id, TRACE_ID)
        self.assertEqual(ev_ctx.exception.request_id, "req-synthetic-001")


class ExportedContractTest(unittest.TestCase):
    def test_storage_contract_covers_all_requirements(self) -> None:
        payload = storage_contract()
        self.assertEqual(payload["contract_version"], CONTRACT_VERSION)
        for key in (
            "domain",
            "ports",
            "capabilities",
            "budgets",
            "diagnostics",
            "observability",
            "error_codes",
        ):
            self.assertIn(key, payload)
        self.assertEqual(
            payload["ports"],
            {name: caps.name for name, caps in PORT_CAPABILITIES.items()},
        )
        self.assertEqual(
            payload["capabilities"],
            {
                name: sorted(item.value for item in caps.capabilities)
                for name, caps in PORT_CAPABILITIES.items()
            },
        )
        self.assertEqual(
            payload["budgets"],
            {
                name: caps.to_contract()["budget_policy"]
                for name, caps in PORT_CAPABILITIES.items()
            },
        )
        self.assertEqual(
            payload["diagnostics"]["fields"], payload["domain"]["diagnostics"]["fields"]
        )
        self.assertEqual(
            payload["diagnostics"]["trace_id_pattern"],
            payload["domain"]["diagnostics"]["trace_id_pattern"],
        )
        self.assertEqual(
            payload["diagnostics"]["failure_semantics"],
            {
                name: list(caps.failure_semantics)
                for name, caps in PORT_CAPABILITIES.items()
            },
        )
        self.assertEqual(
            payload["observability"]["identity_fields"], list(IDENTITY_FIELDS)
        )
        self.assertTrue(payload["observability"]["events"])
        for event, event_fields in payload["observability"]["events"].items():
            self.assertTrue(set(IDENTITY_FIELDS) <= set(event_fields), event)
            self.assertIn("trace_id", event_fields, event)
        self.assertEqual(
            set(payload["error_codes"]),
            {
                ERROR_CAPABILITY_UNSUPPORTED,
                ERROR_BUDGET_EXCEEDED,
                ERROR_INVALID_REQUEST,
                ERROR_SCOPE_INVALID,
            },
        )
        self.assertEqual(set(payload["error_codes"]), set(ERROR_NAMESPACES["storage"]))

    def test_contract_semantic_baseline_pins_requirements(self) -> None:
        required_capabilities = {
            "MemoryStore": {
                Capability.CAS,
                Capability.TRANSACTION,
                Capability.IDEMPOTENCY,
            },
            "VectorIndex": {Capability.VECTOR_FILTER},
            "GraphStore": {Capability.GRAPH_TRAVERSAL},
            "DocumentStore": {Capability.FULLTEXT},
            "Outbox": {Capability.TRANSACTION, Capability.IDEMPOTENCY},
            "SchedulerLease": {Capability.CAS, Capability.IDEMPOTENCY},
        }
        for name, required in required_capabilities.items():
            self.assertTrue(required <= PORT_CAPABILITIES[name].capabilities, name)
        self.assertEqual(
            BUDGET_CALIBRATION_FIELDS,
            (
                "default_batch_size",
                "max_batch_size",
                "timeout_seconds",
                "max_item_chars",
            ),
        )
        self.assertEqual(
            (
                PORT_CAPABILITIES["MemoryStore"].pagination_mode,
                PORT_CAPABILITIES["MemoryStore"].truncation_policy,
            ),
            ("cursor", "continue"),
        )
        self.assertEqual(
            (
                PORT_CAPABILITIES["BlobStore"].pagination_mode,
                PORT_CAPABILITIES["BlobStore"].truncation_policy,
            ),
            ("none", "reject"),
        )
        self.assertEqual(
            set(PORT_OBSERVABILITY_EVENTS),
            {
                "storage.port.call",
                "storage.port.reject",
                "storage.port.budget_exceeded",
            },
        )
        events = observability_contract()["events"]["server"]
        for event, fields in PORT_OBSERVABILITY_EVENTS.items():
            self.assertEqual(
                list(events[event]["required_fields"]), list(fields), event
            )
        self.assertEqual(
            storage_contract()["diagnostics"]["fields"],
            ["trace_id", "request_id", "reason_code", "negotiation"],
        )
        schema = domain_schema()["types"]
        self.assertEqual(
            schema["MemoryRecord"]["properties"]["layer"]["enum"], list(RECORD_LAYERS)
        )
        self.assertEqual(
            schema["MemoryRecord"]["properties"]["status"]["enum"],
            list(RECORD_STATUSES),
        )
        self.assertEqual(
            schema["Evidence"]["properties"]["status"]["enum"],
            [status.value for status in ClaimStatus],
        )
        self.assertEqual(
            schema["Claim"]["properties"]["updated"]["pattern"], TIMESTAMP_PATTERN
        )
        self.assertEqual(
            schema["MemoryRecord"]["properties"]["version"]["type"], "integer"
        )
        self.assertEqual(domain_schema()["sleep_phases"], list(SLEEP_PHASES))
        self.assertEqual(domain_schema()["sleep_profiles"], list(SLEEP_PROFILES))

    def test_exported_storage_contract_and_manifest_match_source(self) -> None:
        exported = json.loads((CONTRACTS_DIR / "storage.json").read_text("utf-8"))
        self.assertEqual(exported, storage_contract())
        self.assertLessEqual(
            (CONTRACTS_DIR / "storage.json").stat().st_size, 256 * 1024
        )
        manifest = json.loads((CONTRACTS_DIR / "manifest.json").read_text("utf-8"))
        self.assertEqual(len(manifest["contracts"]), len(CONTRACT_FILES))
        self.assertEqual(len(CONTRACT_FILES), 18)


if __name__ == "__main__":
    unittest.main()
