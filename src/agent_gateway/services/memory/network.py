"""Neuron, membership, synapse and activation storage for the memory network.

`neuron_members` and `memory_activation` are the single sources of truth;
`episode_id` in mem0 and graph metadata is a compatibility projection.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.services.memory import store

logger = setup_logging("server")


@dataclass(frozen=True)
class NetworkScope:
    tenant_id: str
    network_id: str
    scope_id: str
    parent_network_id: str = ""
    kind: str = "scope"

    @classmethod
    def for_scope(
        cls,
        tenant_id: str,
        scope_id: str,
        *,
        network_id: str = "",
        parent_network_id: str = "",
        kind: str = "scope",
    ) -> "NetworkScope":
        return cls(
            tenant_id=str(tenant_id or "local"),
            network_id=network_id or network_id_for_scope(scope_id),
            scope_id=scope_id,
            parent_network_id=parent_network_id,
            kind=kind,
        )


def network_id_for_scope(scope_id: str) -> str:
    text = str(scope_id or "").strip()
    return f"net:{text}" if text else "net:default"


def _current_tenant_id() -> str:
    from agent_gateway.core.tenant import current_tenant_context

    ctx = current_tenant_context()
    return str(ctx.tenant_id) if ctx is not None else "local"


def _current_scope_id(context: Any = None) -> str:
    from agent_gateway.core.scope import request_scope_id

    scope = request_scope_id(context)
    if scope:
        return scope
    if context is not None:
        return str(getattr(context, "user_id", "") or "") or "default"
    return "default"


def resolve_network_scope(
    network_scope: Any = None,
    *,
    context: Any = None,
) -> NetworkScope:
    if isinstance(network_scope, NetworkScope):
        return network_scope
    if (
        network_scope is not None
        and hasattr(network_scope, "scope_id")
        and hasattr(network_scope, "tenant_id")
    ):
        scope_id = str(getattr(network_scope, "scope_id"))
        return NetworkScope.for_scope(
            str(getattr(network_scope, "tenant_id")), scope_id
        )
    if isinstance(network_scope, dict):
        scope_id = str(network_scope.get("scope_id") or "")
        tenant_id = str(network_scope.get("tenant_id") or _current_tenant_id())
        return NetworkScope.for_scope(
            tenant_id,
            scope_id or _current_scope_id(context),
            network_id=str(network_scope.get("network_id") or ""),
            parent_network_id=str(network_scope.get("parent_network_id") or ""),
            kind=str(network_scope.get("kind") or "scope"),
        )
    if isinstance(network_scope, str) and network_scope:
        return NetworkScope.for_scope(_current_tenant_id(), network_scope)
    scope_id = _current_scope_id(context)
    return NetworkScope.for_scope(_current_tenant_id(), scope_id)


def _ensure_network_connection(
    connection: sqlite3.Connection,
    network_scope: NetworkScope,
) -> None:
    from agent_gateway.core.scope import legacy_unscoped_visible

    now = datetime.now().isoformat()
    connection.execute(
        """
        INSERT INTO networks
          (network_id, tenant_id, scope_id, parent_network_id, kind, status,
           config_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'active', '{}', ?, ?)
        ON CONFLICT(network_id) DO UPDATE SET
          tenant_id=excluded.tenant_id,
          scope_id=excluded.scope_id,
          parent_network_id=CASE WHEN excluded.parent_network_id != ''
            THEN excluded.parent_network_id ELSE networks.parent_network_id END,
          updated_at=excluded.updated_at
        """,
        (
            network_scope.network_id,
            network_scope.tenant_id,
            network_scope.scope_id,
            network_scope.parent_network_id,
            network_scope.kind,
            now,
            now,
        ),
    )
    allow_blank = legacy_unscoped_visible()
    for table in ("neurons", "synapses", "memory_activation", "activation_buffer"):
        scope_cond = "(scope_id=? OR scope_id='')" if allow_blank else "scope_id=?"
        connection.execute(
            f"UPDATE {table} SET network_id=? WHERE network_id='' AND {scope_cond}",
            (network_scope.network_id, network_scope.scope_id),
        )
    scope_cond = "(scope_id=? OR scope_id='')" if allow_blank else "scope_id=?"
    connection.execute(
        f"UPDATE replay_runs SET network_id=? WHERE network_id='' AND {scope_cond}",
        (network_scope.network_id, network_scope.scope_id),
    )


def _cross_scope_filter(
    *,
    alias: str = "",
    scope_filter: Any = None,
) -> tuple[str, list[Any]]:
    from agent_gateway.core.scope import current_scope_filter

    prefix = f"{alias}." if alias else ""
    filt = scope_filter if scope_filter is not None else current_scope_filter()
    if filt is None:
        return f"{prefix}cross_scope=1", []
    scopes = list(filt.readable_scope_ids)
    if not scopes:
        return "1=0", []
    marks = ",".join("?" for _ in scopes)
    return f"({prefix}cross_scope=1 AND {prefix}scope_id IN ({marks}))", scopes


def _network_filter(
    network_scope: NetworkScope | None,
    *,
    alias: str = "",
) -> tuple[str, list[Any]]:
    if network_scope is None:
        return "", []
    from agent_gateway.core.scope import legacy_unscoped_visible

    prefix = f"{alias}." if alias else ""
    network_col = f"{prefix}network_id"
    scope_col = f"{prefix}scope_id"
    parts = [f"{network_col}=?"]
    params: list[Any] = [network_scope.network_id]
    if legacy_unscoped_visible():
        parts.append(f"({network_col}='' AND ({scope_col}=? OR {scope_col}=''))")
    else:
        parts.append(f"({network_col}='' AND {scope_col}=?)")
    params.append(network_scope.scope_id)
    return f"({' OR '.join(parts)})", params


NEURON_FIELDS = (
    "neuron_id",
    "episode_id",
    "title",
    "summary",
    "centroid",
    "member_count",
    "tier",
    "status",
    "heat",
    "importance",
    "created_at",
    "updated_at",
    "metadata",
)
SYNAPSE_FIELDS = (
    "synapse_id",
    "from_neuron",
    "to_neuron",
    "weight",
    "base_weight",
    "relation",
    "directed",
    "status",
    "last_activated_at",
    "activation_count",
    "decay_rate",
    "reinforce_rate",
    "created_at",
    "updated_at",
    "metadata",
    "polarity",
    "stability",
    "kind",
    "inferred",
)
ACTIVATION_FIELDS = (
    "node_id",
    "strength",
    "tier",
    "last_activated_at",
    "activation_count",
    "tier_changed_at",
    "purge_after",
    "metadata",
)
ACTIVATION_PATCH_KEYS = ACTIVATION_FIELDS[1:]
TIERS = ("active", "warm", "archive", "trash")


def _now(now: datetime | str | None = None) -> str:
    if isinstance(now, datetime):
        return now.isoformat()
    return str(now or datetime.now().isoformat())


def _payload(value: dict[str, Any] | None) -> str:
    return json.dumps(value or {}, ensure_ascii=False, sort_keys=True)


def _metadata(raw: Any) -> dict[str, Any]:
    try:
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


def encode_centroid(values: Any) -> bytes:
    if values is None:
        return b""
    return np.asarray(values, dtype=np.float32).reshape(-1).tobytes()


def decode_centroid(raw: bytes | None) -> list[float]:
    if not raw:
        return []
    return np.frombuffer(raw, dtype=np.float32).tolist()


def _decode_neuron(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    neuron = dict(zip(NEURON_FIELDS, tuple(row)))
    neuron["metadata"] = _metadata(neuron.get("metadata"))
    neuron["centroid"] = decode_centroid(neuron.get("centroid"))
    return neuron


def _decode_synapse(row: Any) -> dict[str, Any]:
    link = dict(zip(SYNAPSE_FIELDS, tuple(row)))
    link["metadata"] = _metadata(link.get("metadata"))
    return link


_NEURON_INSERT_COLUMNS = (
    "(neuron_id, episode_id, title, summary, centroid, member_count, "
    "tier, status, heat, importance, created_at, updated_at, metadata, scope_id, "
    "network_id)"
)
_NEURON_INSERT_VALUES = "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"


def _request_scope() -> str:
    from agent_gateway.core.scope import request_scope_id

    return request_scope_id()


def _node_scope(connection: Any, node_id: str) -> str:
    row = connection.execute(
        "SELECT owner_scope_id, visibility_scope_id FROM memory_nodes WHERE node_id=?",
        (node_id,),
    ).fetchone()
    if row is None:
        return ""
    return str(row[0] or "") or str(row[1] or "")


def _neuron_scope(connection: Any, neuron_id: str) -> str:
    row = connection.execute(
        "SELECT scope_id FROM neurons WHERE neuron_id=?", (neuron_id,)
    ).fetchone()
    if row is not None and str(row[0] or ""):
        return str(row[0])
    return _request_scope()


def _neuron_network(connection: Any, neuron_id: str) -> str:
    row = connection.execute(
        "SELECT network_id FROM neurons WHERE neuron_id=?", (neuron_id,)
    ).fetchone()
    return str(row[0] or "") if row else ""


def _neuron_params(neuron: dict[str, Any]) -> tuple[Any, ...] | None:
    neuron_id = str(neuron.get("neuron_id") or "").strip()
    if not neuron_id:
        return None
    now = datetime.now().isoformat()
    centroid = neuron.get("centroid")
    if isinstance(centroid, (list, tuple)):
        centroid = encode_centroid(centroid)
    scope_id = str(neuron.get("scope_id") or "") or _request_scope()
    network_id = str(neuron.get("network_id") or "").strip() or network_id_for_scope(
        scope_id
    )
    return (
        neuron_id,
        str(neuron.get("episode_id") or "").strip() or None,
        str(neuron.get("title") or ""),
        str(neuron.get("summary") or ""),
        centroid,
        int(neuron.get("member_count") or 0),
        str(neuron.get("tier") or "active"),
        str(neuron.get("status") or "active"),
        float(neuron.get("heat") or 0.0),
        float(neuron.get("importance") or 0.0),
        str(neuron.get("created_at") or now),
        now,
        _payload(neuron.get("metadata")),
        scope_id,
        network_id,
    )


def upsert_neuron(neuron: dict[str, Any], db_path: str | None = None) -> bool:
    params = _neuron_params(neuron)
    if params is None:
        return False
    with store.connect(db_path) as connection:
        scope_id = str(neuron.get("scope_id") or "") or _request_scope()
        network_id = str(
            neuron.get("network_id") or ""
        ).strip() or network_id_for_scope(scope_id)
        _ensure_network_connection(
            connection,
            NetworkScope.for_scope(
                _current_tenant_id(), scope_id, network_id=network_id
            ),
        )
        connection.execute(
            f"""
            INSERT INTO neurons
              {_NEURON_INSERT_COLUMNS}
            VALUES {_NEURON_INSERT_VALUES}
            ON CONFLICT(neuron_id) DO UPDATE SET
              episode_id=excluded.episode_id,
              title=excluded.title,
              summary=excluded.summary,
              centroid=excluded.centroid,
              member_count=excluded.member_count,
              tier=excluded.tier,
              status=excluded.status,
              heat=excluded.heat,
              importance=excluded.importance,
              updated_at=excluded.updated_at,
              metadata=excluded.metadata,
              scope_id=CASE WHEN excluded.scope_id != ''
                THEN excluded.scope_id ELSE neurons.scope_id END,
              network_id=CASE WHEN excluded.network_id != ''
                THEN excluded.network_id ELSE neurons.network_id END
            """,
            params,
        )
    return True


def set_neuron_sparse(
    neuron_id: str,
    code: bytes,
    context: str,
    db_path: str | None = None,
) -> bool:
    if not neuron_id:
        return False
    with store.connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE neurons SET sparse_code=?, context_key=?, updated_at=? "
            "WHERE neuron_id=?",
            (code, context, datetime.now().isoformat(), neuron_id),
        )
    return cursor.rowcount > 0


def neuron_sparse(
    neuron_id: str, db_path: str | None = None
) -> tuple[bytes | None, str]:
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT sparse_code, context_key FROM neurons WHERE neuron_id=?",
            (neuron_id,),
        ).fetchone()
    if row is None:
        return None, ""
    return row[0], str(row[1] or "")


def ensure_neuron(neuron: dict[str, Any], db_path: str | None = None) -> bool:
    params = _neuron_params(neuron)
    if params is None:
        return False
    with store.connect(db_path) as connection:
        scope_id = str(neuron.get("scope_id") or "") or _request_scope()
        network_id = str(
            neuron.get("network_id") or ""
        ).strip() or network_id_for_scope(scope_id)
        _ensure_network_connection(
            connection,
            NetworkScope.for_scope(
                _current_tenant_id(), scope_id, network_id=network_id
            ),
        )
        cursor = connection.execute(
            f"""
            INSERT OR IGNORE INTO neurons
              {_NEURON_INSERT_COLUMNS}
            VALUES {_NEURON_INSERT_VALUES}
            """,
            params,
        )
    return cursor.rowcount > 0


def membership_map(db_path: str | None = None) -> dict[str, str]:
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT memory_id, neuron_id FROM neuron_members"
        ).fetchall()
    return {str(memory_id): str(neuron_id) for memory_id, neuron_id in rows}


def get_neuron(neuron_id: str, db_path: str | None = None) -> dict[str, Any] | None:
    with store.connect(db_path) as connection:
        row = connection.execute(
            f"SELECT {', '.join(NEURON_FIELDS)} FROM neurons WHERE neuron_id=?",
            (neuron_id,),
        ).fetchone()
    return _decode_neuron(row)


def list_neurons(
    *,
    tier: str = "",
    status: str = "",
    limit: int = 500,
    offset: int = 0,
    db_path: str | None = None,
    network_scope: NetworkScope | None = None,
) -> list[dict[str, Any]]:
    sql = f"SELECT {', '.join(NEURON_FIELDS)} FROM neurons WHERE 1=1"
    params: list[object] = []
    scope = network_scope or resolve_network_scope()
    clause, scope_params = _network_filter(scope)
    if clause:
        sql += f" AND {clause}"
        params.extend(scope_params)
    if tier:
        sql += " AND tier=?"
        params.append(tier)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY updated_at DESC, neuron_id LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    with store.connect(db_path) as connection:
        rows = connection.execute(sql, params).fetchall()
    return [n for n in (_decode_neuron(row) for row in rows) if n]


def upsert_member(
    neuron_id: str,
    memory_id: str,
    *,
    layer: str = "hot",
    weight: float = 1.0,
    role: str = "member",
    joined_at: str = "",
    db_path: str | None = None,
) -> bool:
    if not neuron_id or not memory_id:
        return False
    with store.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO neuron_members
              (neuron_id, memory_id, layer, weight, role, joined_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(neuron_id, memory_id) DO UPDATE SET
              layer=excluded.layer,
              weight=excluded.weight,
              role=excluded.role
            """,
            (
                neuron_id,
                memory_id,
                layer,
                float(weight),
                role,
                joined_at or datetime.now().isoformat(),
            ),
        )
    return True


def remove_member(
    memory_id: str,
    *,
    neuron_id: str = "",
    db_path: str | None = None,
) -> int:
    sql = "DELETE FROM neuron_members WHERE memory_id=?"
    params: list[object] = [memory_id]
    if neuron_id:
        sql += " AND neuron_id=?"
        params.append(neuron_id)
    with store.connect(db_path) as connection:
        return connection.execute(sql, params).rowcount


_MEMBER_FIELDS = (
    "n.node_id, n.layer, n.status, n.title, n.type, n.source_file, "
    "n.created_at, n.metadata, m.layer, m.weight, m.role"
)


def _decode_member(row: Any) -> dict[str, Any]:
    return {
        "node_id": row[0],
        "layer": row[1],
        "status": row[2],
        "title": row[3],
        "type": row[4],
        "source_file": row[5],
        "created_at": row[6],
        "metadata": _metadata(row[7]),
        "member_layer": row[8],
        "member_weight": _float(row[9], 1.0),
        "member_role": row[10],
    }


def members_of(
    neuron_id: str, *, limit: int = 200, db_path: str | None = None
) -> list[dict[str, Any]]:
    if not neuron_id:
        return []
    with store.connect(db_path, readonly=True) as connection:
        rows = connection.execute(
            f"""
            SELECT {_MEMBER_FIELDS}
            FROM neuron_members m
            JOIN memory_nodes n ON n.node_id=m.memory_id
            WHERE m.neuron_id=?
            ORDER BY m.weight DESC, n.node_id
            LIMIT ?
            """,
            (neuron_id, limit),
        ).fetchall()
    return [_decode_member(row) for row in rows]


def members_of_many(
    neuron_ids: list[str],
    *,
    limit: int = 5,
    db_path: str | None = None,
    readonly: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """One query for many neurons; avoids a connection per expanded neuron."""
    ids = sorted({str(value) for value in neuron_ids if value})
    out: dict[str, list[dict[str, Any]]] = {value: [] for value in ids}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    with store.connect(db_path, readonly=readonly) as connection:
        rows = connection.execute(
            f"""
            SELECT * FROM (
              SELECT {_MEMBER_FIELDS}, m.neuron_id,
                     ROW_NUMBER() OVER (
                       PARTITION BY m.neuron_id ORDER BY m.weight DESC, n.node_id
                     ) AS _rank
              FROM neuron_members m
              JOIN memory_nodes n ON n.node_id=m.memory_id
              WHERE m.neuron_id IN ({marks})
            ) WHERE _rank<=?
            """,
            (*ids, limit),
        ).fetchall()
    for row in rows:
        out.setdefault(str(row[11]), []).append(_decode_member(row[:11]))
    return out


def neuron_of(memory_id: str, db_path: str | None = None) -> str:
    if not memory_id:
        return ""
    with store.connect(db_path, readonly=True) as connection:
        row = connection.execute(
            "SELECT neuron_id FROM neuron_members WHERE memory_id=? "
            "ORDER BY weight DESC, neuron_id LIMIT 1",
            (memory_id,),
        ).fetchone()
    return str(row[0]) if row else ""


def neuron_of_many(memory_ids: list[str], db_path: str | None = None) -> dict[str, str]:
    """Resolve the best neuron for many memory ids in one read-only connection."""
    ids = [str(value) for value in dict.fromkeys(memory_ids) if value]
    if not ids:
        return {}
    out: dict[str, str] = {}
    with store.connect(db_path, readonly=True) as connection:
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            marks = ",".join("?" * len(batch))
            rows = connection.execute(
                f"SELECT memory_id, neuron_id FROM ("
                f"SELECT memory_id, neuron_id, ROW_NUMBER() OVER ("
                f"PARTITION BY memory_id ORDER BY weight DESC, neuron_id"
                f") AS _rank FROM neuron_members WHERE memory_id IN ({marks})"
                f") WHERE _rank=1",
                batch,
            ).fetchall()
            for memory_id, neuron_id in rows:
                out[str(memory_id)] = str(neuron_id)
    return out


def refresh_neuron_counts(neuron_id: str = "", db_path: str | None = None) -> int:
    with store.connect(db_path) as connection:
        if neuron_id:
            cursor = connection.execute(
                "UPDATE neurons SET member_count=("
                "SELECT COUNT(*) FROM neuron_members m WHERE m.neuron_id=neurons.neuron_id"
                ") WHERE neuron_id=?",
                (neuron_id,),
            )
            return cursor.rowcount
        cursor = connection.execute(
            "UPDATE neurons SET member_count=("
            "SELECT COUNT(*) FROM neuron_members m WHERE m.neuron_id=neurons.neuron_id)"
        )
        return cursor.rowcount


def refresh_importance(db_path: str | None = None) -> int:
    """Aggregate member importance (1-10) into a 0-1 neuron score."""
    with store.connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE neurons SET importance=COALESCE(("
            "SELECT MIN(1.0, AVG(CAST(COALESCE("
            "json_extract(n.metadata, '$.importance'), 5) AS REAL)) / 10.0) "
            "FROM neuron_members m JOIN memory_nodes n ON n.node_id=m.memory_id "
            "WHERE m.neuron_id=neurons.neuron_id), 0.0)"
        )
        return cursor.rowcount


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def upsert_synapse(link: dict[str, Any], db_path: str | None = None) -> bool:
    left = str(link.get("from_neuron") or "").strip()
    right = str(link.get("to_neuron") or "").strip()
    if not left or not right or left == right:
        return False
    directed = bool(link.get("directed", False))
    if not directed and right < left:
        left, right = right, left
    weight = _float(link.get("weight"), 0.0)
    now = datetime.now().isoformat()
    with store.connect(db_path) as connection:
        left_scope = _neuron_scope(connection, left)
        right_scope = _neuron_scope(connection, right)
        left_network = _neuron_network(connection, left)
        right_network = _neuron_network(connection, right)
        cross_scope = bool(link.get("cross_scope", False))
        if left_scope and right_scope and left_scope != right_scope:
            if not cross_scope:
                logger.warning(
                    "[memory-network] rejected cross-scope synapse %s -> %s",
                    left,
                    right,
                )
                return False
            cross_scope = True
        if (
            left_network
            and right_network
            and left_network != right_network
            and not cross_scope
        ):
            return False
        scope_id = (
            str(link.get("scope_id") or "")
            or left_scope
            or right_scope
            or _request_scope()
        )
        network_id = (
            str(link.get("network_id") or "").strip()
            or left_network
            or right_network
            or network_id_for_scope(scope_id)
        )
        _ensure_network_connection(
            connection,
            NetworkScope.for_scope(
                _current_tenant_id(), scope_id, network_id=network_id
            ),
        )
        connection.execute(
            """
            INSERT INTO synapses
              (from_neuron, to_neuron, weight, base_weight, relation, directed,
               status, last_activated_at, activation_count, decay_rate,
               reinforce_rate, created_at, updated_at, metadata, scope_id,
               network_id, cross_scope)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(from_neuron, to_neuron) DO UPDATE SET
              weight=MAX(synapses.weight, excluded.weight),
              base_weight=MAX(synapses.base_weight, excluded.base_weight),
              relation=excluded.relation,
              status=excluded.status,
              updated_at=excluded.updated_at,
              metadata=json_patch(
                COALESCE(NULLIF(synapses.metadata, ''), '{}'),
                excluded.metadata
              ),
              scope_id=CASE WHEN excluded.scope_id != ''
                THEN excluded.scope_id ELSE synapses.scope_id END,
              network_id=CASE WHEN excluded.network_id != ''
                THEN excluded.network_id ELSE synapses.network_id END,
              cross_scope=MAX(synapses.cross_scope, excluded.cross_scope)
            """,
            (
                left,
                right,
                weight,
                _float(link.get("base_weight"), weight),
                str(link.get("relation") or ""),
                int(directed),
                str(link.get("status") or "active"),
                link.get("last_activated_at"),
                int(link.get("activation_count") or 0),
                _float(link.get("decay_rate"), 0.0),
                _float(link.get("reinforce_rate"), 0.0),
                str(link.get("created_at") or now),
                now,
                _payload(link.get("metadata")),
                scope_id,
                network_id,
                int(cross_scope),
            ),
        )
    return True


def synapses_of(
    neuron_id: str,
    *,
    min_weight: float = 0.0,
    limit: int = 20,
    status: str = "active",
    db_path: str | None = None,
    network_scope: NetworkScope | None = None,
    allow_cross_scope: bool = True,
) -> list[dict[str, Any]]:
    if not neuron_id:
        return []
    scope = network_scope or resolve_network_scope()
    clause, scope_params = _network_filter(scope)
    sql = (
        f"SELECT {', '.join(SYNAPSE_FIELDS)} FROM synapses "
        "WHERE (from_neuron=? OR to_neuron=?) AND weight>=?"
    )
    params: list[object] = [neuron_id, neuron_id, min_weight]
    if clause:
        if allow_cross_scope:
            cross_sql, cross_params = _cross_scope_filter()
            sql += f" AND ({clause} OR ({cross_sql}))"
            params.extend(scope_params)
            params.extend(cross_params)
        else:
            sql += f" AND {clause}"
            params.extend(scope_params)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY weight DESC, synapse_id LIMIT ?"
    params.append(limit)
    with store.connect(db_path) as connection:
        rows = connection.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        link = _decode_synapse(row)
        link["other"] = (
            link["to_neuron"]
            if link["from_neuron"] == neuron_id
            else link["from_neuron"]
        )
        out.append(link)
    return out


def synapses_of_many(
    neuron_ids: list[str],
    *,
    min_weight: float = 0.0,
    limit: int = 8,
    db_path: str | None = None,
    network_scope: NetworkScope | None = None,
    allow_cross_scope: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """One query for many neurons; avoids a connection per frontier neuron."""
    ids = sorted({str(value) for value in neuron_ids if value})
    out: dict[str, list[dict[str, Any]]] = {value: [] for value in ids}
    if not ids:
        return out
    scope = network_scope or resolve_network_scope()
    clause, scope_params = _network_filter(scope)
    if clause and allow_cross_scope:
        cross_sql, cross_params = _cross_scope_filter()
        network_sql = f" AND ({clause} OR ({cross_sql}))"
        scope_params = [*scope_params, *cross_params]
    else:
        network_sql = f" AND {clause}" if clause else ""
    marks = ",".join("?" * len(ids))
    fields = ", ".join(SYNAPSE_FIELDS)
    with store.connect(db_path, readonly=True) as connection:
        rows = connection.execute(
            f"""
            SELECT * FROM (
              SELECT {fields}, from_neuron AS _neuron, to_neuron AS _other,
                     ROW_NUMBER() OVER (
                       PARTITION BY from_neuron ORDER BY weight DESC, synapse_id
                     ) AS _rank, 1 AS _direction
              FROM synapses
              WHERE status='active' AND weight>=? AND from_neuron IN ({marks})
              {network_sql}
              UNION ALL
              SELECT {fields}, to_neuron AS _neuron, from_neuron AS _other,
                     ROW_NUMBER() OVER (
                       PARTITION BY to_neuron ORDER BY weight DESC, synapse_id
                     ) AS _rank, 0 AS _direction
              FROM synapses
              WHERE status='active' AND weight>=? AND to_neuron IN ({marks})
              {network_sql}
            ) WHERE _rank<=?
            ORDER BY _neuron, _direction DESC, _rank
            """,
            (
                min_weight,
                *ids,
                *scope_params,
                min_weight,
                *ids,
                *scope_params,
                limit,
            ),
        ).fetchall()
    for row in rows:
        link = _decode_synapse(row[: len(SYNAPSE_FIELDS)])
        link["other"] = str(row[len(SYNAPSE_FIELDS) + 1])
        out.setdefault(str(row[len(SYNAPSE_FIELDS)]), []).append(link)
    return out


def get_activation(node_id: str, db_path: str | None = None) -> dict[str, Any] | None:
    with store.connect(db_path) as connection:
        row = connection.execute(
            f"SELECT {', '.join(ACTIVATION_FIELDS)} FROM memory_activation "
            "WHERE node_id=?",
            (node_id,),
        ).fetchone()
    if row is None:
        return None
    activation = dict(zip(ACTIVATION_FIELDS, tuple(row)))
    activation["metadata"] = _metadata(activation.get("metadata"))
    return activation


def upsert_activation(
    node_id: str, patch: dict[str, Any], db_path: str | None = None
) -> bool:
    if not node_id:
        return False
    current = get_activation(node_id, db_path=db_path) or {
        "node_id": node_id,
        "strength": 0.0,
        "tier": "active",
        "last_activated_at": None,
        "activation_count": 0,
        "tier_changed_at": None,
        "purge_after": None,
        "metadata": {},
    }
    for key in ACTIVATION_PATCH_KEYS:
        if key in patch:
            current[key] = patch[key]
    with store.connect(db_path) as connection:
        scope_id = _node_scope(connection, node_id) or _request_scope()
        row = connection.execute(
            "SELECT n.network_id FROM neuron_members m "
            "JOIN neurons n ON n.neuron_id=m.neuron_id "
            "WHERE m.memory_id=? LIMIT 1",
            (node_id,),
        ).fetchone()
        network_id = (
            str(patch.get("network_id") or "")
            or (str(row[0] or "") if row else "")
            or network_id_for_scope(scope_id)
        )
        connection.execute(
            """
            INSERT INTO memory_activation
              (node_id, strength, tier, last_activated_at, activation_count,
               tier_changed_at, purge_after, metadata, scope_id, network_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
              strength=excluded.strength,
              tier=excluded.tier,
              last_activated_at=excluded.last_activated_at,
              activation_count=excluded.activation_count,
              tier_changed_at=excluded.tier_changed_at,
              purge_after=excluded.purge_after,
              metadata=excluded.metadata,
              scope_id=CASE WHEN excluded.scope_id != ''
                THEN excluded.scope_id ELSE memory_activation.scope_id END,
              network_id=CASE WHEN excluded.network_id != ''
                THEN excluded.network_id ELSE memory_activation.network_id END
            """,
            (
                node_id,
                _float(current.get("strength"), 0.0),
                str(current.get("tier") or "active"),
                current.get("last_activated_at"),
                int(current.get("activation_count") or 0),
                current.get("tier_changed_at"),
                current.get("purge_after"),
                _payload(current.get("metadata")),
                scope_id,
                network_id,
            ),
        )
    return True


def activations(
    node_ids: list[str], db_path: str | None = None
) -> dict[str, dict[str, Any]]:
    ids = [node_id for node_id in dict.fromkeys(node_ids) if node_id]
    if not ids:
        return {}
    out: dict[str, dict[str, Any]] = {}
    with store.connect(db_path, readonly=True) as connection:
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = connection.execute(
                f"SELECT {', '.join(ACTIVATION_FIELDS)} FROM memory_activation "
                f"WHERE node_id IN ({placeholders})",
                batch,
            ).fetchall()
            for row in rows:
                activation = dict(zip(ACTIVATION_FIELDS, tuple(row)))
                activation["metadata"] = _metadata(activation.get("metadata"))
                out[str(activation["node_id"])] = activation
    return out


def batch_set_tiers(
    updates: list[tuple[str, str, str | None, str]],
    db_path: str | None = None,
) -> int:
    if not updates:
        return 0
    rows = [
        (tier, purge_after, changed_at, node_id)
        for node_id, tier, purge_after, changed_at in updates
    ]
    with store.connect(db_path) as connection:
        connection.executemany(
            "UPDATE memory_activation SET tier=?, purge_after=?, tier_changed_at=? "
            "WHERE node_id=?",
            rows,
        )
    return len(rows)


def tier_counts(db_path: str | None = None) -> dict[str, int]:
    counts = {tier: 0 for tier in TIERS}
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT tier, COUNT(*) FROM memory_activation GROUP BY tier"
        ).fetchall()
    for tier, value in rows:
        counts[str(tier)] = int(value)
    return counts


def stats(db_path: str | None = None) -> dict[str, Any]:
    with store.connect(db_path) as connection:
        neurons = int(connection.execute("SELECT COUNT(*) FROM neurons").fetchone()[0])
        synapses = int(
            connection.execute(
                "SELECT COUNT(*) FROM synapses WHERE status='active'"
            ).fetchone()[0]
        )
        tiers = {tier: 0 for tier in TIERS}
        for tier, value in connection.execute(
            "SELECT tier, COUNT(*) FROM memory_activation GROUP BY tier"
        ):
            tiers[str(tier)] = int(value)
        orphan_members = int(
            connection.execute(
                "SELECT COUNT(*) FROM neuron_members WHERE memory_id NOT IN "
                "(SELECT node_id FROM memory_nodes) OR neuron_id NOT IN "
                "(SELECT neuron_id FROM neurons)"
            ).fetchone()[0]
        )
        degrees = [
            int(row[0])
            for row in connection.execute(
                "SELECT COUNT(*) FROM ("
                "SELECT from_neuron AS neuron_id FROM synapses WHERE status='active' "
                "UNION ALL SELECT to_neuron FROM synapses WHERE status='active') "
                "GROUP BY neuron_id"
            )
        ]
    degrees.sort()
    p95 = degrees[max(0, int(len(degrees) * 0.95) - 1)] if degrees else 0
    return {
        "neurons": neurons,
        "synapses": synapses,
        "tiers": tiers,
        "orphan_members": orphan_members,
        "degree_p95": p95,
    }


def get_meta(key: str, db_path: str | None = None) -> str:
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT value FROM network_meta WHERE key=?", (key,)
        ).fetchone()
    return str(row[0]) if row else ""


def set_meta(key: str, value: str, db_path: str | None = None) -> bool:
    if not key:
        return False
    with store.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO network_meta (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value=excluded.value,
              updated_at=excluded.updated_at
            """,
            (key, value, datetime.now().isoformat()),
        )
    return True


EMBEDDER_TAG_KEY = "embedder_tag"


def verify_embedder_tag(
    identity: str, dims: int, db_path: str | None = None
) -> tuple[str, bool]:
    """Report whether stored centroids share the active model space.

    Legacy databases without a tag are accepted only when every existing centroid
    already has the active model's dimension; claiming the tag is the caller's job
    after centroids are validated or persisted.
    """
    stored = get_meta(EMBEDDER_TAG_KEY, db_path)
    if stored:
        if stored == identity:
            return stored, True
        if ":" not in stored and stored == identity.split(":")[0]:
            return stored, True
        return stored, False
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT centroid FROM neurons WHERE centroid IS NOT NULL"
        ).fetchall()
    legacy_dims = sorted({len(decode_centroid(row[0])) for row in rows})
    if legacy_dims and legacy_dims != [dims]:
        listed = ",".join(str(value) for value in legacy_dims)
        return f"untagged:dims={listed}", False
    return identity, True
