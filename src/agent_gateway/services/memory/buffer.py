"""Working-memory buffer: recent activations with a short half-life."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import store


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
) -> int:
    now = now or datetime.now()
    settings = _settings(context)
    written = 0
    with store.connect(db_path) as connection:
        for item in items:
            neuron_id = str(item.get("neuron_id") or "")
            activation = float(item.get("activation") or 0.0)
            if not neuron_id or activation <= 0:
                continue
            connection.execute(
                "INSERT INTO activation_buffer (neuron_id, activation, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(neuron_id) DO UPDATE SET "
                "activation=MAX(activation_buffer.activation, excluded.activation), "
                "updated_at=excluded.updated_at",
                (neuron_id, min(1.0, activation), now.isoformat()),
            )
            written += 1
        _trim(connection, now, settings)
    return written


def _trim(
    connection: sqlite3.Connection, now: datetime, settings: BufferSettings
) -> int:
    cutoff = (now - timedelta(minutes=settings.ttl_minutes)).isoformat()
    removed = connection.execute(
        "DELETE FROM activation_buffer WHERE updated_at < ?", (cutoff,)
    ).rowcount
    total = connection.execute("SELECT COUNT(*) FROM activation_buffer").fetchone()[0]
    if total > settings.max_rows:
        removed += connection.execute(
            "DELETE FROM activation_buffer WHERE neuron_id IN ("
            "SELECT neuron_id FROM activation_buffer "
            "ORDER BY activation ASC, updated_at ASC LIMIT ?)",
            (total - settings.max_rows,),
        ).rowcount
    return removed


def read(
    *,
    now: datetime | None = None,
    limit: int | None = None,
    db_path: str | None = None,
    context: TenantContext | None = None,
) -> dict[str, float]:
    now = now or datetime.now()
    settings = _settings(context)
    resolved_limit = settings.max_rows if limit is None else limit
    with store.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT neuron_id, activation, updated_at FROM activation_buffer"
        ).fetchall()
    out = {}
    for neuron_id, activation, updated_at in rows:
        value = decayed(activation, updated_at, now, context)
        if value > settings.keep:
            out[str(neuron_id)] = round(value, 4)
    ordered = sorted(out.items(), key=lambda item: -item[1])
    return dict(ordered[:resolved_limit])  # overfit-allow: 有界读取
