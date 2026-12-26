"""Per-call retrieval traces.

One JSON line per retrieval. Trace failures never affect the retrieval result:
observability must not become a new failure mode.
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from agent_gateway.core import trace_context
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import PRIVACY
from agent_gateway.core.paths import gateway_cache

logger = setup_logging("server")

_ENABLED = os.environ.get("RETRIEVAL_TRACE", "1") != "0"
_RETENTION_DAYS = int(os.environ.get("RETRIEVAL_TRACE_DAYS", "14"))
_RING_SIZE = 500
_rings: dict[str, deque[dict[str, Any]]] = {}
_lock = threading.Lock()
_write_errors: dict[str, int] = {}


def _ring_for(tenant_id: str) -> deque[dict[str, Any]]:
    ring = _rings.get(tenant_id)
    if ring is None:
        ring = deque(maxlen=_RING_SIZE)
        _rings[tenant_id] = ring
    return ring


def enabled() -> bool:
    return _ENABLED


def new_trace_id() -> str:
    return trace_context.new_id()


def current_or_new() -> str:
    """Reuse the bound request id so call logs and traces stay joinable."""
    return trace_context.current() or new_trace_id()


def trace_dir(context: Any = None) -> str:
    from agent_gateway.core.tenant import current_tenant_context

    ctx = context if context is not None else current_tenant_context()
    if ctx is not None:
        role = os.environ.get("GATEWAY_LOG_ROLE") or "retrieval"
        return os.path.join(str(ctx.root), "trace", role)
    return os.path.join(str(gateway_cache()), "retrieval")


def _scope_key() -> tuple[str, str]:
    from agent_gateway.core.scope import current_scope_ref
    from agent_gateway.core.tenant import current_tenant_context

    from agent_gateway.core.scope import current_scope_filter

    ctx = current_tenant_context()
    scope_ref = current_scope_ref()
    scope_id = str(scope_ref.scope_id) if scope_ref is not None else ""
    if not scope_id:
        filt = current_scope_filter()
        scope_id = str(filt.active_scope_id) if filt is not None else ""
    return (str(ctx.tenant_id) if ctx is not None else "", scope_id)


def _allowed_scopes(scope_filter: Any) -> set[str] | None:
    if scope_filter is None:
        from agent_gateway.core.scope import current_scope_filter

        scope_filter = current_scope_filter()
    if scope_filter is None:
        return None
    raw = getattr(scope_filter, "readable_scope_ids", scope_filter)
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(item) for item in raw}
    return None


def _visible(
    entry: Mapping[str, Any], tenant_id: str = "", scopes: set[str] | None = None
) -> bool:
    if tenant_id:
        entry_tenant = str(entry.get("tenant_id") or "")
        if entry_tenant and entry_tenant != tenant_id:
            return False
    if scopes is not None:
        entry_scope = str(entry.get("scope_id") or "")
        if entry_scope and entry_scope not in scopes:
            return False
        if not entry_scope and tenant_id and tenant_id != "local":
            return False
    return True


def _prune(directory: str) -> None:
    try:
        cutoff = datetime.now().timestamp() - _RETENTION_DAYS * 86400
        for name in os.listdir(directory):
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(directory, name)
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
    except OSError:
        pass


def record(payload: dict[str, Any]) -> None:
    """Append a trace line; never raises."""
    if "trace_id" not in payload:
        current = trace_context.current()
        if current:
            payload["trace_id"] = current
    tenant_id, scope_id = _scope_key()
    if tenant_id:
        payload.setdefault("tenant_id", tenant_id)
    if scope_id:
        payload.setdefault("scope_id", scope_id)
    shard = tenant_id or ""
    with _lock:
        _ring_for(shard).append(payload)
    if not _ENABLED:
        return
    try:
        directory = trace_dir()
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, f"{datetime.now():%Y-%m-%d}.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        if datetime.now().minute == 0 and datetime.now().second < 5:
            _prune(directory)
    except Exception as e:  # noqa: BLE001 - tracing must not break retrieval
        errors = _write_errors.get(shard, 0) + 1
        _write_errors[shard] = errors
        if errors in (1, 10, 100):
            logger.warning(f"[retrieval-trace] write failed ({errors}): {e}")


def recent(limit: int = 50, scope_filter: Any = None) -> list[dict[str, Any]]:
    tenant_id, _ = _scope_key()
    scopes = _allowed_scopes(scope_filter)
    with _lock:
        ring = _rings.get(tenant_id or "")
        entries = [
            entry
            for entry in (ring or ())
            if _visible(entry, tenant_id=tenant_id, scopes=scopes)
        ]
    return entries[-limit:]


def public_row(row: Mapping[str, Any]) -> dict[str, Any]:
    hidden = set(
        PRIVACY.controlled_trace_fields.get("retrieval_trace", {}).get(
            "retrieval_trace", ()
        )
    )
    return {key: value for key, value in row.items() if key not in hidden}


def public_recent(limit: int = 50, scope_filter: Any = None) -> list[dict[str, Any]]:
    return [public_row(row) for row in recent(limit, scope_filter=scope_filter)]


def stats(scope_filter: Any = None) -> dict[str, Any]:
    tenant_id, _ = _scope_key()
    scopes = _allowed_scopes(scope_filter)
    with _lock:
        ring = _rings.get(tenant_id or "")
        entries = [
            entry
            for entry in (ring or ())
            if _visible(entry, tenant_id=tenant_id, scopes=scopes)
        ]
    by_status: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    latencies: list[float] = []
    for entry in entries:
        by_status[entry.get("status", "?")] = (
            by_status.get(entry.get("status", "?"), 0) + 1
        )
        by_tool[entry.get("tool", "?")] = by_tool.get(entry.get("tool", "?"), 0) + 1
        total = (entry.get("latency_ms") or {}).get("total")
        if isinstance(total, (int, float)):
            latencies.append(float(total))
    latencies.sort()

    def pct(p: float) -> float | None:
        if not latencies:
            return None
        index = min(len(latencies) - 1, int(round(p * (len(latencies) - 1))))
        return round(latencies[index], 2)

    return {
        "samples": len(entries),
        "by_status": by_status,
        "by_tool": by_tool,
        "latency_p50": pct(0.5),
        "latency_p95": pct(0.95),
        "write_errors": _write_errors.get(tenant_id or "", 0),
    }
