"""Export the narrow-waist domain and storage port contract."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.conventions import CONTRACT_VERSION, ERROR_NAMESPACES
from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.memory_domain import domain_schema
from agent_gateway.core.storage_ports import (
    PORT_CAPABILITIES,
    PORT_OBSERVABILITY_EVENTS,
)

__all__ = ["storage_contract"]


def storage_contract() -> dict[str, Any]:
    domain = domain_schema()
    serialized = {name: caps.to_contract() for name, caps in PORT_CAPABILITIES.items()}
    return {
        "contract_version": CONTRACT_VERSION,
        "domain": domain,
        "ports": {name: caps.name for name, caps in PORT_CAPABILITIES.items()},
        "capabilities": {
            name: entry["capabilities"] for name, entry in serialized.items()
        },
        "budgets": {name: entry["budget_policy"] for name, entry in serialized.items()},
        "diagnostics": {
            **domain["diagnostics"],
            "failure_semantics": {
                name: entry["failure_semantics"] for name, entry in serialized.items()
            },
        },
        "observability": {
            "identity_fields": list(IDENTITY_FIELDS),
            "events": {
                name: list(event_fields)
                for name, event_fields in PORT_OBSERVABILITY_EVENTS.items()
            },
        },
        "error_codes": sorted(ERROR_NAMESPACES["storage"]),
    }
