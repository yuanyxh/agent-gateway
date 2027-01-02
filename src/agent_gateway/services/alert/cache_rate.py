"""Daily per-model cache rate statistics and alert sink."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from agent_gateway.core import config
from agent_gateway.core.identity import log_identity
from agent_gateway.core.l10n import t
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.alert.protocol import AlertEvent, AlertRegistry
from agent_gateway.services.proxy.usage_constants import db_path
from agent_gateway.services.storage.enterprise_sqlite import store_connection

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 60.0
_cache_lock = threading.Lock()
_cache: dict[
    tuple[str, str, str, str, float, int, float],
    tuple[float, dict[str, float | int | bool]],
] = {}


def _context(context: TenantContext | None) -> TenantContext:
    return (
        context
        if context is not None
        else current_tenant_context() or TenantContext.default_local()
    )


def daily_cache_stats(
    context: TenantContext | None = None,
    model: str = "",
    *,
    now: datetime | None = None,
    cached_only: bool = False,
) -> dict[str, float | int | bool]:
    """Return today's cache hit ratio in percent and whether the sample is stable."""
    ctx = _context(context)
    threshold = config.proxy_cache_alert_threshold_pct(ctx)
    result: dict[str, float | int | bool] = {
        "requests": 0,
        "rate": 0.0,
        "stable": False,
        "elapsed_minutes": 0.0,
        "threshold_pct": threshold,
    }
    if not model:
        return result
    min_requests = config.proxy_cache_alert_min_requests(ctx)
    warmup = config.proxy_cache_alert_warmup_minutes(ctx)
    moment = now or datetime.now(timezone.utc)
    day_key = moment.date().isoformat()
    key = (ctx.tenant_id, ctx.root, model, day_key, threshold, min_requests, warmup)
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and time.time() - cached[0] < _CACHE_TTL_SECONDS:
            return dict(cached[1])
    if cached_only:
        return result
    try:
        with store_connection(
            db_path(ctx), tenant_id=ctx.tenant_id, timeout=0.5
        ) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*),
                       COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_tokens), 0),
                       COALESCE(SUM(cache_read_tokens), 0),
                       MIN(timestamp)
                FROM api_usage
                WHERE timestamp >= date('now', 'start of day')
                  AND model = ?
                """,
                (model,),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - cache stats must not affect requests
        logger.warning(
            json.dumps(
                {
                    "msg": "cache_rate_query_failed",
                    "model": model,
                    "error": str(exc),
                    **log_identity(),
                }
            )
        )
        return result

    requests = int(row[0] or 0) if row else 0
    total = int(row[1] or 0) if row else 0
    cached_tokens = int(row[2] or 0) if row else 0
    first_seen = str(row[3] or "") if row else ""
    rate = (cached_tokens / total * 100.0) if total > 0 else 0.0
    elapsed = 0.0
    if first_seen:
        try:
            first_dt = datetime.fromisoformat(first_seen)
            if first_dt.tzinfo is None:
                first_dt = first_dt.replace(tzinfo=timezone.utc)
            elapsed = max(0.0, (moment - first_dt).total_seconds() / 60.0)
        except ValueError:
            elapsed = 0.0
    result = {
        "requests": requests,
        "rate": rate,
        "stable": requests >= min_requests and elapsed >= warmup,
        "elapsed_minutes": elapsed,
        "threshold_pct": threshold,
    }
    with _cache_lock:
        _cache[key] = (time.time(), dict(result))
    return result


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def cache_warning_text(
    context: TenantContext | None, model: str, lang: str = "zh-Hans"
) -> str | None:
    """Return the note suffix when today's stable cache rate is at or below the threshold."""
    ctx = _context(context)
    if not config.proxy_cache_alert_enabled(ctx) or not model:
        return None
    stats = daily_cache_stats(ctx, model, cached_only=True)
    if not stats["stable"]:
        return None
    threshold = float(stats["threshold_pct"])
    if float(stats["rate"]) > threshold:
        return None
    label = int(threshold) if threshold.is_integer() else threshold
    return t("proxy.note.cache_warning", lang=lang, threshold=label)


class CacheRateMonitor:
    """Evaluate cache rate after usage recording and emit one alert per cooldown window."""

    def __init__(self, registry: AlertRegistry) -> None:
        self._registry = registry

    def on_usage(self, context: TenantContext | None, model: str) -> AlertEvent | None:
        ctx = _context(context)
        if not config.proxy_cache_alert_enabled(ctx) or not model:
            return None
        stats = daily_cache_stats(ctx, model)
        if not stats["stable"]:
            return None
        threshold = float(stats["threshold_pct"])
        rate = float(stats["rate"])
        if rate > threshold:
            return None
        label = int(threshold) if threshold.is_integer() else threshold
        event = AlertEvent(
            kind="cache_rate_low",
            severity="warning",
            title=f"Low cache rate: {model}",
            body=f"Daily cache rate {rate:.1f}% <= {label}%",
            tenant_id=ctx.tenant_id,
            scope_id=ctx.user_id,
            model=model,
            metric="cache_rate_pct",
            dedup_key=(
                f"cache_rate_low:{ctx.tenant_id}:{model}:"
                f"{datetime.now(timezone.utc).date().isoformat()}"
            ),
        )
        return event if self._registry.emit(event) > 0 else None
