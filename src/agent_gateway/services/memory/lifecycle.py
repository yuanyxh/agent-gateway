"""Tiered memory lifecycle: classify, archive, trash and physically purge."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.paths import gateway_cache
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import (
    forgetting,
    network,
    network_build,
    store,
    write_sync,
)

logger = setup_logging("server")


@dataclass(frozen=True)
class LifecycleTuning:
    active_min_strength: float
    warm_min_strength: float
    weak_idle_days: int
    weak_importance_max: int
    archive_idle_days: int

    @classmethod
    def from_config(cls, context: TenantContext) -> LifecycleTuning:
        return cls(
            active_min_strength=float(
                config.yaml_value(
                    "memory.lifecycle.activeMinStrength", 0.45, context=context
                )
            ),
            warm_min_strength=float(
                config.yaml_value(
                    "memory.lifecycle.warmMinStrength", 0.20, context=context
                )
            ),
            weak_idle_days=int(
                config.yaml_value("memory.lifecycle.weakIdleDays", 30, context=context)
            ),
            weak_importance_max=int(
                config.yaml_value(
                    "memory.lifecycle.weakImportanceMax", 3, context=context
                )
            ),
            archive_idle_days=int(
                config.yaml_value(
                    "memory.lifecycle.archiveIdleDays", 90, context=context
                )
            ),
        )


def _nodes(
    db_path: str | None = None, scope_filter: Any = None
) -> dict[str, dict[str, Any]]:
    nodes: dict[str, dict[str, Any]] = {}
    offset = 0
    while True:
        page = store.list_nodes(
            limit=2000, offset=offset, db_path=db_path, scope_filter=scope_filter
        )
        nodes.update({node["node_id"]: node for node in page})
        if len(page) < 2000:
            break
        offset += 2000
    return nodes


def _degrees(db_path: str | None = None) -> dict[str, int]:
    degrees: dict[str, int] = {}
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT neuron_id, COUNT(*) FROM ("
            "SELECT from_neuron AS neuron_id FROM synapses WHERE status='active' "
            "UNION ALL SELECT to_neuron FROM synapses WHERE status='active') "
            "GROUP BY neuron_id"
        ).fetchall()
    for neuron_id, value in rows:
        degrees[str(neuron_id)] = int(value)
    return degrees


def _days_since(value: str, now: datetime) -> float:
    return forgetting.days_between(value, now)


def _meta(node: dict[str, Any]) -> dict[str, Any]:
    return node.get("metadata") or {}


def _protected(
    node: dict[str, Any], context: TenantContext | None = None
) -> tuple[bool, int]:
    meta = _meta(node)
    importance = int(meta.get("importance") or 5)
    threshold = config.memory_protect_importance(context)
    protected = bool(meta.get("protected")) or (
        threshold is not None and importance >= threshold
    )
    return protected, importance


def classify_tiers(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    dry_run: bool = False,
    context: TenantContext | None = None,
    scope_filter: Any = None,
) -> dict[str, int]:
    now = now or datetime.now()
    ctx = context if context is not None else TenantContext.default_local()
    tuning = LifecycleTuning.from_config(ctx)
    archive_days = config.memory_neuron_archive_days(ctx)
    nodes = _nodes(db_path, scope_filter)
    membership = network.membership_map(db_path=db_path)
    degrees = _degrees(db_path)
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT node_id, strength, tier, activation_count, last_activated_at "
            "FROM memory_activation"
        ).fetchall()
    counts = {"active": 0, "warm": 0, "archive": 0, "trash": 0, "changed": 0}
    updates: list[tuple[str, str, str | None, str]] = []
    for node_id, strength, current_tier, activation_count, last_active in rows:
        node = nodes.get(str(node_id))
        if node is None:
            continue
        protected, importance = _protected(node, ctx)
        meta = _meta(node)
        last = (
            str(last_active or "")
            or str(meta.get("last_accessed_at") or "")
            or str(node.get("created_at") or "")
        )
        idle = _days_since(last, now)
        degree = degrees.get(membership.get(str(node_id), ""), 0)
        weak = (
            degree == 0
            and int(activation_count or 0) == 0
            and importance <= tuning.weak_importance_max
            and idle >= tuning.weak_idle_days
        )
        purge_after = None
        if protected:
            tier = "active"
        elif weak:
            tier = "archive"
            purge_after = (now + timedelta(days=archive_days)).isoformat()
        elif (
            float(strength or 0.0) >= tuning.active_min_strength
            or idle <= tuning.weak_idle_days
        ):
            tier = "active"
        elif float(strength or 0.0) >= tuning.warm_min_strength:
            tier = "warm"
        elif idle >= tuning.archive_idle_days:
            tier = "archive"
            purge_after = (now + timedelta(days=archive_days)).isoformat()
        else:
            tier = "warm"
        counts[tier] += 1
        if tier != str(current_tier or ""):
            updates.append((str(node_id), tier, purge_after, now.isoformat()))
            counts["changed"] += 1
    if not dry_run:
        network.batch_set_tiers(updates, db_path=db_path)
    return counts


def mark_trashed(
    node_id: str,
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> bool:
    now = now or datetime.now()
    return network.upsert_activation(
        node_id,
        {
            "tier": "trash",
            "tier_changed_at": now.isoformat(),
            "purge_after": (
                now + timedelta(days=config.memory_neuron_trash_days(context))
            ).isoformat(),
        },
        db_path=db_path,
    )


def _hot() -> Any:
    from agent_gateway.core.runtime_state import (
        get_hot_memory as runtime_get_hot_memory,
    )

    getter: Callable[[], Any] = runtime_get_hot_memory
    return getter()


def _qdrant() -> Any:
    from agent_gateway.core.runtime_state import get_qdrant as runtime_get_qdrant

    getter: Callable[[], Any] = runtime_get_qdrant
    return getter()


def _log_purged(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    path = gateway_cache() / "memory_network_purge.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def purge_expired(
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    dry_run: bool = False,
    batch: int = 500,
    context: TenantContext | None = None,
    scope_filter: Any = None,
) -> dict[str, Any]:
    now = now or datetime.now()
    ctx = context if context is not None else TenantContext.default_local()
    cold_collection = StorageLayout.from_config(ctx).cold_collection
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT a.node_id, a.tier, a.purge_after FROM memory_activation a "
            "WHERE a.tier IN ('archive','trash') AND a.purge_after IS NOT NULL "
            "ORDER BY a.purge_after"
        ).fetchall()
    eligible: list[tuple[str, str, str]] = []
    naive_now = now.replace(tzinfo=None)
    from agent_gateway.core.scope import current_scope_filter, scope_filter_for_context

    effective_filter = scope_filter or current_scope_filter()
    if effective_filter is None:
        effective_filter = scope_filter_for_context(ctx)
    for node_id, tier, purge_after in rows:
        node = store.get_node(
            str(node_id), db_path=db_path, scope_filter=effective_filter
        )
        if node is None:
            continue
        try:
            due = datetime.fromisoformat(str(purge_after)).replace(tzinfo=None)
        except (TypeError, ValueError):
            continue
        if due > naive_now:
            continue
        eligible.append((str(node_id), str(tier), str(purge_after)))
        if len(eligible) >= batch:
            break
    if dry_run:
        return {
            "eligible": len(eligible),
            "deleted": 0,
            "failed": 0,
            "neurons_removed": 0,
            "dry_run": True,
        }
    hot = _hot()
    qdrant = _qdrant()
    try:
        sync = write_sync.sync_store(ctx)
    except Exception as e:  # noqa: BLE001 - purge fails closed without outbox
        logger.error(f"[memory-lifecycle] outbox unavailable, purge refused: {e}")
        return {
            "eligible": len(eligible),
            "deleted": 0,
            "failed": len(eligible),
            "neurons_removed": 0,
            "dry_run": False,
            "error": f"outbox unavailable: {e}",
        }
    deleted = 0
    failed = 0
    logged: list[dict[str, Any]] = []
    for node_id, tier, purge_after in eligible:
        node = store.get_node(node_id, db_path=db_path, scope_filter=effective_filter)
        if node is None:
            continue
        protected, _ = _protected(node, ctx)
        if protected:
            continue
        layer = str(node.get("layer") or "")
        point_id = str(_meta(node).get("point_id") or "")
        if layer == "hot" and hot is None:
            logger.warning(
                f"[memory-lifecycle] purge skipped, hot store absent: {node_id}"
            )
            failed += 1
            continue
        if layer == "cold" and (qdrant is None or not point_id):
            logger.warning(
                f"[memory-lifecycle] purge skipped, cold store absent: {node_id}"
            )
            failed += 1
            continue
        source_id = node_id if layer == "hot" else (point_id or node_id)
        try:
            tombstone_id = sync.record_tombstone(
                layer,
                source_id,
                node_id=node_id,
                point_id=point_id,
                reason=f"purge:{tier}",
            )
        except Exception as e:  # noqa: BLE001 - refuse delete without tombstone
            logger.error(
                f"[memory-lifecycle] tombstone failed, purge refused {node_id}: {e}"
            )
            failed += 1
            continue
        try:
            intent = write_sync.begin(
                ctx,
                layer,
                source_id,
                "delete",
                payload={
                    "node_id": node_id,
                    "point_id": point_id,
                    "layer": layer,
                },
                store=sync,
            )
        except Exception as e:  # noqa: BLE001 - refuse delete without intent
            logger.error(
                f"[memory-lifecycle] outbox failed, purge refused {node_id}: {e}"
            )
            failed += 1
            continue
        try:
            if layer == "hot":
                try:
                    hot.delete(node_id)
                except Exception:
                    from agent_gateway.services.memory import archive as memory_archive

                    if not memory_archive.delete_archived_point(hot, node_id):
                        raise
                else:
                    from agent_gateway.services.memory import archive as memory_archive

                    memory_archive.delete_archived_point(hot, node_id)
            elif layer == "cold":
                qdrant.delete(
                    collection_name=cold_collection, points_selector=[point_id]
                )
            else:
                raise ValueError(f"unsupported purge layer: {layer}")
            try:
                sync.mark_primary_deleted(tombstone_id)
            except Exception as e:  # noqa: BLE001 - worker confirms from primary state
                logger.warning(
                    f"[memory-lifecycle] tombstone mark failed for {node_id}: {e}"
                )
            with store.connect(db_path) as connection:
                connection.execute(
                    "DELETE FROM memory_edges WHERE from_id=? OR to_id=?",
                    (node_id, node_id),
                )
                connection.execute(
                    "DELETE FROM neuron_members WHERE memory_id=?", (node_id,)
                )
                connection.execute(
                    "DELETE FROM memory_nodes WHERE node_id=?", (node_id,)
                )
                connection.execute(
                    "DELETE FROM memory_activation WHERE node_id=?", (node_id,)
                )
            sync.confirm_tombstone(tombstone_id)
            write_sync.ack(intent)
        except Exception as e:  # noqa: BLE001 - one failed delete must not stop the batch
            write_sync.fail(intent, e)
            logger.warning(f"[memory-lifecycle] purge failed for {node_id}: {e}")
            failed += 1
            continue
        deleted += 1
        logged.append(
            {
                "deleted_at": now.isoformat(),
                "node_id": node_id,
                "tier": tier,
                "purge_after": purge_after,
            }
        )
    _log_purged(logged)
    reconciled = network_build.reconcile_network(db_path=db_path, context=ctx)
    return {
        "eligible": len(eligible),
        "deleted": deleted,
        "failed": failed,
        "neurons_removed": reconciled["empty_neurons"]
        + reconciled.get("inactive_neurons", 0),
        "dry_run": False,
    }
