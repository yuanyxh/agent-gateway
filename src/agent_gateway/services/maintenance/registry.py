"""Built-in maintenance phase and adapter declarations."""

from __future__ import annotations

from dataclasses import replace

from agent_gateway.services.ipc.protocol import LONG_TIMEOUT_S
from agent_gateway.services.maintenance.protocol import (
    AdapterSpec,
    PhaseSpec,
    register_adapter,
    register_phase,
)

DAILY_BUDGET_S = 300
DAILY_IPC_TIMEOUT_S = LONG_TIMEOUT_S
CLUSTER_COMPRESS_BATCH_SIZE = 20
CLUSTER_COMPRESS_BUDGET_S = 120
CLUSTER_COMPRESS_CLUSTER_TIMEOUT_S = 15

if DAILY_BUDGET_S + CLUSTER_COMPRESS_BUDGET_S >= DAILY_IPC_TIMEOUT_S:
    raise ValueError("daily budget must leave headroom below IPC long timeout")
if CLUSTER_COMPRESS_BUDGET_S > DAILY_BUDGET_S:
    raise ValueError("cluster_compress budget must fit inside daily budget")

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
        spec = PhaseSpec(
            name=name,
            category="reinforce",
            module="agent_gateway.services.maintenance.adapters.daily",
            function=f"phase_{name}",
        )
        if name == "cluster_compress":
            spec = replace(spec, budget_seconds=CLUSTER_COMPRESS_BUDGET_S)
        register_phase(spec)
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
            budget_seconds=DAILY_BUDGET_S,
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
