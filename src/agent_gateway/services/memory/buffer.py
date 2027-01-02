"""Working-memory buffer: recent activations with a short half-life."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import network, store

logger = setup_logging("server")


@dataclass(frozen=True)
class BufferSettings:
    ttl_minutes: int
    decay_per_5min: float
    max_rows: int
    keep: float

    @classmethod
    def from_config(cls, context: TenantContext) -> BufferSettings:
        return cls(
            ttl_minutes=int(
                config.yaml_value("memory.buffer.ttlMinutes", 30, context=context)
            ),
            decay_per_5min=float(
                config.yaml_value("memory.buffer.decayPer5Min", 0.9, context=context)
            ),
            max_rows=int(
                config.yaml_value("memory.buffer.maxRows", 200, context=context)
            ),
            keep=float(config.yaml_value("memory.buffer.keep", 0.01, context=context)),
        )


def _settings(context: TenantContext | None) -> BufferSettings:
    ctx = context if context is not None else TenantContext.default_local()
    return BufferSettings.from_config(ctx)


def _lock_timeout(context: TenantContext | None) -> float:
    ctx = context if context is not None else TenantContext.default_local()
    return config.cfg_float(
        "memory.buffer.writebackLockTimeoutSeconds", 2.0, context=ctx
    )


def _parse(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def decayed(
    activation: float,
    updated_at: object,
    now: datetime,
    context: TenantContext | None = None,
) -> float:
    settings = _settings(context)
    parsed = _parse(updated_at)
    if parsed is None:
        return 0.0
    age = (now - parsed).total_seconds() / 60
    if age < 0 or age > settings.ttl_minutes:
        return 0.0
    return max(0.0, float(activation) * (settings.decay_per_5min ** (age / 5)))


def writeback(
    items: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> int:
    now = now or datetime.now()
    settings = _settings(context)
    scope = network.resolve_network_scope(network_scope, context=context)
    written = 0
    try:
        with store.connect(db_path, timeout=_lock_timeout(context)) as connection:
            network._ensure_network_connection(connection, scope)
            for item in items:
                neuron_id = str(item.get("neuron_id") or "")
                activation = float(item.get("activation") or 0.0)
                if not neuron_id or activation <= 0:
                    continue
                connection.execute(
                    "INSERT INTO activation_buffer (neuron_id, activation, updated_at, "
                    "scope_id, network_id) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(neuron_id) DO UPDATE SET "
                    "activation=MAX(activation_buffer.activation, excluded.activation), "
                    "updated_at=excluded.updated_at",
                    (
                        neuron_id,
                        min(1.0, activation),
                        now.isoformat(),
                        scope.scope_id,
                        scope.network_id,
                    ),
                )
                written += 1
            _trim(connection, now, settings, scope)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise
        logger.warning(
            f"[memory] activation_buffer writeback skipped after lock wait: {exc}"
        )
        return 0
    return written


def _trim(
    connection: sqlite3.Connection,
    now: datetime,
    settings: BufferSettings,
    network_scope: network.NetworkScope | None = None,
) -> int:
    cutoff = (now - timedelta(minutes=settings.ttl_minutes)).isoformat()
    clause, clause_params = network._network_filter(network_scope)
    network_sql = f" AND {clause}" if clause else ""
    removed = connection.execute(
        f"DELETE FROM activation_buffer WHERE updated_at < ?{network_sql}",
        (cutoff, *clause_params),
    ).rowcount
    total = connection.execute(
        f"SELECT COUNT(*) FROM activation_buffer WHERE 1=1{network_sql}",
        clause_params,
    ).fetchone()[0]
    if total > settings.max_rows:
        removed += connection.execute(
            "DELETE FROM activation_buffer WHERE neuron_id IN ("
            "SELECT neuron_id FROM activation_buffer "
            f"WHERE 1=1{network_sql} "
            "ORDER BY activation ASC, updated_at ASC LIMIT ?)",
            (*clause_params, total - settings.max_rows),
        ).rowcount
    return removed


def read(
    *,
    now: datetime | None = None,
    limit: int | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
    network_scope: network.NetworkScope | None = None,
) -> dict[str, float]:
    now = now or datetime.now()
    settings = _settings(context)
    scope = network.resolve_network_scope(network_scope, context=context)
    clause, clause_params = network._network_filter(scope)
    network_sql = f" AND {clause}" if clause else ""
    resolved_limit = settings.max_rows if limit is None else limit
    with store.connect(db_path, readonly=True) as connection:
        rows = connection.execute(
            "SELECT neuron_id, activation, updated_at FROM activation_buffer "
            f"WHERE 1=1{network_sql}",
            clause_params,
        ).fetchall()
    out = {}
    for neuron_id, activation, updated_at in rows:
        value = decayed(activation, updated_at, now, context)
        if value > settings.keep:
            out[str(neuron_id)] = round(value, 4)
    ordered = sorted(out.items(), key=lambda item: -item[1])
    return dict(ordered[:resolved_limit])  # overfit-allow: 有界读取
