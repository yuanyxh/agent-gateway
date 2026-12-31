"""Calibrated budgets and runtime event emission for local storage ports."""

from __future__ import annotations

import json
import logging
from typing import Any

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.storage_ports import PORT_CAPABILITIES, PortBudget

CURSOR_PORTS: frozenset[str] = frozenset(
    {
        "MemoryStore",
        "VectorIndex",
        "GraphStore",
        "DocumentStore",
        "Outbox",
        "UsageStore",
        "QualityStore",
        "ProjectGraphStore",
    }
)
DOCUMENT_PORT = "DocumentStore"
TIMEOUT_SECONDS = 30
CURSOR_ITEM_CHARS = 32768
DOCUMENT_ITEM_CHARS = 131072
CURSOR_BATCH = (64, 256)
DOCUMENT_BATCH = (32, 128)
NON_CURSOR_BATCH = (16, 64)


def calibrated_budget(
    port: str,
    *,
    trace_id: str = "",
    request_id: str = "",
) -> PortBudget:
    caps = PORT_CAPABILITIES[port]
    default_batch, max_batch = (
        DOCUMENT_BATCH
        if port == DOCUMENT_PORT
        else CURSOR_BATCH
        if port in CURSOR_PORTS
        else NON_CURSOR_BATCH
    )
    max_item_chars = DOCUMENT_ITEM_CHARS if port == DOCUMENT_PORT else CURSOR_ITEM_CHARS
    return PortBudget(
        default_batch_size=default_batch,
        max_batch_size=max_batch,
        timeout_seconds=TIMEOUT_SECONDS,
        max_item_chars=max_item_chars,
        pagination_mode=caps.pagination_mode,
        truncation_policy=caps.truncation_policy,
        trace_id=trace_id,
        request_id=request_id,
    )


def emit_port_event(
    kind: str,
    budget: PortBudget,
    elapsed_ms: int,
    *,
    reason_code: str | None = None,
) -> None:
    logger: logging.Logger = setup_logging("server", json_format=True)
    resolved_reason = (
        ERROR_BUDGET_EXCEEDED
        if kind == Event.STORAGE_PORT_BUDGET_EXCEEDED.value
        else ""
        if reason_code is None
        else reason_code
    )
    payload: dict[str, Any] = {
        "event": kind,
        "trace_id": budget.trace_id,
        "request_id": budget.request_id,
        "reason_code": resolved_reason,
        "elapsed_ms": int(elapsed_ms),
    }
    logger.info(json.dumps(payload, ensure_ascii=False))
