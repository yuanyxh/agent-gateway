"""Built-in maintenance phase and adapter declarations."""

from __future__ import annotations

from agent_gateway.services.maintenance.protocol import (
    AdapterSpec,
    PhaseSpec,
    register_adapter,
    register_phase,
)

_SLEEP_PHASES = (
    "provenance_repair",
    "dangling_repair",
    "weak_prune",
    "score_normalize",
    "cache_cleanup",
    "index_rebuild",
    "orphan_cleanup",
    "contradiction_seal",
    "decay",
)
_DREAM_PHASES = ("dream_collect", "dream_score", "dream_promote", "dream_document")
_REINFORCE_PHASES = (
    "relevance_score",
    "synapse_build",
    "bridge_write",
    "orphan_sweep",
    "relation_sample",
    "cluster_compress",
    "replay",
)
_SEDIMENT_PHASES = ("rules_compile", "wiki_write")


def register_defaults() -> None:
    for name in _SLEEP_PHASES:
        register_phase(
            PhaseSpec(
                name=name,
                category="sleep",
                module="agent_gateway.services.sleep.maintenance",
                function=f"phase_{name}",
            )
        )
    for name in _DREAM_PHASES:
        register_phase(
            PhaseSpec(
                name=name,
                category="dream",
                module="agent_gateway.services.sleep.dreaming",
                function=f"phase_{name}",
            )
        )
    for name in _REINFORCE_PHASES:
        register_phase(
            PhaseSpec(
                name=name,
                category="reinforce",
                module="agent_gateway.services.maintenance.adapters.daily",
                function=f"phase_{name}",
            )
        )
    for name in _SEDIMENT_PHASES:
        register_phase(
            PhaseSpec(
                name=name,
                category="sediment",
                module="agent_gateway.services.maintenance.adapters.sediment",
                function=f"phase_{name}",
            )
        )
    register_adapter(
        AdapterSpec(
            name="daily",
            phases=(*_REINFORCE_PHASES, "decay", *_DREAM_PHASES),
            budget_seconds=300,
            trigger="daily",
        )
    )
    register_adapter(
        AdapterSpec(
            name="weekly",
            phases=(
                "contradiction_seal",
                "orphan_cleanup",
                "weak_prune",
                "score_normalize",
                "provenance_repair",
                "dangling_repair",
                "cache_cleanup",
                "index_rebuild",
            ),
            budget_seconds=300,
            trigger="weekly",
        )
    )
    register_adapter(
        AdapterSpec(
            name="rules",
            phases=("rules_compile",),
            budget_seconds=600,
            trigger="on_demand",
        )
    )
    register_adapter(
        AdapterSpec(
            name="wiki",
            phases=("wiki_write",),
            budget_seconds=600,
            trigger="on_demand",
        )
    )
