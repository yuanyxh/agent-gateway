"""Daily usage aggregation and computed cost for token-proxy usage rows."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_gateway.core import storage
from agent_gateway.core.db import connect_readonly
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.platform import system_timezone
from agent_gateway.core.principal import Principal, ScopeFilter
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.classifier.models import (
    LOCAL_CLASSIFIER_MODEL,
    LOCAL_CLASSIFIER_ROUTE_REASON,
)
from agent_gateway.services.usage.pricing import (
    FormulaError,
    PricingConfig,
    cost_for_model,
    format_amount,
    load_pricing_config,
)
from agent_gateway.services.usage.scope import usage_scope_sql

logger = setup_logging("token_proxy", json_format=True)


def _usage_db_path(context: TenantContext | None = None) -> str:
    if context is not None:
        return os.path.join(context.root, storage.TOKEN_USAGE_DB)
    bound = current_tenant_context()
    ctx = bound if bound is not None else TenantContext.default_local()
    return os.path.join(ctx.root, storage.TOKEN_USAGE_DB)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CACHE_TTL_SECONDS = 5.0
_COST_CACHE: dict[tuple[str, ...], tuple[float, "DayCost"]] = {}


class UsageCostError(ValueError):
    """Invalid date/timezone argument for the usage-cost queries."""


@dataclass(frozen=True)
class DayWindow:
    date: str
    timezone_name: str
    start_utc: str
    end_utc: str
    start_date: str = ""
    days: int = 0


@dataclass(frozen=True)
class ModelUsageCost:
    provider: str
    model: str
    requests: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    priced: bool
    cost: str | None


@dataclass(frozen=True)
class DayCost:
    date: str
    timezone_name: str
    currency_symbol: str
    pricing_valid: bool
    models: tuple[ModelUsageCost, ...]
    total_cost: str
    total_requests: int
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    total_cache_write_tokens: int
    start_date: str = ""
    days: int = 0
    by_request_type: tuple[tuple[str, int], ...] = ()
    by_tool: tuple[tuple[str, int], ...] = ()
    by_session: tuple[tuple[str, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        unpriced_requests = sum(
            model.requests for model in self.models if not model.priced
        )
        return {
            "days": self.days,
            "date": self.date,
            "startDate": self.start_date or self.date,
            "endDate": self.date,
            "timezone": self.timezone_name,
            "currencySymbol": self.currency_symbol,
            "pricingValid": self.pricing_valid,
            "totals": {
                "cost": self.total_cost,
                "requests": self.total_requests,
                "input_tokens": self.total_input_tokens,
                "output_tokens": self.total_output_tokens,
                "cache_read_tokens": self.total_cache_read_tokens,
                "cache_write_tokens": self.total_cache_write_tokens,
                "unpriced_requests": unpriced_requests,
            },
            "attribution": {
                "request_type": _attribution_dict(self.by_request_type),
                "tool": _attribution_dict(self.by_tool),
                "session": _attribution_dict(self.by_session),
            },
            "models": [
                {
                    "provider": model.provider,
                    "model": model.model,
                    "priced": model.priced,
                    "cost": model.cost,
                    "requests": model.requests,
                    "input_tokens": model.input_tokens,
                    "output_tokens": model.output_tokens,
                    "cache_read_tokens": model.cache_read_tokens,
                    "cache_write_tokens": model.cache_write_tokens,
                }
                for model in self.models
            ],
        }


def _parse_zone(tz_name: str) -> tuple[tzinfo, str]:
    try:
        return ZoneInfo(tz_name), tz_name
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise UsageCostError(f"unknown timezone: {tz_name}") from exc


def _system_timezone() -> tuple[tzinfo, str]:
    return system_timezone()


def resolve_timezone(tz_name: str | None) -> tuple[tzinfo, str]:
    if tz_name is None or not str(tz_name).strip():
        return _system_timezone()
    return _parse_zone(str(tz_name).strip())


def _resolve_date(date_str: str | None, zone: tzinfo, now: datetime | None) -> date:
    if date_str is None or not str(date_str).strip():
        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current.astimezone(zone).date()
    text = str(date_str).strip()
    if not _DATE_RE.fullmatch(text):
        raise UsageCostError("date must be YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise UsageCostError("date must be YYYY-MM-DD") from exc


def range_window(
    days: int = 0,
    date_str: str | None = None,
    tz_name: str | None = None,
    *,
    now: datetime | None = None,
) -> DayWindow:
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise UsageCostError("days must be a non-negative integer")
    zone, name = resolve_timezone(tz_name)
    end_date = _resolve_date(date_str, zone, now)
    start_date = end_date - timedelta(days=days)
    start_local = datetime.combine(start_date, dtime.min, tzinfo=zone)
    next_day = end_date + timedelta(days=1)
    end_local = datetime.combine(next_day, dtime.min, tzinfo=zone)
    return DayWindow(
        date=end_date.isoformat(),
        timezone_name=name,
        start_utc=start_local.astimezone(timezone.utc).isoformat(),
        end_utc=end_local.astimezone(timezone.utc).isoformat(),
        start_date=start_date.isoformat(),
        days=days,
    )


def day_window(
    date_str: str | None = None,
    tz_name: str | None = None,
    *,
    now: datetime | None = None,
) -> DayWindow:
    return range_window(0, date_str, tz_name, now=now)


def _scope_filter_sql(
    context: TenantContext,
    principal: Principal | None,
    scope_filter: ScopeFilter | None,
) -> tuple[str, list[object]]:
    if principal is None and scope_filter is None:
        from agent_gateway.core.scope import current_principal, current_scope_filter

        principal = current_principal()
        scope_filter = current_scope_filter()
    return usage_scope_sql(context, principal, scope_filter)


def _open_readonly(path: str) -> sqlite3.Connection | None:
    if not os.path.isfile(path):
        return None
    try:
        connection = connect_readonly(path)
        connection.row_factory = sqlite3.Row
        return connection
    except (OSError, sqlite3.Error):
        return None


def _usage_columns(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("PRAGMA table_info(api_usage)").fetchall()
    return {str(row[1]) for row in rows}


def _billing_model(row: sqlite3.Row, columns: set[str]) -> str:
    keys = row.keys()
    if "billing_model" in keys:
        return str(row["billing_model"] or "").strip() or "unknown"
    value = ""
    if "upstream_model" in columns and "upstream_model" in keys:
        value = str(row["upstream_model"] or "").strip()
    if not value and "model" in columns and "model" in keys:
        value = str(row["model"] or "").strip()
    return value or "unknown"


def _int_value(row: sqlite3.Row, column: str) -> int:
    if column not in row.keys():
        return 0
    try:
        return int(row[column] or 0)
    except (TypeError, ValueError):
        return 0


def _top_counts(counts: dict[str, int], limit: int = 10) -> tuple[tuple[str, int], ...]:
    items = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    if len(items) <= limit:
        return tuple(items)
    head = items[:limit]
    rest = sum(count for _, count in items[limit:])
    label = "other"
    suffix = 2
    used = {key for key, _ in head}
    while label in used:
        label = f"other_{suffix}"
        suffix += 1
    return tuple(head + [(label, rest)])


def _attribution_dict(items: tuple[tuple[str, int], ...]) -> dict[str, int]:
    result: dict[str, int] = {}
    for key, count in items:
        result[key] = result.get(key, 0) + count
    return result


def _empty_day(window: DayWindow, pricing: PricingConfig) -> DayCost:
    return DayCost(
        date=window.date,
        timezone_name=window.timezone_name,
        currency_symbol=pricing.currency_symbol if pricing.valid else "",
        pricing_valid=pricing.valid,
        models=(),
        total_cost=format_amount(Decimal(0)),
        total_requests=0,
        total_input_tokens=0,
        total_output_tokens=0,
        total_cache_read_tokens=0,
        total_cache_write_tokens=0,
        start_date=window.start_date or window.date,
        days=window.days,
    )


def _cache_key(
    context: TenantContext,
    window: DayWindow,
    pricing: PricingConfig,
    principal: Principal | None,
    scope_filter: ScopeFilter | None,
    only_provider: str | None,
    only_model: str | None,
) -> tuple[str, ...]:
    mode = "local"
    scopes = ""
    if principal is not None and principal.mode != "local":
        mode = "scoped"
        scope_filter_used = (
            scope_filter.readable_scope_ids
            if scope_filter is not None
            else principal.readable_scope_ids
        )
        scopes = ",".join(scope_filter_used)
    return (
        context.tenant_id,
        context.root,
        context.user_id,
        window.date,
        window.start_date,
        str(window.days),
        window.timezone_name,
        pricing.fingerprint,
        mode,
        scopes,
        only_provider or "",
        only_model or "",
    )


def invalidate_usage_cost_cache() -> None:
    _COST_CACHE.clear()


def _aggregate(
    context: TenantContext,
    window: DayWindow,
    pricing: PricingConfig,
    principal: Principal | None,
    scope_filter: ScopeFilter | None,
    only_provider: str | None,
    only_model: str | None,
) -> DayCost:
    connection = _open_readonly(_usage_db_path(context))
    if connection is None:
        return _empty_day(window, pricing)
    try:
        columns = _usage_columns(connection)
        if not columns:
            return _empty_day(window, pricing)
        provider_expr = (
            "COALESCE(NULLIF(route_tier, ''), 'unknown')"
            if "route_tier" in columns
            else "'unknown'"
        )
        model_expr = (
            "COALESCE(NULLIF(upstream_model, ''), NULLIF(model, ''), 'unknown')"
            if "upstream_model" in columns
            else "COALESCE(NULLIF(model, ''), 'unknown')"
        )
        select_columns = [
            "timestamp",
            f"{provider_expr} AS provider",
            f"{model_expr} AS billing_model",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "route_reason" if "route_reason" in columns else "'' AS route_reason",
            "request_type" if "request_type" in columns else "'' AS request_type",
            "tool_name" if "tool_name" in columns else "'' AS tool_name",
            "tool_names" if "tool_names" in columns else "'' AS tool_names",
            "session_key" if "session_key" in columns else "'' AS session_key",
            *[
                f"{name}" if name in columns else f"'' AS {name}"
                for name in ("tenant_id", "user_id", "scope_id", "agent_id")
            ],
        ]
        scope_sql, scope_params = _scope_filter_sql(context, principal, scope_filter)
        where = "timestamp >= ? AND timestamp < ?"
        params: list[object] = [window.start_utc, window.end_utc]
        if scope_sql:
            where += f" AND {scope_sql}"
            params.extend(scope_params)
        if only_model:
            where += f" AND {model_expr} = ?"
            params.append(only_model)
        if only_provider:
            where += f" AND {provider_expr} = ?"
            params.append(only_provider)
        query = f"SELECT {', '.join(select_columns)} FROM api_usage WHERE {where}"
        try:
            rows = connection.execute(query, params).fetchall()
        except sqlite3.Error as exc:
            logger.warning(
                json.dumps({"msg": "usage_cost_query_failed", "error": str(exc)})
            )
            return _empty_day(window, pricing)
    finally:
        connection.close()

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    request_types: dict[str, int] = {}
    tools: dict[str, int] = {}
    sessions: dict[str, int] = {}
    for row in rows:
        provider = str(row["provider"] or "unknown")
        model = _billing_model(row, columns)
        request_type = str(row["request_type"] or "unknown")
        request_types[request_type] = request_types.get(request_type, 0) + 1
        session = str(row["session_key"] or "unknown")
        identity = [
            str(row[name] or "")
            for name in ("tenant_id", "user_id", "scope_id", "agent_id")
        ]
        if any(identity):
            session = "|".join([*identity, session])
        sessions[session] = sessions.get(session, 0) + 1
        names: list[str] = []
        raw_names = str(row["tool_names"] or "")
        if raw_names:
            try:
                parsed_names = json.loads(raw_names)
            except (TypeError, ValueError):
                parsed_names = None
            if isinstance(parsed_names, list):
                names = [str(name) for name in parsed_names if name]
        if not names and row["tool_name"]:
            names = [str(row["tool_name"])]
        for name in set(names):
            tools[name] = tools.get(name, 0) + 1
        bucket = grouped.setdefault(
            (provider, model),
            {
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "cost": Decimal(0),
                "failed": False,
                "local": False,
                "has_nonlocal": False,
            },
        )
        bucket["requests"] += 1
        bucket["input_tokens"] += _int_value(row, "input_tokens")
        bucket["output_tokens"] += _int_value(row, "output_tokens")
        bucket["cache_read_tokens"] += _int_value(row, "cache_read_tokens")
        bucket["cache_write_tokens"] += _int_value(row, "cache_write_tokens")
        route_reason = (
            str(row["route_reason"] or "") if "route_reason" in row.keys() else ""
        )
        if (
            model == LOCAL_CLASSIFIER_MODEL
            or route_reason == LOCAL_CLASSIFIER_ROUTE_REASON
        ):
            bucket["local"] = True
            continue
        bucket["has_nonlocal"] = True
        if bucket["failed"]:
            continue
        try:
            amount = cost_for_model(pricing, provider, model, dict(row))
        except FormulaError as exc:
            logger.warning(
                json.dumps(
                    {
                        "msg": "usage_cost_formula_failed",
                        "model": model,
                        "detail": str(exc),
                    }
                )
            )
            bucket["failed"] = True
            bucket["cost"] = Decimal(0)
            continue
        if amount is None:
            bucket["failed"] = True
            bucket["cost"] = Decimal(0)
            continue
        bucket["cost"] += amount

    models: list[ModelUsageCost] = []
    total_cost = Decimal(0)
    for provider, model in sorted(grouped):
        bucket = grouped[(provider, model)]
        priced = (pricing.valid and not bucket["failed"]) or (
            bool(bucket["local"]) and not bool(bucket["has_nonlocal"])
        )
        if priced:
            total_cost += bucket["cost"]
        models.append(
            ModelUsageCost(
                provider=provider,
                model=model,
                requests=int(bucket["requests"]),
                input_tokens=int(bucket["input_tokens"]),
                output_tokens=int(bucket["output_tokens"]),
                cache_read_tokens=int(bucket["cache_read_tokens"]),
                cache_write_tokens=int(bucket["cache_write_tokens"]),
                priced=priced,
                cost=format_amount(bucket["cost"]) if priced else None,
            )
        )
    return DayCost(
        date=window.date,
        timezone_name=window.timezone_name,
        currency_symbol=pricing.currency_symbol if pricing.valid else "",
        pricing_valid=pricing.valid,
        models=tuple(models),
        total_cost=format_amount(total_cost),
        total_requests=sum(m.requests for m in models),
        total_input_tokens=sum(m.input_tokens for m in models),
        total_output_tokens=sum(m.output_tokens for m in models),
        total_cache_read_tokens=sum(m.cache_read_tokens for m in models),
        total_cache_write_tokens=sum(m.cache_write_tokens for m in models),
        start_date=window.start_date or window.date,
        days=window.days,
        by_request_type=_top_counts(request_types),
        by_tool=_top_counts(tools),
        by_session=_top_counts(sessions),
    )


def usage_cost_for_day(
    context: TenantContext | None = None,
    date_str: str | None = None,
    tz_name: str | None = None,
    *,
    principal: Principal | None = None,
    scope_filter: ScopeFilter | None = None,
    pricing: PricingConfig | None = None,
    now: datetime | None = None,
    only_provider: str | None = None,
    only_model: str | None = None,
    days: int = 0,
    use_cache: bool = True,
) -> DayCost:
    ctx = context if context is not None else TenantContext.default_local()
    pricing_config = pricing if pricing is not None else load_pricing_config(ctx)
    window = range_window(days, date_str, tz_name, now=now)
    effective_principal = principal
    effective_filter = scope_filter
    if effective_principal is None and effective_filter is None:
        from agent_gateway.core.scope import current_principal, current_scope_filter

        effective_principal = current_principal()
        effective_filter = current_scope_filter()
    if not use_cache:
        return _aggregate(
            ctx,
            window,
            pricing_config,
            effective_principal,
            effective_filter,
            only_provider,
            only_model,
        )
    key = _cache_key(
        ctx,
        window,
        pricing_config,
        effective_principal,
        effective_filter,
        only_provider,
        only_model,
    )
    cached = _COST_CACHE.get(key)
    now_mono = time.monotonic()
    if cached is not None and cached[0] > now_mono:
        return cached[1]
    result = _aggregate(
        ctx,
        window,
        pricing_config,
        effective_principal,
        effective_filter,
        only_provider,
        only_model,
    )
    _COST_CACHE[key] = (now_mono + _CACHE_TTL_SECONDS, result)
    return result


def model_day_cost(
    context: TenantContext | None,
    provider: str,
    model: str,
    tz_name: str | None = None,
    *,
    principal: Principal | None = None,
    scope_filter: ScopeFilter | None = None,
    pricing: PricingConfig | None = None,
    now: datetime | None = None,
) -> tuple[str, str] | None:
    """Return (formatted cost, currency symbol) for one provider model today, or None."""
    if not provider or not model:
        return None
    ctx = context if context is not None else TenantContext.default_local()
    pricing_config = pricing if pricing is not None else load_pricing_config(ctx)
    if not pricing_config.valid or (provider, model) not in pricing_config.rules:
        return None
    result = usage_cost_for_day(
        ctx,
        None,
        tz_name,
        principal=principal,
        scope_filter=scope_filter,
        pricing=pricing_config,
        now=now,
        only_provider=provider,
        only_model=model,
    )
    for entry in result.models:
        if (
            entry.provider == provider
            and entry.model == model
            and entry.priced
            and entry.cost is not None
        ):
            return entry.cost, result.currency_symbol
    return None


def parse_decimal_string(value: str) -> Decimal | None:
    """Small shared helper for callers summing formatted amounts."""
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError):
        return None
