"""Explicit cross-scope promotion for memories and network edges."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent_gateway.core.access import is_admin
from agent_gateway.core.conventions import ERROR_PROMOTION_DENIED, format_utc_timestamp
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeRef,
    personal_scope_id,
)
from agent_gateway.services.memory import store

logger = setup_logging("server")


@dataclass
class PromoteResult:
    source_scope_id: str
    target_scope_id: str
    promoted: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    audit_ids: list[int] = field(default_factory=list)
    edges: int = 0

    @property
    def count(self) -> int:
        return len(self.promoted)


def _event(event: Event, **fields: object) -> None:
    payload: dict[str, object] = {
        "ts": format_utc_timestamp(),
        "msg": str(event),
        "event": str(event),
    }
    payload.update(fields)
    logger.info(json.dumps(payload, ensure_ascii=False))


def _denied(
    reason: str,
    scope_id: str,
    tenant_id: str = "",
) -> ScopeError:
    _event(
        Event.PROMOTION_DENIED,
        scope_id=scope_id,
        reason=reason,
        tenant_id=tenant_id,
    )
    return ScopeError(reason, code=ERROR_PROMOTION_DENIED)


def _coerce_scope(value: Any, actor: Principal) -> ScopeRef:
    if isinstance(value, ScopeRef):
        return value
    if isinstance(value, str):
        return ScopeRef(
            tenant_id=actor.tenant_id, scope_id=value, user_id=actor.user_id
        )
    if isinstance(value, dict):
        return ScopeRef(
            tenant_id=str(value.get("tenant_id") or actor.tenant_id),
            scope_id=str(value.get("scope_id") or ""),
            user_id=str(value.get("user_id") or ""),
        )
    raise ScopeError("scope must be a ScopeRef or scope id")


def _authorize(
    source_scope: ScopeRef,
    target_scope: ScopeRef,
    actor: Principal,
) -> None:
    if (
        source_scope.tenant_id != actor.tenant_id
        or target_scope.tenant_id != actor.tenant_id
    ):
        raise ScopeError("promotion cannot cross tenants", code="scope_invalid")
    if source_scope.scope_id == target_scope.scope_id:
        raise ScopeError("source and target scope are identical", code="scope_invalid")
    if target_scope.scope_id.startswith(
        "personal:"
    ) and target_scope.scope_id != personal_scope_id(actor.tenant_id, actor.user_id):
        raise _denied(
            "target personal scope does not belong to actor",
            target_scope.scope_id,
            actor.tenant_id,
        )
    if not actor.has_scope(source_scope.scope_id):
        raise _denied(
            "actor cannot read source scope",
            source_scope.scope_id,
            actor.tenant_id,
        )
    if not actor.can_write(target_scope.scope_id):
        raise _denied(
            "actor cannot write target scope",
            target_scope.scope_id,
            actor.tenant_id,
        )
    from agent_gateway.services.memory.anchor_facts import is_shared_scope_id

    if is_shared_scope_id(target_scope.scope_id) and not is_admin(actor):
        raise _denied(
            "promotion into shared scope requires admin",
            target_scope.scope_id,
            actor.tenant_id,
        )


def _target_node_id(target_scope_id: str, source_node_id: str) -> str:
    digest = hashlib.sha1(
        f"{target_scope_id}\x00{source_node_id}".encode("utf-8")
    ).hexdigest()[:24]
    return f"promoted:{digest}"


def _node_belongs_to_source(node: dict[str, Any], source_scope_id: str) -> bool:
    owner = str(node.get("owner_scope_id") or "")
    visibility = str(node.get("visibility_scope_id") or "")
    return owner == source_scope_id or visibility == source_scope_id


def _load_nodes(
    memory_ids: list[str],
    source_scope: ScopeRef,
    db_path: str | None,
) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for memory_id in memory_ids:
        node_id = str(memory_id or "").strip()
        if not node_id:
            raise ScopeError("memory id must not be empty", code="scope_invalid")
        node = store.get_node(node_id, db_path=db_path)
        if node is None or not _node_belongs_to_source(node, source_scope.scope_id):
            raise _denied(
                "memory is not owned by source scope",
                source_scope.scope_id,
                source_scope.tenant_id,
            )
        nodes.append(node)
    return nodes


def promote_memories(
    source_scope: ScopeRef | str,
    target_scope: ScopeRef | str,
    memory_ids: list[str],
    actor: Principal,
    *,
    reason: str = "",
    context: Any = None,
    db_path: str | None = None,
    now: datetime | None = None,
) -> PromoteResult:
    """Copy selected source-scope memories into target scope with audit and edge."""
    source = _coerce_scope(source_scope, actor)
    target = _coerce_scope(target_scope, actor)
    _authorize(source, target, actor)
    ids = list(
        dict.fromkeys(str(item).strip() for item in memory_ids if str(item).strip())
    )
    nodes = _load_nodes(ids, source, db_path)
    result = PromoteResult(
        source_scope_id=source.scope_id,
        target_scope_id=target.scope_id,
    )
    if not nodes:
        return result
    stamp = (now or datetime.now()).isoformat()
    _event(
        Event.PROMOTION_STARTED,
        scope_id=source.scope_id,
        target_scope_id=target.scope_id,
        tenant_id=actor.tenant_id,
    )
    inserted_edges = 0
    for node in nodes:
        source_id = str(node["node_id"])
        target_id = _target_node_id(target.scope_id, source_id)
        metadata = dict(node.get("metadata") or {})
        metadata["owner_scope_id"] = target.scope_id
        metadata["visibility_scope_id"] = target.scope_id
        metadata["scope_id"] = target.scope_id
        metadata["promotion"] = {
            "source_node_id": source_id,
            "source_scope_id": source.scope_id,
            "target_scope_id": target.scope_id,
            "actor_user_id": actor.user_id,
            "actor_agent_id": actor.agent_id,
            "reason": reason,
            "promoted_at": stamp,
        }
        store.upsert_node(
            target_id,
            layer=str(node.get("layer") or "hot"),
            status=str(node.get("status") or "active"),
            content_hash_value=str(node.get("content_hash") or ""),
            type=str(node.get("type") or ""),
            title=str(node.get("title") or ""),
            source_file=str(node.get("source_file") or ""),
            created_at=str(node.get("created_at") or stamp),
            updated_at=stamp,
            metadata=metadata,
            owner_scope_id=target.scope_id,
            visibility_scope_id=target.scope_id,
            promoted_from_scope_id=source.scope_id,
            db_path=db_path,
        )
        edge_meta = {
            "promotion": True,
            "source_node_id": source_id,
            "target_node_id": target_id,
            "source_scope_id": source.scope_id,
            "target_scope_id": target.scope_id,
            "actor_user_id": actor.user_id,
            "actor_agent_id": actor.agent_id,
            "reason": reason,
        }
        with store.connect(db_path) as connection:
            connection.execute(
                """
                INSERT INTO memory_edges
                  (from_id, to_id, type, predicate, weight, created_at, metadata,
                   scope_id, cross_scope)
                VALUES (?, ?, 'derived_from', 'promotion', 1.0, ?, ?, ?, 1)
                ON CONFLICT(from_id, to_id, type, predicate) DO UPDATE SET
                  metadata=excluded.metadata,
                  scope_id=excluded.scope_id,
                  cross_scope=1
                """,
                (
                    target_id,
                    source_id,
                    stamp,
                    json.dumps(edge_meta, ensure_ascii=False, sort_keys=True),
                    target.scope_id,
                ),
            )
            audit = connection.execute(
                """
                INSERT INTO promotion_audit
                  (source_scope_id, target_scope_id, source_node_id,
                   target_node_id, actor_user_id, actor_agent_id, edge_type,
                   reason, metadata, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'derived_from', ?, ?, ?)
                """,
                (
                    source.scope_id,
                    target.scope_id,
                    source_id,
                    target_id,
                    actor.user_id,
                    actor.agent_id,
                    reason,
                    json.dumps(edge_meta, ensure_ascii=False, sort_keys=True),
                    stamp,
                ),
            )
            audit_id = int(audit.lastrowid or 0)
        inserted_edges += 1
        result.promoted.append(target_id)
        result.sources.append(source_id)
        result.audit_ids.append(audit_id)
    result.edges = inserted_edges
    _event(
        Event.PROMOTION_COMPLETED,
        scope_id=source.scope_id,
        target_scope_id=target.scope_id,
        tenant_id=actor.tenant_id,
        count=len(result.promoted),
    )
    return result


def promote_network_edge(
    source_scope: ScopeRef | str,
    target_scope: ScopeRef | str,
    from_neuron: str,
    to_neuron: str,
    actor: Principal,
    *,
    network_id: str = "",
    target_network_id: str = "",
    weight: float = 0.5,
    reason: str = "",
    db_path: str | None = None,
    now: datetime | None = None,
) -> int:
    """Create one explicit cross-layer synapse; returns the synapse id or 0."""
    from agent_gateway.services.memory import network

    source = _coerce_scope(source_scope, actor)
    target = _coerce_scope(target_scope, actor)
    _authorize(source, target, actor)
    left = str(from_neuron or "").strip()
    right = str(to_neuron or "").strip()
    if not left or not right or left == right:
        raise ScopeError("invalid neurons for promotion", code="scope_invalid")
    stamp = (now or datetime.now()).isoformat()
    meta = {
        "promotion": True,
        "source_scope_id": source.scope_id,
        "target_scope_id": target.scope_id,
        "actor_user_id": actor.user_id,
        "actor_agent_id": actor.agent_id,
        "reason": reason,
    }
    with store.connect(db_path) as connection:
        scope_rows = dict(
            connection.execute(
                "SELECT neuron_id, scope_id FROM neurons WHERE neuron_id IN (?, ?)",
                (left, right),
            ).fetchall()
        )
        if (
            str(scope_rows.get(left) or "") != source.scope_id
            or str(scope_rows.get(right) or "") != target.scope_id
        ):
            raise _denied(
                "neurons do not belong to promotion scopes",
                source.scope_id,
                actor.tenant_id,
            )
        left_network = network._neuron_network(connection, left)
        right_network = network._neuron_network(connection, right)
        resolved_network = (
            target_network_id
            or right_network
            or network.network_id_for_scope(target.scope_id)
        )
        if left > right:
            left, right = right, left
        cursor = connection.execute(
            """
            INSERT INTO synapses
              (from_neuron, to_neuron, weight, base_weight, relation, directed,
               status, created_at, updated_at, metadata, network_id, scope_id,
               cross_scope)
            VALUES (?, ?, ?, ?, 'promotion', 0, 'active', ?, ?, ?, ?, ?, 1)
            ON CONFLICT(from_neuron, to_neuron) DO UPDATE SET
              weight=MAX(synapses.weight, excluded.weight),
              base_weight=MAX(synapses.base_weight, excluded.base_weight),
              metadata=json_patch(
                COALESCE(NULLIF(synapses.metadata, ''), '{}'),
                excluded.metadata
              ),
              updated_at=excluded.updated_at,
              network_id=excluded.network_id,
              scope_id=excluded.scope_id,
              cross_scope=1
            """,
            (
                left,
                right,
                float(weight),
                float(weight),
                stamp,
                stamp,
                json.dumps(meta, ensure_ascii=False, sort_keys=True),
                resolved_network,
                target.scope_id,
            ),
        )
        row = connection.execute(
            "SELECT synapse_id FROM synapses WHERE from_neuron=? AND to_neuron=?",
            (left, right),
        ).fetchone()
        audit = connection.execute(
            """
            INSERT INTO promotion_audit
              (source_scope_id, target_scope_id, source_node_id,
               target_node_id, actor_user_id, actor_agent_id, edge_type,
               reason, metadata, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'synapse', ?, ?, ?)
            """,
            (
                source.scope_id,
                target.scope_id,
                from_neuron,
                to_neuron,
                actor.user_id,
                actor.agent_id,
                reason,
                json.dumps(meta, ensure_ascii=False, sort_keys=True),
                stamp,
            ),
        )
        _ = audit.lastrowid, cursor.rowcount, left_network, network_id
    _event(
        Event.PROMOTION_COMPLETED,
        scope_id=source.scope_id,
        target_scope_id=target.scope_id,
        tenant_id=actor.tenant_id,
        count=1,
    )
    return int(row[0]) if row else 0
