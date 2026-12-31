"""Quality scoring orchestration with cache, circuit breaker, and deadlines."""

from __future__ import annotations

import contextvars
import hashlib
import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from typing import TypedDict, cast

from agent_gateway.core import trace_context
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.numbers import clamp_numeric_float, clamp_numeric_int
from agent_gateway.core.observability import Event
from agent_gateway.core.types import JsonValue
from agent_gateway.core.prompt_loader import template as prompt_template
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.llm import client as llm_client
from agent_gateway.services.quality import config as quality_config
from agent_gateway.services.quality.engines import resolve_engines
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.backend_ports import BackendQualityStore
from agent_gateway.services.quality.types import (
    ERROR_CIRCUIT_OPEN,
    ERROR_DEADLINE_EXCEEDED,
    ERROR_DISABLED,
    ERROR_EMPTY_ITEMS,
    ERROR_EMPTY_TEXT,
    ERROR_INTERNAL,
    ERROR_NO_ENGINE,
    ERROR_TOO_MANY_CHARS,
    ERROR_TOO_MANY_ITEMS,
    ERROR_UNKNOWN_PROFILE,
    EngineResult,
    QualityInput,
    QualityProfile,
    status_of,
)

logger = setup_logging("quality", json_format=True)

_STATE_LOCK = threading.RLock()
_STORES: dict[str, BackendQualityStore] = {}
_BREAKERS: dict[tuple[str, str], _BreakerState] = {}
_LIMITERS: dict[str, _ConcurrencyLimiter] = {}


class _DeadlineExceeded(Exception):
    pass


class _BreakerState(TypedDict):
    failures: int
    open_until: float


class _ConcurrencyLimiter:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0

    @contextmanager
    def slot(self, limit: int, deadline: float) -> Iterator[None]:
        limit = max(1, int(limit))
        with self._cond:
            while self._active >= limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _DeadlineExceeded()
                self._cond.wait(timeout=min(remaining, 0.2))
            self._active += 1
        try:
            yield
        finally:
            with self._cond:
                self._active -= 1
                self._cond.notify()


def reset_state() -> None:
    with _STATE_LOCK:
        for store in _STORES.values():
            store.close()
        _STORES.clear()
        _BREAKERS.clear()
        _LIMITERS.clear()


def _store_for(cfg: quality_config.QualityConfig) -> BackendQualityStore:
    key = str(cfg.db_path)
    with _STATE_LOCK:
        store = _STORES.get(key)
        if store is None:
            context = current_tenant_context()
            port = cast(
                BackendQualityStore,
                create_local_storage(context).get("QualityStore"),
            )
            store = port.backend_store(key)
            _STORES[key] = store
        return store


def _limiter_for(cfg: quality_config.QualityConfig) -> _ConcurrencyLimiter:
    key = str(cfg.db_path)
    with _STATE_LOCK:
        limiter = _LIMITERS.get(key)
        if limiter is None:
            limiter = _ConcurrencyLimiter()
            _LIMITERS[key] = limiter
        return limiter


def _breaker_allow(profile: str, cfg: quality_config.QualityConfig) -> bool:
    key = (str(cfg.db_path), profile)
    with _STATE_LOCK:
        state = _BREAKERS.get(key)
        if not state:
            return True
        open_until = float(state.get("open_until", 0.0))
        if open_until <= 0:
            return True
        if time.monotonic() < open_until:
            return False
        state["open_until"] = 0.0
        state["failures"] = max(0, cfg.llm.circuit_threshold - 1)
        return True


def _breaker_record(profile: str, cfg: quality_config.QualityConfig, ok: bool) -> None:
    key = (str(cfg.db_path), profile)
    with _STATE_LOCK:
        state = _BREAKERS.setdefault(key, {"failures": 0, "open_until": 0.0})
        if ok:
            state["failures"] = 0
            state["open_until"] = 0.0
            return
        state["failures"] = int(state.get("failures", 0)) + 1
        if state["failures"] >= cfg.llm.circuit_threshold:
            state["open_until"] = time.monotonic() + cfg.llm.circuit_cooldown


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _result(
    *,
    item_id: str,
    trace_id: str,
    ok: bool,
    score: float | None = None,
    dimensions: list[dict[str, JsonValue]] | None = None,
    reasons: list[str] | None = None,
    deduction: str = "",
    signals: list[str] | None = None,
    category: str = "",
    kind: str = "article",
    form: str = "",
    gates: dict[str, bool] | None = None,
    types: list[str] | None = None,
    engine: str = "",
    degraded: bool = False,
    truncated: bool = False,
    cached: bool = False,
    error_code: str = "",
    chars: int = 0,
    elapsed_ms: int = 0,
) -> dict[str, object]:
    return {
        "id": item_id,
        "ok": ok,
        "score": score,
        "dimensions": dimensions or [],
        "reasons": reasons or [],
        "deduction": deduction,
        "signals": signals or [],
        "category": category,
        "kind": kind or "article",
        "form": form,
        "gates": gates or {},
        "types": types or [],
        "engine": engine,
        "degraded": degraded,
        "truncated": truncated,
        "cached": cached,
        "error_code": error_code,
        "chars": chars,
        "elapsed_ms": elapsed_ms,
        "trace_id": trace_id,
    }


def _emit(
    result: dict[str, object],
    profile: str,
    store: BackendQualityStore,
    retention_days: int,
) -> dict[str, object]:
    try:
        store.record_event(result, profile=profile, retention_days=retention_days)
    except Exception as exc:  # noqa: BLE001 - observability never breaks scoring
        logger.warning(
            json.dumps(
                {
                    "msg": Event.QUALITY_WARNING,
                    "component": "service",
                    "operation": "record_event",
                    "error": str(exc),
                }
            )
        )
    from agent_gateway.core.scope import current_scope_ref
    from agent_gateway.core.tenant import current_tenant_context

    ctx = current_tenant_context()
    scope_ref = current_scope_ref()
    logger.info(
        json.dumps(
            {
                "msg": Event.QUALITY_SCORE,
                "trace_id": result.get("trace_id"),
                "profile": profile,
                "status": status_of(result),
                "ok": bool(result.get("ok")),
                "score": result.get("score"),
                "category": result.get("category") or "",
                "types": result.get("types") or [],
                "engine": result.get("engine"),
                "cached": bool(result.get("cached")),
                "truncated": bool(result.get("truncated")),
                "error_code": result.get("error_code"),
                "elapsed_ms": result.get("elapsed_ms"),
                "tenant_id": (
                    str(ctx.tenant_id)
                    if ctx is not None
                    else (str(scope_ref.tenant_id) if scope_ref is not None else "")
                ),
                "scope_id": str(scope_ref.scope_id) if scope_ref is not None else "",
            },
            ensure_ascii=False,
        )
    )
    return result


def _clamp_int(value: object, default: int, low: int, high: int) -> int:
    return clamp_numeric_int(value, default, low, high)


def _clamp_float(value: object, default: float, low: float, high: float) -> float:
    return clamp_numeric_float(value, default, low, high)


def _filter_types(value: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    return quality_config.normalize_filter_types(value)


def _prompt_fingerprint(feature: str) -> str:
    try:
        tpl = prompt_template(feature)
        return hashlib.sha256(tpl.text.encode("utf-8")).hexdigest()[:16]
    except Exception:  # noqa: BLE001 - cache degrades to missing fingerprint
        return "missing"


def _cache_key(
    profile: QualityProfile,
    clipped: str,
    *,
    title: str,
    source: str,
    reason_language: str,
    truncated: bool,
    cfg: quality_config.QualityConfig,
    filter_types: tuple[str, ...] = (),
) -> str:
    model = ""
    try:
        model = llm_client.default_target().model
    except Exception:  # noqa: BLE001 - optional cache input
        model = ""
    dims = "|".join(f"{d.name}:{d.weight}" for d in profile.dimensions)
    engines = ",".join(profile.resolved_engines(cfg.pipeline))
    from agent_gateway.core.scope import current_scope_ref
    from agent_gateway.core.tenant import current_tenant_context

    ctx = current_tenant_context()
    scope_ref = current_scope_ref()
    raw = "\x1f".join(
        [
            str(ctx.tenant_id) if ctx is not None else "",
            str(scope_ref.scope_id) if scope_ref is not None else "",
            profile.name,
            profile.prompt,
            _prompt_fingerprint(profile.prompt),
            model,
            dims,
            engines,
            str(cfg.rules.min_chars),
            "1" if truncated else "0",
            reason_language or "",
            title or "",
            source or "",
            "\x1e".join(filter_types),
            clipped,
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _score_item(
    *,
    item_id: str,
    text: str,
    title: str,
    source: str,
    profile_name: str,
    reason_language: str,
    max_chars: int | None,
    cfg: quality_config.QualityConfig,
    store: BackendQualityStore,
    timeout: float,
    trace_id: str,
    truncated_hint: bool = False,
    filter_types: tuple[str, ...] = (),
) -> dict[str, object]:
    started = time.perf_counter()
    raw = text if isinstance(text, str) else ""
    retention = cfg.observe.stats_retention_days

    def fail(
        code: str, engine: str = "", signals: list[str] | None = None
    ) -> dict[str, object]:
        result = _result(
            item_id=item_id,
            trace_id=trace_id,
            ok=False,
            engine=engine,
            degraded=True,
            signals=signals,
            error_code=code,
            chars=len(raw),
            elapsed_ms=_ms(started),
        )
        return _emit(result, profile_name, store, retention)

    if not raw.strip():
        return fail(ERROR_EMPTY_TEXT)
    profile = cfg.profile(profile_name)
    if profile is None:
        return fail(ERROR_UNKNOWN_PROFILE)
    requested = profile.max_chars if max_chars is None else max_chars
    effective = _clamp_int(
        requested,
        profile.max_chars,
        quality_config.MIN_CHARS_FLOOR,
        quality_config.MAX_CHARS_CAP,
    )
    clipped = raw[:effective]
    truncated = truncated_hint or len(raw) > effective
    key = _cache_key(
        profile,
        clipped,
        title=title or "",
        source=source or "",
        reason_language=reason_language or "",
        truncated=truncated,
        cfg=cfg,
        filter_types=filter_types,
    )

    if cfg.cache.enabled:
        try:
            cached = store.cache_get(key)
        except Exception as exc:  # noqa: BLE001 - cache never breaks scoring
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.QUALITY_WARNING,
                        "component": "service",
                        "operation": "cache_read",
                        "error": str(exc),
                    }
                )
            )
            cached = None
        if isinstance(cached, dict):
            result = dict(cached)
            result.setdefault("kind", "article")
            result.update(
                {
                    "id": item_id,
                    "ok": True,
                    "cached": True,
                    "truncated": truncated,
                    "chars": len(raw),
                    "elapsed_ms": _ms(started),
                    "trace_id": trace_id,
                }
            )
            return _emit(result, profile.name, store, retention)

    engines = resolve_engines(profile.resolved_engines(cfg.pipeline))
    if not engines:
        return fail(ERROR_NO_ENGINE)
    inp = QualityInput(
        item_id=item_id,
        text=clipped,
        title=title or "",
        source=source or "",
        reason_language=reason_language or "",
        signals=("truncated",) if truncated else (),
        filter_types=filter_types,
    )
    all_signals: list[str] = ["truncated"] if truncated else []
    final: EngineResult | None = None
    deadline = time.monotonic() + max(0.1, timeout)
    for engine in engines:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            final = EngineResult(
                engine=engine.name,
                ok=False,
                error_code=ERROR_DEADLINE_EXCEEDED,
                degraded=True,
            )
            break
        if engine.name == "llm" and not _breaker_allow(profile.name, cfg):
            final = EngineResult(
                engine="llm",
                ok=False,
                error_code=ERROR_CIRCUIT_OPEN,
                degraded=True,
            )
            break
        try:
            if engine.name == "llm":
                with _limiter_for(cfg).slot(cfg.llm.concurrency, deadline):
                    res = engine.evaluate(inp, profile, cfg, timeout=remaining)
            else:
                res = engine.evaluate(inp, profile, cfg, timeout=remaining)
        except _DeadlineExceeded:
            res = EngineResult(
                engine=engine.name,
                ok=False,
                error_code=ERROR_DEADLINE_EXCEEDED,
                degraded=True,
            )
        except Exception as exc:  # noqa: BLE001 - engine error isolation
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.QUALITY_WARNING,
                        "component": "service",
                        "operation": "engine",
                        "error": f"{engine.name}: {exc}",
                    }
                )
            )
            res = EngineResult(
                engine=engine.name,
                ok=False,
                error_code=ERROR_INTERNAL,
                degraded=True,
            )
        if engine.name == "llm":
            _breaker_record(profile.name, cfg, res.ok)
        if res.signals:
            for signal in res.signals:
                if signal not in all_signals:
                    all_signals.append(signal)
            inp = replace(inp, signals=tuple(all_signals))
        final = res
        if not res.ok or res.short_circuit:
            break
    if final is None:
        final = EngineResult(
            engine="",
            ok=False,
            error_code=ERROR_NO_ENGINE,
            degraded=True,
        )
    signals = all_signals or list(final.signals)
    if final.ok and final.score is not None:
        result = _result(
            item_id=item_id,
            trace_id=trace_id,
            ok=True,
            score=final.score,
            dimensions=final.dimensions,
            reasons=final.reasons,
            deduction=final.deduction,
            signals=signals,
            category=final.category,
            kind=final.kind,
            form=final.form,
            gates=final.gates,
            types=final.types,
            engine=final.engine,
            degraded=final.degraded,
            truncated=truncated,
            chars=len(raw),
            elapsed_ms=_ms(started),
        )
        if cfg.cache.enabled:
            payload = {
                key_: value
                for key_, value in result.items()
                if key_ not in ("id", "trace_id", "elapsed_ms", "cached", "truncated")
            }
            try:
                store.cache_put(
                    key,
                    payload,
                    ttl_days=cfg.cache.ttl_days,
                    max_entries=cfg.cache.max_entries,
                )
            except Exception as exc:  # noqa: BLE001 - cache never breaks scoring
                logger.warning(
                    json.dumps(
                        {
                            "msg": Event.QUALITY_WARNING,
                            "component": "service",
                            "operation": "cache_write",
                            "error": str(exc),
                        }
                    )
                )
    else:
        code = final.error_code or (ERROR_NO_ENGINE if final.ok else ERROR_INTERNAL)
        result = _result(
            item_id=item_id,
            trace_id=trace_id,
            ok=False,
            reasons=final.reasons,
            deduction=final.deduction,
            signals=signals,
            engine=final.engine,
            degraded=True,
            truncated=truncated,
            error_code=code,
            chars=len(raw),
            elapsed_ms=_ms(started),
        )
    return _emit(result, profile.name, store, retention)


def score_text(
    text: str,
    *,
    title: str = "",
    source: str = "",
    profile: str = "default",
    reason_language: str = "",
    max_chars: int | None = None,
    timeout: float | None = None,
    item_id: str = "",
    caller: str = "api",
    trace_id: str = "",
    filter_types: list[str] | tuple[str, ...] | None = None,
    context: TenantContext | None = None,
) -> dict[str, object]:
    cfg = quality_config.load_quality_config(context)
    trace = trace_id or trace_context.new_id()
    if not cfg.enabled:
        return _result(
            item_id=item_id,
            trace_id=trace,
            ok=False,
            error_code=ERROR_DISABLED,
            chars=len(text) if isinstance(text, str) else 0,
        )
    store = _store_for(cfg)
    budget = _clamp_float(
        timeout,
        cfg.llm.timeout,
        0.1,
        float(quality_config.MAX_BATCH_TIMEOUT),
    )
    return _score_item(
        item_id=item_id,
        text=text,
        title=title,
        source=source,
        profile_name=profile or quality_config.DEFAULT_PROFILE_NAME,
        reason_language=reason_language,
        max_chars=max_chars,
        cfg=cfg,
        store=store,
        timeout=budget,
        trace_id=trace,
        filter_types=_filter_types(filter_types),
    )


def score_batch(
    items: list[dict[str, object]],
    *,
    profile: str = "default",
    reason_language: str = "",
    max_chars: int | None = None,
    timeout: float | None = None,
    concurrency: int | None = None,
    caller: str = "api",
    trace_id: str = "",
    filter_types: list[str] | tuple[str, ...] | None = None,
    context: TenantContext | None = None,
) -> dict[str, object]:
    cfg = quality_config.load_quality_config(context)
    trace = trace_id or trace_context.new_id()
    started = time.perf_counter()
    empty_stats = {
        "total": 0,
        "ok": 0,
        "failed": 0,
        "cached": 0,
        "degraded": 0,
        "elapsed_ms": 0,
    }

    def reject(code: str) -> dict[str, object]:
        return {
            "ok": False,
            "trace_id": trace,
            "results": [],
            "stats": empty_stats,
            "error_code": code,
        }

    if not cfg.enabled:
        return reject(ERROR_DISABLED)
    if not isinstance(items, list) or not items:
        return reject(ERROR_EMPTY_ITEMS)
    if len(items) > quality_config.MAX_BATCH_ITEMS:
        return reject(ERROR_TOO_MANY_ITEMS)
    profile_name = profile or quality_config.DEFAULT_PROFILE_NAME
    profile_obj = cfg.profile(profile_name)
    if profile_obj is None:
        return reject(ERROR_UNKNOWN_PROFILE)
    requested = profile_obj.max_chars if max_chars is None else max_chars
    effective = _clamp_int(
        requested,
        profile_obj.max_chars,
        quality_config.MIN_CHARS_FLOOR,
        quality_config.MAX_CHARS_CAP,
    )
    total_chars = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        text = item.get("text", "")
        if isinstance(text, str):
            total_chars += min(len(text), effective)
    if total_chars > quality_config.MAX_TOTAL_CHARS:
        return reject(ERROR_TOO_MANY_CHARS)
    budget = _clamp_float(
        timeout,
        quality_config.DEFAULT_BATCH_TIMEOUT,
        quality_config.MIN_BATCH_TIMEOUT,
        quality_config.MAX_BATCH_TIMEOUT,
    )
    width = _clamp_int(
        concurrency,
        cfg.llm.concurrency,
        1,
        quality_config.MAX_CONCURRENCY,
    )
    deadline = time.monotonic() + budget
    store = _store_for(cfg)
    retention = cfg.observe.stats_retention_days
    normalized_filter_types = _filter_types(filter_types)

    def work(index: int, item: object) -> dict[str, object]:
        if not isinstance(item, dict):
            result = _result(
                item_id=str(index),
                trace_id=trace,
                ok=False,
                degraded=True,
                error_code=ERROR_EMPTY_TEXT,
                elapsed_ms=0,
            )
            return _emit(result, profile_name, store, retention)
        item_id = str(item.get("id", index))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result = _result(
                item_id=item_id,
                trace_id=trace,
                ok=False,
                degraded=True,
                error_code=ERROR_DEADLINE_EXCEEDED,
                chars=len(str(item.get("text", "") or "")),
                elapsed_ms=0,
            )
            return _emit(result, profile_name, store, retention)
        return _score_item(
            item_id=item_id,
            text=str(item.get("text", "") or ""),
            title=str(item.get("title", "") or ""),
            source=str(item.get("source", "") or ""),
            profile_name=profile_name,
            reason_language=reason_language,
            max_chars=max_chars,
            cfg=cfg,
            store=store,
            timeout=remaining,
            trace_id=trace,
            truncated_hint=bool(item.get("truncated")),
            filter_types=normalized_filter_types,
        )

    results: list[dict[str, object] | None] = [None] * len(items)
    with ThreadPoolExecutor(max_workers=min(width, len(items))) as pool:
        futures = []
        for index, item in enumerate(items):
            copied = contextvars.copy_context()
            futures.append(pool.submit(copied.run, work, index, item))
        for index, future in enumerate(futures):
            try:
                results[index] = future.result()
            except Exception as exc:  # noqa: BLE001 - per-item isolation
                logger.warning(
                    json.dumps(
                        {
                            "msg": Event.QUALITY_WARNING,
                            "component": "service",
                            "operation": "worker",
                            "error": f"{index}: {exc}",
                        }
                    )
                )
                result = _result(
                    item_id=str(index),
                    trace_id=trace,
                    ok=False,
                    degraded=True,
                    error_code=ERROR_INTERNAL,
                )
                results[index] = _emit(result, profile_name, store, retention)
    final_results = [item for item in results if item is not None]
    elapsed = _ms(started)
    stats_payload = {
        "total": len(final_results),
        "ok": sum(1 for item in final_results if item.get("ok")),
        "failed": sum(1 for item in final_results if not item.get("ok")),
        "cached": sum(1 for item in final_results if item.get("cached")),
        "degraded": sum(1 for item in final_results if item.get("degraded")),
        "elapsed_ms": elapsed,
    }
    logger.info(
        json.dumps(
            {
                "msg": Event.QUALITY_BATCH,
                "trace_id": trace,
                "profile": profile_name,
                "caller": caller,
                "total": stats_payload["total"],
                "ok": stats_payload["ok"],
                "failed": stats_payload["failed"],
                "elapsed_ms": elapsed,
            },
            ensure_ascii=False,
        )
    )
    return {
        "ok": True,
        "trace_id": trace,
        "results": final_results,
        "stats": stats_payload,
        "error_code": "",
    }


def stats(days: int = 7, context: TenantContext | None = None) -> dict[str, object]:
    clamped = max(1, min(90, int(days))) if isinstance(days, (int, float)) else 7
    from agent_gateway.core.scope import current_scope_filter

    cfg = quality_config.load_quality_config(context)
    store = _store_for(cfg)
    payload = store.stats(days=clamped, scope_filter=current_scope_filter())
    if store.last_error:
        payload["store_error"] = store.last_error
    return payload


def health_snapshot(
    context: TenantContext | None = None,
) -> dict[str, object]:
    cfg = quality_config.load_quality_config(context)
    store = _store_for(cfg)
    key_prefix = str(cfg.db_path)
    with _STATE_LOCK:
        now = time.monotonic()
        circuit_open = sorted(
            name
            for (db_key, name), state in _BREAKERS.items()
            if db_key == key_prefix and float(state.get("open_until", 0.0)) > now
        )
    try:
        configured = llm_client.is_configured()
    except Exception as exc:  # noqa: BLE001 - health must answer
        return {
            "enabled": cfg.enabled,
            "profiles": sorted(cfg.profiles),
            "llm_configured": False,
            "cache_enabled": cfg.cache.enabled,
            "store_ok": False,
            "store_error": str(exc),
            "circuit_open": circuit_open,
        }
    return {
        "enabled": cfg.enabled,
        "profiles": sorted(cfg.profiles),
        "llm_configured": bool(configured),
        "cache_enabled": cfg.cache.enabled,
        "store_ok": store.healthy(),
        "store_error": store.last_error,
        "circuit_open": circuit_open,
    }
