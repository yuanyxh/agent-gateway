"""Export the maintenance protocol contract."""

from __future__ import annotations

from typing import Any

from agent_gateway.services.maintenance.protocol import maintenance_contract

__all__ = ["maintenance_contract"]


def build() -> dict[str, Any]:
    from agent_gateway.services.maintenance.registry import register_defaults

    register_defaults()
    return maintenance_contract()
