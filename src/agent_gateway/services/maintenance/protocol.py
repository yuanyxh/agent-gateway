"""Maintenance protocol adapter and phase registry."""

from __future__ import annotations

from dataclasses import dataclass

from agent_gateway.core.conventions import CONTRACT_VERSION

PHASE_CATEGORIES = ("sleep", "dream", "reinforce", "sediment")


@dataclass(frozen=True)
class PhaseSpec:
    name: str
    category: str
    module: str
    function: str
    budget_seconds: int = 120


@dataclass(frozen=True)
class AdapterSpec:
    name: str
    phases: tuple[str, ...]
    budget_seconds: int
    trigger: str


_ADAPTERS: dict[str, AdapterSpec] = {}
_PHASES: dict[str, PhaseSpec] = {}


def register_phase(spec: PhaseSpec) -> PhaseSpec:
    if spec.category not in PHASE_CATEGORIES:
        raise ValueError(f"unknown phase category: {spec.category}")
    if spec.name in _PHASES and _PHASES[spec.name] != spec:
        raise ValueError(f"phase already registered with different spec: {spec.name}")
    _PHASES[spec.name] = spec
    return spec


def register_adapter(spec: AdapterSpec) -> AdapterSpec:
    unknown = [name for name in spec.phases if name not in _PHASES]
    if unknown:
        raise ValueError(f"unregistered phases: {unknown}")
    if spec.name in _ADAPTERS and _ADAPTERS[spec.name] != spec:
        raise ValueError(f"adapter already registered with different spec: {spec.name}")
    _ADAPTERS[spec.name] = spec
    return spec


def phase_spec(name: str) -> PhaseSpec:
    return _PHASES[name]


def adapter_spec(name: str) -> AdapterSpec:
    return _ADAPTERS[name]


def maintenance_contract() -> dict[str, object]:
    return {
        "contract_version": CONTRACT_VERSION,
        "phase_categories": list(PHASE_CATEGORIES),
        "phases": {
            name: {
                "category": spec.category,
                "module": spec.module,
                "function": spec.function,
                "budget_seconds": spec.budget_seconds,
            }
            for name, spec in sorted(_PHASES.items())
        },
        "adapters": {
            name: {
                "phases": list(spec.phases),
                "budget_seconds": spec.budget_seconds,
                "trigger": spec.trigger,
            }
            for name, spec in sorted(_ADAPTERS.items())
        },
        "budgets": {
            "phase_seconds": 120,
            "daily_seconds": 300,
            "weekly_seconds": 300,
            "rules_seconds": 600,
            "wiki_seconds": 600,
            "snapshot_max_bytes": 2 * 1024 * 1024,
            "snapshot_max_count": 5,
        },
        "error_codes": [
            "lock_busy",
            "cursor_invalid",
            "phase_failed",
            "budget_exceeded",
            "state_corrupt",
        ],
        "events": [
            "maintenance.phase.start",
            "maintenance.phase.finish",
            "maintenance.phase.skip",
            "maintenance.phase.fail",
        ],
    }
