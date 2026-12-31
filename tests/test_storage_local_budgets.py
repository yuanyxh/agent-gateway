"""Local reference adapter budget calibration and observability regressions."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.observability import validate_event
from agent_gateway.core.storage_ports import (
    BUDGET_CALIBRATION_FIELDS,
    PORT_CAPABILITIES,
    PORT_OBSERVABILITY_EVENTS,
    BudgetPolicyError,
)
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event

CURSOR_PORTS = (
    "MemoryStore",
    "VectorIndex",
    "GraphStore",
    "DocumentStore",
    "Outbox",
    "UsageStore",
    "QualityStore",
    "ProjectGraphStore",
)
NON_CURSOR_PORTS = (
    "BlobStore",
    "SchedulerLease",
    "Embedder",
    "Reranker",
    "Policy",
)
TRACE_ID = "rt_20261231_171800_a1b2c3"


class LocalBudgetTests(unittest.TestCase):
    def test_all_thirteen_ports_are_calibrated(self) -> None:
        self.assertEqual(
            set(PORT_CAPABILITIES), set(CURSOR_PORTS) | set(NON_CURSOR_PORTS)
        )
        for port in PORT_CAPABILITIES:
            budget = calibrated_budget(port, trace_id=TRACE_ID, request_id="req-1")
            self.assertEqual(budget.to_contract()["default_batch_size"] > 0, True)
            PORT_CAPABILITIES[port].validate_budget(budget)
            self.assertEqual(
                set(budget.to_contract()),
                set(BUDGET_CALIBRATION_FIELDS)
                | {"pagination_mode", "truncation_policy"},
            )
            if port == "DocumentStore":
                self.assertEqual(budget.default_batch_size, 32)
                self.assertEqual(budget.max_batch_size, 128)
                self.assertEqual(budget.max_item_chars, 131072)
            elif port in CURSOR_PORTS:
                self.assertEqual(budget.default_batch_size, 64)
                self.assertEqual(budget.max_batch_size, 256)
                self.assertEqual(budget.max_item_chars, 32768)
            else:
                self.assertEqual(budget.default_batch_size, 16)
                self.assertEqual(budget.max_batch_size, 64)
                self.assertEqual(budget.max_item_chars, 32768)
            self.assertEqual(budget.timeout_seconds, 30)

    def test_budget_policy_error_requires_valid_diagnostics(self) -> None:
        with self.assertRaises(ValueError):
            BudgetPolicyError(
                "budget.policy", "bad", trace_id="not-a-trace", request_id="r"
            )
        with self.assertRaises(ValueError):
            BudgetPolicyError("budget.policy", "bad", trace_id=TRACE_ID, request_id=" ")
        error = BudgetPolicyError(
            "budget.policy", "bad", trace_id=TRACE_ID, request_id="r"
        )
        self.assertEqual(error.reason_code, "budget_exceeded")

    def test_port_events_match_contract_fields(self) -> None:
        self.assertEqual(
            set(PORT_OBSERVABILITY_EVENTS),
            {
                "storage.port.call",
                "storage.port.reject",
                "storage.port.budget_exceeded",
            },
        )
        logger = logging.getLogger("server")
        handlers = list(logger.handlers)
        logger.handlers.clear()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                with (
                    patch(
                        "agent_gateway.core.log_utils.gateway_cache",
                        return_value=Path(tmp),
                    ),
                    patch.dict(os.environ, {}, clear=False),
                ):
                    os.environ.pop("GATEWAY_LOG_ROLE", None)
                    budget = calibrated_budget(
                        "MemoryStore", trace_id=TRACE_ID, request_id="req-1"
                    )
                    for kind in PORT_OBSERVABILITY_EVENTS:
                        emit_port_event(kind, budget, 12)
                    lines = (
                        (Path(tmp) / "server.log")
                        .read_text(encoding="utf-8")
                        .splitlines()
                    )
                    self.assertEqual(len(lines), len(PORT_OBSERVABILITY_EVENTS))
                    for kind, line in zip(
                        PORT_OBSERVABILITY_EVENTS, lines, strict=True
                    ):
                        payload = json.loads(line)
                        self.assertEqual(payload["event"], kind)
                        self.assertEqual(payload["trace_id"], TRACE_ID)
                        self.assertEqual(
                            payload["reason_code"],
                            "budget_exceeded" if "budget" in kind else "",
                        )
                        for key in IDENTITY_FIELDS:
                            self.assertIn(key, payload)
                        self.assertEqual(validate_event("server", kind, payload), [])
            finally:
                for handler in list(logger.handlers):
                    handler.close()
                logger.handlers.clear()
                logger.handlers.extend(handlers)

    def test_factory_returns_registered_ports_only(self) -> None:
        ports = create_local_storage()
        self.assertIsInstance(ports, dict)
        for name in ports:
            self.assertIn(name, PORT_CAPABILITIES)


if __name__ == "__main__":
    unittest.main()
