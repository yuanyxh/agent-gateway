"""Quality-weighted retention for the controlled-forgetting pass."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.tenant import TenantContext

COMPLETENESS_FIELDS = ("tags", "episode_id", "type", "context")


@dataclass(frozen=True)
class RetentionSettings:
    access_count_cap: int
    recency_window_days: int
    high_days: int
    mid_days: int
    low_min_days: int
    low_max_days: int
    high_quality: float
    mid_quality: float

    @classmethod
    def from_config(cls, context: TenantContext) -> RetentionSettings:
        return cls(
            access_count_cap=int(
                config.yaml_value(
                    "memory.retention.accessCountCap", 10, context=context
                )
            ),
            recency_window_days=int(
                config.yaml_value(
                    "memory.retention.recencyWindowDays", 365, context=context
                )
            ),
            high_days=int(
                config.yaml_value("memory.retention.highDays", 365, context=context)
            ),
            mid_days=int(
                config.yaml_value("memory.retention.midDays", 180, context=context)
            ),
            low_min_days=int(
                config.yaml_value("memory.retention.lowMinDays", 30, context=context)
            ),
            low_max_days=int(
                config.yaml_value("memory.retention.lowMaxDays", 90, context=context)
            ),
            high_quality=float(
                config.yaml_value("memory.retention.highQuality", 0.7, context=context)
            ),
            mid_quality=float(
                config.yaml_value("memory.retention.midQuality", 0.5, context=context)
            ),
        )


def _settings(context: TenantContext | None) -> RetentionSettings:
    ctx = context if context is not None else TenantContext.default_local()
    return RetentionSettings.from_config(ctx)


def field(row: dict[str, Any], key: str, default: Any = None) -> Any:
    """Payload fields are flattened by mem0 but nested under metadata in places."""
    if key in row and row[key] not in (None, ""):
        return row[key]
    return (row.get("metadata") or {}).get(key, default)


def _days_ago(value: str, now: datetime) -> int | None:
    if not value:
        return None
    try:
        return max(0, (now - datetime.fromisoformat(str(value))).days)
    except (TypeError, ValueError):
        return None


def quality_score(
    row: dict[str, Any],
    now: datetime | None = None,
    context: TenantContext | None = None,
) -> float:
    now = now or datetime.now()
    settings = _settings(context)
    access = min(
        int(field(row, "access_count", 0) or 0) / settings.access_count_cap,
        1.0,
    )
    last = _days_ago(str(field(row, "last_accessed_at", "") or ""), now)
    recency = (
        0.0 if last is None else max(0.0, 1.0 - last / settings.recency_window_days)
    )
    present = sum(1 for key in COMPLETENESS_FIELDS if field(row, key))
    completeness = present / len(COMPLETENESS_FIELDS)
    return round((access + recency + completeness) / 3, 3)


def retention_days(quality: float, context: TenantContext | None = None) -> int:
    settings = _settings(context)
    if quality >= settings.high_quality:
        return settings.high_days
    if quality >= settings.mid_quality:
        return settings.mid_days
    span = settings.low_max_days - settings.low_min_days
    return int(
        settings.low_min_days
        + span * max(0.0, quality) / max(1e-9, settings.mid_quality)
    )


def last_touched(row: dict[str, Any]) -> str:
    return str(field(row, "last_accessed_at", "") or field(row, "created_at", "") or "")


def is_expired(
    row: dict[str, Any],
    now: datetime | None = None,
    context: TenantContext | None = None,
) -> bool:
    """Expired means untouched for longer than this memory's quality allows."""
    now = now or datetime.now()
    idle = _days_ago(last_touched(row), now)
    if idle is None:
        return False
    return idle >= retention_days(quality_score(row, now, context), context)
