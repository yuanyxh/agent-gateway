"""Capability-negotiated storage and model ports."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from agent_gateway.core.conventions import (
    ERROR_BUDGET_EXCEEDED,
    ERROR_CAPABILITY_UNSUPPORTED,
    TRACE_ID_PATTERN,
)
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Diagnostics,
    MemoryRecord,
    WikiPage,
)
from agent_gateway.core.observability import Event, event_fields
from agent_gateway.core.types import BoundaryError, JsonValue

BUDGET_CALIBRATION_FIELDS: tuple[str, ...] = (
    "default_batch_size",
    "max_batch_size",
    "timeout_seconds",
    "max_item_chars",
)


class Capability(StrEnum):
    TRANSACTION = "transaction"
    SNAPSHOT = "snapshot"
    FILTER = "filter"
    FULLTEXT = "full_text"
    GRAPH_TRAVERSAL = "graph_traversal"
    CAS = "cas"
    VECTOR_FILTER = "vector_filter"
    PAGINATION = "pagination"
    BATCH = "batch"
    IDEMPOTENCY = "idempotency"
    DIAGNOSTICS = "diagnostics"
    OBSERVABILITY = "observability"


class BudgetPolicyError(BoundaryError):
    code: str = ERROR_BUDGET_EXCEEDED

    def __init__(
        self,
        where: str,
        message: str,
        *,
        trace_id: str = "",
        request_id: str = "",
    ) -> None:
        super().__init__(where, message)
        if trace_id and not re.fullmatch(TRACE_ID_PATTERN, trace_id):
            raise BoundaryError("diagnostics.trace_id", "invalid trace_id")
        if not request_id.strip():
            raise ValueError("request_id is required")
        self.reason_code = ERROR_BUDGET_EXCEEDED
        self.trace_id = trace_id
        self.request_id = request_id


@dataclass(frozen=True)
class PortBudget:
    default_batch_size: int
    max_batch_size: int
    timeout_seconds: int
    max_item_chars: int
    pagination_mode: str
    truncation_policy: str
    trace_id: str = ""
    request_id: str = ""

    def __post_init__(self) -> None:
        def reject(message: str) -> None:
            raise BudgetPolicyError(
                "budget.policy",
                message,
                trace_id=self.trace_id,
                request_id=self.request_id,
            )

        if (
            self.default_batch_size <= 0
            or self.max_batch_size < self.default_batch_size
        ):
            reject("invalid batch bounds")
        if self.timeout_seconds <= 0 or self.max_item_chars <= 0:
            reject("invalid timeout or item bound")
        if self.pagination_mode not in ("cursor", "offset", "none"):
            reject("unsupported pagination_mode")
        if self.truncation_policy not in ("continue", "reject"):
            reject("unsupported truncation_policy")
        if self.truncation_policy == "continue" and self.pagination_mode != "cursor":
            reject("continue requires cursor pagination")

    def to_contract(self) -> dict[str, Any]:
        return {
            "default_batch_size": self.default_batch_size,
            "max_batch_size": self.max_batch_size,
            "timeout_seconds": self.timeout_seconds,
            "max_item_chars": self.max_item_chars,
            "pagination_mode": self.pagination_mode,
            "truncation_policy": self.truncation_policy,
        }


class CapabilityUnsupportedError(RuntimeError):
    code: str = ERROR_CAPABILITY_UNSUPPORTED

    def __init__(
        self,
        port: str,
        capability: Capability | str,
        trace_id: str,
        request_id: str,
    ) -> None:
        if not re.fullmatch(TRACE_ID_PATTERN, trace_id):
            raise BoundaryError("diagnostics.trace_id", "invalid trace_id")
        if not request_id.strip():
            raise BoundaryError("diagnostics.request_id", "request_id is required")
        cap_name = (
            capability.value if isinstance(capability, Capability) else capability
        )
        self.reason_code = ERROR_CAPABILITY_UNSUPPORTED
        self.trace_id = trace_id
        self.request_id = request_id
        self.negotiation = (
            f"port:{port}",
            f"capability:{cap_name}",
            "decision:reject",
        )
        super().__init__(f"{port} does not support {cap_name}")


@dataclass(frozen=True)
class PortCapabilities:
    name: str
    capabilities: frozenset[Capability]
    pagination_mode: str
    truncation_policy: str
    failure_semantics: tuple[str, ...]

    def require(
        self,
        capability: Capability | str,
        trace_id: str,
        request_id: str,
    ) -> None:
        cap_name = (
            capability.value if isinstance(capability, Capability) else capability
        )
        supported = {item.value for item in self.capabilities}
        if cap_name not in supported:
            raise CapabilityUnsupportedError(self.name, cap_name, trace_id, request_id)

    def validate_budget(self, budget: PortBudget) -> None:
        if (
            budget.pagination_mode != self.pagination_mode
            or budget.truncation_policy != self.truncation_policy
        ):
            raise BudgetPolicyError(
                "budget.policy",
                f"{self.name} budget policy mismatch",
                trace_id=budget.trace_id,
                request_id=budget.request_id,
            )
        if (
            self.truncation_policy == "continue"
            and Capability.PAGINATION not in self.capabilities
        ):
            raise BudgetPolicyError(
                "budget.policy",
                f"{self.name} cannot continue without pagination",
                trace_id=budget.trace_id,
                request_id=budget.request_id,
            )

    def to_contract(self) -> dict[str, Any]:
        return {
            "capabilities": sorted(item.value for item in self.capabilities),
            "budget_policy": {
                "pagination_mode": self.pagination_mode,
                "truncation_policy": self.truncation_policy,
                "required_calibration_fields": list(BUDGET_CALIBRATION_FIELDS),
            },
            "failure_semantics": list(self.failure_semantics),
        }


def _capabilities(
    name: str,
    values: tuple[Capability, ...],
    *,
    cursor: bool = True,
) -> PortCapabilities:
    all_capabilities = frozenset(
        (*values, Capability.DIAGNOSTICS, Capability.OBSERVABILITY)
    )
    semantics: tuple[str, ...] = ("reject", "trace_id")
    if Capability.IDEMPOTENCY in all_capabilities:
        semantics = (*semantics, "retry_with_idempotency_key")
    return PortCapabilities(
        name=name,
        capabilities=all_capabilities,
        pagination_mode="cursor" if cursor else "none",
        truncation_policy="continue" if cursor else "reject",
        failure_semantics=semantics,
    )


PORT_CAPABILITIES: dict[str, PortCapabilities] = {
    "MemoryStore": _capabilities(
        "MemoryStore",
        (
            Capability.TRANSACTION,
            Capability.SNAPSHOT,
            Capability.FILTER,
            Capability.CAS,
            Capability.PAGINATION,
            Capability.BATCH,
            Capability.IDEMPOTENCY,
        ),
    ),
    "VectorIndex": _capabilities(
        "VectorIndex",
        (
            Capability.VECTOR_FILTER,
            Capability.FILTER,
            Capability.SNAPSHOT,
            Capability.PAGINATION,
            Capability.BATCH,
        ),
    ),
    "GraphStore": _capabilities(
        "GraphStore",
        (
            Capability.GRAPH_TRAVERSAL,
            Capability.FILTER,
            Capability.TRANSACTION,
            Capability.PAGINATION,
        ),
    ),
    "DocumentStore": _capabilities(
        "DocumentStore",
        (
            Capability.FULLTEXT,
            Capability.FILTER,
            Capability.CAS,
            Capability.PAGINATION,
            Capability.BATCH,
        ),
    ),
    "BlobStore": _capabilities(
        "BlobStore", (Capability.SNAPSHOT, Capability.BATCH), cursor=False
    ),
    "Outbox": _capabilities(
        "Outbox",
        (
            Capability.TRANSACTION,
            Capability.IDEMPOTENCY,
            Capability.CAS,
            Capability.PAGINATION,
        ),
    ),
    "SchedulerLease": _capabilities(
        "SchedulerLease",
        (Capability.CAS, Capability.TRANSACTION, Capability.IDEMPOTENCY),
        cursor=False,
    ),
    "Embedder": _capabilities("Embedder", (Capability.BATCH,), cursor=False),
    "Reranker": _capabilities("Reranker", (Capability.BATCH,), cursor=False),
    "Policy": _capabilities("Policy", (Capability.FILTER,), cursor=False),
    "UsageStore": _capabilities(
        "UsageStore",
        (
            Capability.TRANSACTION,
            Capability.FILTER,
            Capability.PAGINATION,
            Capability.BATCH,
        ),
    ),
    "QualityStore": _capabilities(
        "QualityStore",
        (
            Capability.TRANSACTION,
            Capability.FILTER,
            Capability.PAGINATION,
            Capability.BATCH,
        ),
    ),
    "ProjectGraphStore": _capabilities(
        "ProjectGraphStore",
        (
            Capability.GRAPH_TRAVERSAL,
            Capability.TRANSACTION,
            Capability.FULLTEXT,
            Capability.PAGINATION,
        ),
    ),
}

PORT_OBSERVABILITY_EVENTS: dict[str, tuple[str, ...]] = {
    event.value: event_fields(event.value)
    for event in (
        Event.STORAGE_PORT_CALL,
        Event.STORAGE_PORT_REJECT,
        Event.STORAGE_PORT_BUDGET_EXCEEDED,
    )
}


@runtime_checkable
class MemoryStore(Protocol):
    def get(
        self, record_id: str, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...

    def put(
        self, record: MemoryRecord, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class VectorIndex(Protocol):
    def query(
        self,
        vector: tuple[float, ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class GraphStore(Protocol):
    def neighbors(
        self, node_id: str, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class DocumentStore(Protocol):
    def search(
        self, text: str, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...

    def put(
        self,
        page: WikiPage,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> Any: ...


@runtime_checkable
class BlobStore(Protocol):
    def put(
        self, blob: bytes, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class Outbox(Protocol):
    def append(
        self,
        event: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class SchedulerLease(Protocol):
    def acquire(
        self, lease_id: str, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class Embedder(Protocol):
    def embed(
        self, texts: tuple[str, ...], *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class Reranker(Protocol):
    def rank(
        self,
        pairs: tuple[tuple[str, str], ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class Policy(Protocol):
    def decide(
        self,
        request: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class UsageStore(Protocol):
    def record(
        self,
        entry: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class QualityStore(Protocol):
    def record(
        self,
        entry: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]: ...


@runtime_checkable
class ProjectGraphStore(Protocol):
    def query(
        self, symbol: str, *, access: AccessPolicy, diagnostics: Diagnostics
    ) -> dict[str, JsonValue]: ...
