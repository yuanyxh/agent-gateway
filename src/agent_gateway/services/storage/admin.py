"""Unified storage administration operations for the enterprise backend."""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, cast

from agent_gateway.core.conventions import (
    ERROR_BUDGET_EXCEEDED,
    ERROR_CAPABILITY_UNSUPPORTED,
    ERROR_INVALID_REQUEST,
    new_trace_id,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_domain import (
    Diagnostics,
    DomainBoundaryError,
    MemoryRecord,
)
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import ScopeRef
from agent_gateway.core.storage_ports import PORT_CAPABILITIES
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage.enterprise_connection import (
    DRIVER_ENTERPRISE,
    EnterpriseConnection,
    EnterpriseDb,
    EnterpriseDbError,
    enterprise_session,
    health_check,
)

MAX_ADMIN_BATCH = 200


class _AdminBatchAbort(EnterpriseDbError):
    """Signals a failed admin batch so its transaction rolls back."""

    def __init__(self, reason_code: str) -> None:
        super().__init__("admin batch aborted")
        self.reason_code = reason_code


def _safe_int(value: Any, default: int) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _resolve_source(value: str) -> Path | None:
    if not value or Path(value).is_absolute() or ".." in Path(value).parts:
        return None
    root = Path.cwd().resolve()
    try:
        candidate = (root / value).resolve()
        if candidate != root and root not in candidate.parents:
            return None
    except (OSError, ValueError):
        return None
    return candidate if candidate.is_file() else None


HEALTH_FAILURE_THRESHOLD = 3
BACKUP_PREFIX = ".bak-p2-migrate-"


class StorageAdminState:
    """Tracks consecutive health failures without persisting secrets."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0

    @property
    def failures(self) -> int:
        with self._lock:
            return self._failures

    def record(self, ok: bool) -> int:
        with self._lock:
            self._failures = 0 if ok else self._failures + 1
            return self._failures


STATE = StorageAdminState()


def audit(
    action: str,
    *,
    trace_id: str,
    request_id: str,
    reason_code: str = "",
    elapsed_ms: int = 0,
) -> None:
    logger: logging.Logger = setup_logging("server", json_format=True)
    payload: dict[str, Any] = {
        "event": Event.STORAGE_ADMIN_AUDIT.value,
        "action": action,
        "trace_id": trace_id,
        "request_id": request_id,
        "reason_code": reason_code,
        "elapsed_ms": int(elapsed_ms),
    }
    logger.info(json.dumps(payload, ensure_ascii=False))


def _resolve(
    connection: EnterpriseConnection | None = None,
    session_factory: Callable[[], AbstractContextManager[EnterpriseDb]] | None = None,
) -> tuple[EnterpriseConnection, Callable[[], AbstractContextManager[EnterpriseDb]]]:
    resolved = connection or EnterpriseConnection.from_config()
    factory = session_factory or (
        lambda: enterprise_session(resolved, "", "", admin=True)
    )
    return resolved, factory


def tracker_failures(state: StorageAdminState | None) -> int:
    return (state or STATE).failures


def _response(
    action: str,
    *,
    trace_id: str,
    request_id: str,
    start: float,
    extra: dict[str, Any] | None = None,
    reason_code: str = "",
    ok: bool = True,
) -> dict[str, JsonValue]:
    payload: dict[str, Any] = {
        "ok": ok,
        "reason_code": reason_code,
        "trace_id": trace_id,
        "request_id": request_id,
    }
    if extra:
        payload.update(extra)
    audit(
        action,
        trace_id=trace_id,
        request_id=request_id,
        reason_code=reason_code,
        elapsed_ms=int((time.monotonic() - start) * 1000),
    )
    return cast(dict[str, JsonValue], payload)


def admin_health(
    *,
    connection: EnterpriseConnection | None = None,
    check: Callable[[EnterpriseConnection], bool] | None = None,
    state: StorageAdminState | None = None,
    trace_id: str = "",
    request_id: str = "req-storage-health",
) -> dict[str, JsonValue]:
    start = time.monotonic()
    tid = trace_id or new_trace_id()
    try:
        resolved = connection or EnterpriseConnection.from_config()
    except DomainBoundaryError:
        return _response(
            "health",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"driver": "", "ready": False, "failures": tracker_failures(state)},
            reason_code=ERROR_CAPABILITY_UNSUPPORTED,
            ok=False,
        )
    tracker = state or STATE
    if resolved.driver != DRIVER_ENTERPRISE:
        failures = tracker.record(True)
        return _response(
            "health",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"driver": resolved.driver, "ready": True, "failures": failures},
        )
    ok = bool((check or health_check)(resolved))
    failures = tracker.record(ok)
    return _response(
        "health",
        trace_id=tid,
        request_id=request_id,
        start=start,
        extra={
            "driver": resolved.driver,
            "ready": failures < HEALTH_FAILURE_THRESHOLD,
            "failures": failures,
        },
        reason_code="" if ok else ERROR_INVALID_REQUEST,
        ok=ok,
    )


def admin_capabilities(
    *,
    connection: EnterpriseConnection | None = None,
    trace_id: str = "",
    request_id: str = "req-storage-capabilities",
) -> dict[str, JsonValue]:
    start = time.monotonic()
    tid = trace_id or new_trace_id()
    try:
        resolved = connection or EnterpriseConnection.from_config()
    except DomainBoundaryError:
        return _response(
            "capabilities",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_CAPABILITY_UNSUPPORTED,
            ok=False,
        )
    ports = {
        name: {
            "capabilities": sorted(item.value for item in caps.capabilities),
            "budget_policy": {
                "pagination_mode": caps.pagination_mode,
                "truncation_policy": caps.truncation_policy,
            },
            "failure_semantics": list(caps.failure_semantics),
        }
        for name, caps in sorted(PORT_CAPABILITIES.items())
    }
    return _response(
        "capabilities",
        trace_id=tid,
        request_id=request_id,
        start=start,
        extra={"driver": resolved.driver, "ports": ports},
    )


def _batch_bounds(cursor: str, limit: int | None) -> tuple[int | None, int, int | None]:
    if limit is None:
        return None, 0, None
    if limit < 0 or limit > MAX_ADMIN_BATCH:
        return None, 0, MAX_ADMIN_BATCH
    if not cursor:
        offset = 0
    elif not cursor.isdigit() or len(cursor) > 18:
        return None, 0, None
    else:
        offset = int(cursor)
    size = limit or MAX_ADMIN_BATCH
    return offset, size, None


def _backup_path(source: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return source.with_name(f"{source.name}{BACKUP_PREFIX}{stamp}")


def admin_migrate(
    body: dict[str, Any],
    *,
    connection: EnterpriseConnection | None = None,
    session_factory: Callable[[], AbstractContextManager[EnterpriseDb]] | None = None,
    trace_id: str = "",
    request_id: str = "req-storage-migrate",
) -> dict[str, JsonValue]:
    start = time.monotonic()
    tid = trace_id or new_trace_id()
    resolved, factory = _resolve(connection, session_factory)
    if resolved.driver != DRIVER_ENTERPRISE:
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_CAPABILITY_UNSUPPORTED,
            ok=False,
        )
    source_value = str(body.get("source") or "")
    cursor = str(body.get("cursor") or "")
    limit = _safe_int(body.get("limit"), MAX_ADMIN_BATCH)
    offset, size, clamped = _batch_bounds(cursor, limit)
    if limit is None or clamped is not None or offset is None:
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"clamped_to": clamped} if clamped is not None else None,
            reason_code=ERROR_BUDGET_EXCEEDED
            if clamped is not None
            else ERROR_INVALID_REQUEST,
            ok=False,
        )
    if not source_value:
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_INVALID_REQUEST,
            ok=False,
        )
    source = _resolve_source(source_value)
    if source is None:
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_INVALID_REQUEST,
            ok=False,
        )
    backup = ""
    if offset == 0:
        backup = str(_backup_path(source))
        try:
            shutil.copy2(source, backup)
        except OSError:
            return _response(
                "migrate",
                trace_id=tid,
                request_id=request_id,
                start=start,
                reason_code=ERROR_INVALID_REQUEST,
                ok=False,
            )
    try:
        lines = [
            line
            for line in source.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        rows = [json.loads(line) for line in lines[offset : offset + size]]
    except (ValueError, UnicodeDecodeError, OSError):
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"backup": backup},
            reason_code=ERROR_INVALID_REQUEST,
            ok=False,
        )
    from agent_gateway.services.storage.enterprise_relational import (
        EnterpriseMemoryStore,
    )

    diag = Diagnostics(trace_id=tid, request_id=request_id)
    processed = 0
    reason = ""
    try:
        with factory() as db:
            for row in rows:
                record = _record_from_json(row, diag)
                if record is None:
                    reason = ERROR_INVALID_REQUEST
                    raise _AdminBatchAbort(reason)
                context, access = _access_for(
                    record.scope.tenant_id, record.scope.scope_id
                )
                store = EnterpriseMemoryStore(
                    context, connection=resolved, session_factory=factory
                )
                result = cast(
                    dict[str, Any],
                    store.put(record, access=access, diagnostics=diag, db=db),
                )
                if not result.get("ok"):
                    reason = str(result.get("reason_code") or ERROR_INVALID_REQUEST)
                    raise _AdminBatchAbort(reason)
                processed += 1
    except _AdminBatchAbort as abort:
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"backup": backup, "processed": 0},
            reason_code=abort.reason_code,
            ok=False,
        )
    except EnterpriseDbError:
        return _response(
            "migrate",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"backup": backup, "processed": 0},
            reason_code=ERROR_INVALID_REQUEST,
            ok=False,
        )
    remaining = len(lines) > offset + size
    return _response(
        "migrate",
        trace_id=tid,
        request_id=request_id,
        start=start,
        extra={
            "backup": backup,
            "processed": processed,
            "total": len(lines),
            "next_cursor": str(offset + size) if remaining else "",
            "truncated": remaining,
        },
        reason_code=ERROR_BUDGET_EXCEEDED if remaining else "",
    )


def _access_for(tenant_id: str, scope_id: str) -> tuple[Any, Any]:
    from agent_gateway.core.memory_domain import AccessPolicy
    from agent_gateway.core.principal import Principal, ScopeFilter
    from agent_gateway.core.tenant import TenantContext

    from agent_gateway.core.config import data_dir

    root = data_dir() or str(Path.cwd())
    context = TenantContext(tenant_id=tenant_id, user_id="", root=root)
    object.__setattr__(context, "scope_id", scope_id)
    access = AccessPolicy(
        principal=Principal(
            tenant_id=tenant_id, user_id="", readable_scope_ids=(scope_id,)
        ),
        scope_filter=ScopeFilter(tenant_id=tenant_id, readable_scope_ids=(scope_id,)),
        mode="personal",
        diagnostics=Diagnostics(trace_id=new_trace_id(), request_id="req-admin"),
    )
    return context, access


def _record_from_json(row: dict[str, Any], diag: Diagnostics) -> MemoryRecord | None:
    raw_scope = row.get("scope")
    tenant_id = ""
    scope_id = ""
    user_id = ""
    if isinstance(raw_scope, dict):
        tenant_id = str(raw_scope.get("tenant_id") or "")
        scope_id = str(raw_scope.get("scope_id") or "")
        user_id = str(raw_scope.get("user_id") or "")
    elif isinstance(raw_scope, str):
        scope_id = raw_scope
    if not tenant_id or not scope_id or not str(row.get("id") or ""):
        return None
    try:
        return MemoryRecord(
            id=str(row["id"]),
            scope=ScopeRef(tenant_id=tenant_id, scope_id=scope_id, user_id=user_id),
            kind=str(row.get("kind") or "fact"),
            layer=str(row.get("layer") or "hot"),
            status=str(row.get("status") or "active"),
            version=int(row.get("version") or 1),
            content=str(row.get("content") or ""),
            provenance=str(row.get("provenance") or ""),
            evidence=tuple(str(item) for item in (row.get("evidence") or [])),
            importance=int(row.get("importance") or 0),
            dimensions=dict(row.get("dimensions") or {}),
            diagnostics=diag,
        )
    except (TypeError, ValueError, DomainBoundaryError):
        return None


def admin_backup(
    body: dict[str, Any],
    *,
    connection: EnterpriseConnection | None = None,
    session_factory: Callable[[], AbstractContextManager[EnterpriseDb]] | None = None,
    trace_id: str = "",
    request_id: str = "req-storage-backup",
) -> dict[str, JsonValue]:
    start = time.monotonic()
    tid = trace_id or new_trace_id()
    resolved, factory = _resolve(connection, session_factory)
    if resolved.driver != DRIVER_ENTERPRISE:
        return _response(
            "backup",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_CAPABILITY_UNSUPPORTED,
            ok=False,
        )
    cursor = str(body.get("cursor") or "")
    limit = _safe_int(body.get("limit"), MAX_ADMIN_BATCH)
    offset, size, clamped = _batch_bounds(cursor, limit)
    if limit is None or clamped is not None or offset is None:
        return _response(
            "backup",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"clamped_to": clamped} if clamped is not None else None,
            reason_code=ERROR_BUDGET_EXCEEDED
            if clamped is not None
            else ERROR_INVALID_REQUEST,
            ok=False,
        )
    try:
        with factory() as db:
            total = int(
                db.execute("SELECT COUNT(*) AS count FROM gateway_memory_records")[0][
                    "count"
                ]
            )
            rows = db.execute(
                "SELECT * FROM gateway_memory_records "
                "ORDER BY tenant_id, scope_id, id LIMIT %s OFFSET %s",
                (size, offset),
            )
    except (EnterpriseDbError, KeyError, IndexError):
        return _response(
            "backup",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_INVALID_REQUEST,
            ok=False,
        )
    items = [
        {
            "id": row["id"],
            "scope": {
                "tenant_id": row["tenant_id"],
                "scope_id": row["scope_id"],
                "user_id": row["user_id"],
            },
            "kind": row["kind"],
            "layer": row["layer"],
            "status": row["status"],
            "version": int(row["version"]),
            "content": row["content"],
            "provenance": json.loads(row["provenance"]),
            "evidence": json.loads(row["evidence"]),
            "importance": int(row["importance"]),
            "dimensions": json.loads(row["dimensions"]),
        }
        for row in rows
    ]
    remaining = total > offset + size
    return _response(
        "backup",
        trace_id=tid,
        request_id=request_id,
        start=start,
        extra={
            "snapshot_version": 1,
            "items": items,
            "total": total,
            "next_cursor": str(offset + size) if remaining else "",
            "truncated": remaining,
        },
        reason_code=ERROR_BUDGET_EXCEEDED if remaining else "",
    )


def admin_restore(
    body: dict[str, Any],
    *,
    connection: EnterpriseConnection | None = None,
    session_factory: Callable[[], AbstractContextManager[EnterpriseDb]] | None = None,
    trace_id: str = "",
    request_id: str = "req-storage-restore",
) -> dict[str, JsonValue]:
    start = time.monotonic()
    tid = trace_id or new_trace_id()
    resolved, factory = _resolve(connection, session_factory)
    if resolved.driver != DRIVER_ENTERPRISE:
        return _response(
            "restore",
            trace_id=tid,
            request_id=request_id,
            start=start,
            reason_code=ERROR_CAPABILITY_UNSUPPORTED,
            ok=False,
        )
    items = body.get("items")
    cursor = str(body.get("cursor") or "")
    limit = _safe_int(body.get("limit"), MAX_ADMIN_BATCH)
    offset, size, clamped = _batch_bounds(cursor, limit)
    if (
        limit is None
        or clamped is not None
        or offset is None
        or not isinstance(items, list)
    ):
        return _response(
            "restore",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"clamped_to": clamped} if clamped is not None else None,
            reason_code=ERROR_BUDGET_EXCEEDED
            if clamped is not None
            else ERROR_INVALID_REQUEST,
            ok=False,
        )
    from agent_gateway.services.storage.enterprise_relational import (
        EnterpriseMemoryStore,
    )

    diag = Diagnostics(trace_id=tid, request_id=request_id)
    processed = 0
    reason = ""
    try:
        with factory() as db:
            for row in items[offset : offset + size]:
                if not isinstance(row, dict):
                    reason = ERROR_INVALID_REQUEST
                    raise _AdminBatchAbort(reason)
                record = _record_from_json(row, diag)
                if record is None:
                    reason = ERROR_INVALID_REQUEST
                    raise _AdminBatchAbort(reason)
                context, access = _access_for(
                    record.scope.tenant_id, record.scope.scope_id
                )
                store = EnterpriseMemoryStore(
                    context, connection=resolved, session_factory=factory
                )
                result = cast(
                    dict[str, Any],
                    store.put(record, access=access, diagnostics=diag, db=db),
                )
                if not result.get("ok"):
                    reason = str(result.get("reason_code") or ERROR_INVALID_REQUEST)
                    raise _AdminBatchAbort(reason)
                processed += 1
    except _AdminBatchAbort as abort:
        return _response(
            "restore",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"processed": 0},
            reason_code=abort.reason_code,
            ok=False,
        )
    except EnterpriseDbError:
        return _response(
            "restore",
            trace_id=tid,
            request_id=request_id,
            start=start,
            extra={"processed": 0},
            reason_code=ERROR_INVALID_REQUEST,
            ok=False,
        )
    remaining = len(items) > offset + size
    return _response(
        "restore",
        trace_id=tid,
        request_id=request_id,
        start=start,
        extra={
            "processed": processed,
            "total": len(items),
            "next_cursor": str(offset + size) if remaining else "",
            "truncated": remaining,
        },
        reason_code=ERROR_BUDGET_EXCEEDED if remaining else "",
    )
