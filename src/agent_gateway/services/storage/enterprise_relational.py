"""PostgreSQL-backed relational storage ports for the enterprise backend."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from typing import Any, cast

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Diagnostics,
    DomainBoundaryError,
    MemoryRecord,
)
from agent_gateway.core.storage_ports import Capability
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage.enterprise_connection import (
    DRIVER_ENTERPRISE,
    EnterpriseBudgetTimeout,
    EnterpriseConnection,
    EnterpriseDb,
    EnterpriseDbError,
    enterprise_session,
)
from agent_gateway.services.storage.local_ports import (
    CAPABILITY_UNSUPPORTED,
    INVALID_REQUEST,
    LEASE_HELD,
    SCOPE_INVALID,
    _LocalPort,
    _ok,
)

SessionFactory = Callable[[], AbstractContextManager[EnterpriseDb]]
MAX_CURSOR_DIGITS = 18


_BudgetTimeout = EnterpriseBudgetTimeout


def _parse_cursor(cursor: str) -> int | None:
    if not cursor:
        return 0
    if not cursor.isdigit() or len(cursor) > MAX_CURSOR_DIGITS:
        return None
    return int(cursor)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _EnterprisePort(_LocalPort):
    """Shared transaction, scope, budget and observability behavior for Postgres ports."""

    def __init__(
        self,
        context: Any = None,
        *,
        connection: EnterpriseConnection | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        super().__init__(context)
        self._config_error: Exception | None = None
        if connection is not None:
            self.connection = connection
        else:
            try:
                self.connection = EnterpriseConnection.from_config(context)
            except DomainBoundaryError as exc:
                self.connection = EnterpriseConnection(
                    driver=DRIVER_ENTERPRISE, pg_dsn="", bucket=""
                )
                self._config_error = exc
        if self.connection.driver != DRIVER_ENTERPRISE:
            raise EnterpriseDbError("enterprise backend not configured")
        self.session_factory: SessionFactory = session_factory or (
            lambda: enterprise_session(self.connection, self.tenant_id, self.scope_id)
        )

    def _scope_where(self) -> str:
        return "tenant_id = %s AND scope_id = %s"

    def _scope_params(self) -> tuple[Any, ...]:
        return (self.tenant_id, self.scope_id)

    def _run_sql(
        self,
        diagnostics: Diagnostics,
        budget: Any,
        start: float,
        operation: Callable[[EnterpriseDb], dict[str, JsonValue]],
        *,
        db: EnterpriseDb | None = None,
    ) -> dict[str, JsonValue]:
        if budget.timeout_seconds <= 0:
            return self._exceeded(diagnostics, budget, start)
        if self._config_error is not None:
            return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)
        import psycopg

        try:
            if db is not None:
                result = operation(db)
                if time.monotonic() - start > budget.timeout_seconds:
                    raise _BudgetTimeout()
                return result
            with self.session_factory() as session:
                result = operation(session)
                if time.monotonic() - start > budget.timeout_seconds:
                    raise _BudgetTimeout()
        except _BudgetTimeout:
            return self._exceeded(diagnostics, budget, start)
        except psycopg.errors.UniqueViolation:
            return self._error(diagnostics, budget, start, "version_conflict")
        except (EnterpriseDbError, psycopg.Error, ValueError):
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        return result

    def _page(
        self,
        items: list[dict[str, Any]],
        total: int,
        *,
        cursor: str,
        limit: int,
        diagnostics: Diagnostics,
        budget: Any,
        start: float,
        extra: dict[str, Any] | None = None,
        max_total: int | None = None,
    ) -> dict[str, JsonValue]:
        if limit > budget.max_batch_size:
            return self._exceeded(
                diagnostics,
                budget,
                start,
                paginated=True,
                extra={"clamped_to": budget.max_batch_size},
            )
        offset = _parse_cursor(cursor)
        if offset is None:
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        size = min(limit or budget.default_batch_size, budget.max_batch_size)
        matches = total
        capped = max_total is not None and total > max_total
        if capped and max_total is not None:
            total = max_total
        remaining = total > offset + size
        truncated = remaining or capped
        payload: dict[str, Any] = {
            "ok": True,
            "items": items,
            "total": total,
            "next_cursor": str(offset + size) if truncated else "",
            "truncated": truncated,
            "reason_code": ERROR_BUDGET_EXCEEDED if truncated else "",
            "trace_id": diagnostics.trace_id,
            "request_id": diagnostics.request_id,
        }
        if capped:
            payload["total_matches"] = matches
        if extra:
            payload.update(extra)
        self._emit(
            "storage.port.budget_exceeded" if truncated else "storage.port.call",
            budget,
            start,
            ERROR_BUDGET_EXCEEDED if truncated else None,
        )
        return cast(dict[str, JsonValue], payload)

    def _query_page(
        self,
        db: EnterpriseDb,
        table: str,
        order_by: str,
        *,
        cursor: str,
        limit: int,
        diagnostics: Diagnostics,
        budget: Any,
        start: float,
        extra_where: str = "",
        extra_params: tuple[Any, ...] = (),
        select_columns: str = "*",
        select_params: tuple[Any, ...] = (),
        order_params: tuple[Any, ...] = (),
        transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        max_total: int | None = None,
    ) -> dict[str, JsonValue]:
        if limit > budget.max_batch_size:
            return self._exceeded(
                diagnostics,
                budget,
                start,
                paginated=True,
                extra={"clamped_to": budget.max_batch_size},
            )
        offset = _parse_cursor(cursor)
        if offset is None:
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        size = min(limit or budget.default_batch_size, budget.max_batch_size)
        where = f"{self._scope_where()}{extra_where}"
        params = (*self._scope_params(), *extra_params)
        total_rows = db.execute(
            f"SELECT COUNT(*) AS count FROM {table} WHERE {where}", params
        )
        total = int(total_rows[0]["count"]) if total_rows else 0
        rows = db.execute(
            f"SELECT {select_columns} FROM {table} WHERE {where} "
            f"ORDER BY {order_by} LIMIT %s OFFSET %s",
            (*select_params, *params, *order_params, size, offset),
        )
        items = [transform(row) if transform else row for row in rows]
        return self._page(
            items,
            total,
            cursor=cursor,
            limit=limit,
            diagnostics=diagnostics,
            budget=budget,
            start=start,
            max_total=max_total,
        )


class EnterpriseMemoryStore(_EnterprisePort):
    PORT = "MemoryStore"

    @staticmethod
    def _serialize(record: MemoryRecord) -> dict[str, Any]:
        return {
            "id": record.id,
            "scope": {
                "tenant_id": record.scope.tenant_id,
                "scope_id": record.scope.scope_id,
                "user_id": record.scope.user_id,
            },
            "kind": record.kind,
            "layer": record.layer,
            "status": record.status,
            "version": record.version,
            "content": record.content,
            "provenance": json.dumps(record.provenance, ensure_ascii=False),
            "evidence": json.dumps(list(record.evidence), ensure_ascii=False),
            "importance": record.importance,
            "dimensions": json.dumps(record.dimensions, ensure_ascii=False),
            "updated_at": _now(),
        }

    @staticmethod
    def _deserialize(row: dict[str, Any]) -> dict[str, Any]:
        return {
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

    def get(
        self,
        record_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT * FROM gateway_memory_records WHERE {self._scope_where()} AND id = %s",
                (*self._scope_params(), record_id),
            )
            if not rows:
                return self._error(diagnostics, budget, start, "not_found")
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"record": self._deserialize(rows[0])})

        return self._run_sql(diagnostics, budget, start, operation)

    def put(
        self,
        record: MemoryRecord,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
        db: EnterpriseDb | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(
            access, diagnostics, scope=record.scope, budget=budget, start=start
        ):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        serialized = self._serialize(record)
        if self._oversize(serialized, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT version, content FROM gateway_memory_records "
                f"WHERE {self._scope_where()} AND id = %s FOR UPDATE",
                (*self._scope_params(), record.id),
            )
            if rows:
                current_version = int(rows[0]["version"])
                if expected_version is not None and current_version != expected_version:
                    return self._error(diagnostics, budget, start, "version_conflict")
                duplicate = (
                    current_version == record.version
                    and rows[0]["content"] == record.content
                )
                if duplicate:
                    self._emit("storage.port.call", budget, start)
                    return _ok(
                        diagnostics,
                        extra={
                            "id": record.id,
                            "version": record.version,
                            "duplicate": True,
                        },
                    )
                db.execute(
                    f"UPDATE gateway_memory_records SET kind = %s, layer = %s, status = %s, "
                    f"version = %s, content = %s, provenance = %s, evidence = %s, "
                    f"importance = %s, dimensions = %s, updated_at = %s "
                    f"WHERE {self._scope_where()} AND id = %s",
                    (
                        serialized["kind"],
                        serialized["layer"],
                        serialized["status"],
                        serialized["version"],
                        serialized["content"],
                        serialized["provenance"],
                        serialized["evidence"],
                        serialized["importance"],
                        serialized["dimensions"],
                        serialized["updated_at"],
                        *self._scope_params(),
                        record.id,
                    ),
                )
                self._emit("storage.port.call", budget, start)
                return _ok(
                    diagnostics,
                    extra={
                        "id": record.id,
                        "version": record.version,
                        "duplicate": False,
                    },
                )
            if expected_version not in (None, 0):
                return self._error(diagnostics, budget, start, "version_conflict")
            db.execute(
                "INSERT INTO gateway_memory_records (tenant_id, scope_id, user_id, id, "
                "kind, layer, status, version, content, provenance, evidence, "
                "importance, dimensions, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    *self._scope_params(),
                    record.scope.user_id,
                    serialized["id"],
                    serialized["kind"],
                    serialized["layer"],
                    serialized["status"],
                    serialized["version"],
                    serialized["content"],
                    serialized["provenance"],
                    serialized["evidence"],
                    serialized["importance"],
                    serialized["dimensions"],
                    serialized["updated_at"],
                ),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={"id": record.id, "version": record.version, "duplicate": False},
            )

        return self._run_sql(diagnostics, budget, start, operation, db=db)

    def list(
        self,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        cursor: str = "",
        limit: int = 0,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            return self._query_page(
                db,
                "gateway_memory_records",
                "id",
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
                transform=self._deserialize,
            )

        return self._run_sql(diagnostics, budget, start, operation)


class EnterpriseOutbox(_EnterprisePort):
    PORT = "Outbox"

    def append(
        self,
        event: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        unsupported = self._require(Capability.IDEMPOTENCY, diagnostics, budget, start)
        if unsupported is not None:
            return unsupported
        if not self._scope_ok(
            access,
            diagnostics,
            raw_scope=event.get("scope"),
            budget=budget,
            start=start,
        ):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        key = str(event.get("idempotency_key") or event.get("event_id") or "").strip()
        if not key:
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        entry = {
            "idempotency_key": key,
            "event": event,
            "scope": self._visible_scope(access),
        }
        if self._oversize(entry, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            inserted = db.execute(
                "INSERT INTO gateway_outbox (tenant_id, scope_id, idempotency_key, event, created_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (tenant_id, scope_id, idempotency_key) "
                "DO NOTHING RETURNING idempotency_key",
                (
                    *self._scope_params(),
                    key,
                    json.dumps(event, ensure_ascii=False),
                    _now(),
                ),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={"id": key, "duplicate": not bool(inserted)},
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def list(
        self,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        cursor: str = "",
        limit: int = 0,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)

        def transform(row: dict[str, Any]) -> dict[str, Any]:
            return {
                "idempotency_key": row["idempotency_key"],
                "event": json.loads(row["event"]),
                "scope": row["scope_id"],
            }

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            return self._query_page(
                db,
                "gateway_outbox",
                "created_at, idempotency_key",
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
                transform=transform,
            )

        return self._run_sql(diagnostics, budget, start, operation)


class EnterpriseSchedulerLease(_EnterprisePort):
    PORT = "SchedulerLease"

    def acquire(
        self,
        lease_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        owner: str = "",
        ttl_s: float = 60.0,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        for capability in (Capability.CAS, Capability.IDEMPOTENCY):
            unsupported = self._require(capability, diagnostics, budget, start)
            if unsupported is not None:
                return unsupported
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if not lease_id.strip():
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        resolved_owner = owner or access.principal.agent_id or diagnostics.request_id
        if self._oversize(
            {"lease_id": lease_id, "owner": resolved_owner}, diagnostics, budget, start
        ):
            return self._exceeded(diagnostics, budget, start)
        now = time.time()

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                "INSERT INTO gateway_leases (tenant_id, scope_id, lease_id, owner, "
                "lease_until, heartbeat_at, attempts, version) "
                "VALUES (%s, %s, %s, %s, %s, %s, 1, 1) "
                "ON CONFLICT (tenant_id, scope_id, lease_id) DO UPDATE SET "
                "owner = EXCLUDED.owner, lease_until = EXCLUDED.lease_until, "
                "heartbeat_at = EXCLUDED.heartbeat_at, "
                "attempts = gateway_leases.attempts + 1, "
                "version = gateway_leases.version + 1 "
                "WHERE (%s::integer IS NULL OR gateway_leases.version = %s::integer) "
                "AND (gateway_leases.lease_until <= %s OR gateway_leases.owner = EXCLUDED.owner) "
                "RETURNING attempts, version",
                (
                    *self._scope_params(),
                    lease_id,
                    resolved_owner,
                    now + float(ttl_s),
                    now,
                    expected_version,
                    expected_version,
                    now,
                ),
            )
            if rows:
                self._emit("storage.port.call", budget, start)
                return _ok(
                    diagnostics,
                    extra={
                        "lease_id": lease_id,
                        "owner": resolved_owner,
                        "attempts": int(rows[0]["attempts"]),
                        "version": int(rows[0]["version"]),
                    },
                )
            return self._lease_reject(
                db, lease_id, expected_version, diagnostics, budget, start
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def heartbeat(
        self,
        lease_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        owner: str = "",
        ttl_s: float = 60.0,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        resolved_owner = owner or access.principal.agent_id or diagnostics.request_id
        now = time.time()

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"UPDATE gateway_leases SET heartbeat_at = %s, lease_until = %s, "
                f"version = version + 1 WHERE {self._scope_where()} AND lease_id = %s "
                f"AND owner = %s AND (%s::integer IS NULL OR version = %s::integer) "
                f"RETURNING version",
                (
                    now,
                    now + float(ttl_s),
                    *self._scope_params(),
                    lease_id,
                    resolved_owner,
                    expected_version,
                    expected_version,
                ),
            )
            if rows:
                self._emit("storage.port.call", budget, start)
                return _ok(
                    diagnostics,
                    extra={"lease_id": lease_id, "version": int(rows[0]["version"])},
                )
            return self._lease_reject(
                db, lease_id, expected_version, diagnostics, budget, start
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def release(
        self,
        lease_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        owner: str = "",
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        resolved_owner = owner or access.principal.agent_id or diagnostics.request_id

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"DELETE FROM gateway_leases WHERE {self._scope_where()} "
                f"AND lease_id = %s AND owner = %s "
                f"AND (%s::integer IS NULL OR version = %s::integer) RETURNING version",
                (
                    *self._scope_params(),
                    lease_id,
                    resolved_owner,
                    expected_version,
                    expected_version,
                ),
            )
            if rows:
                self._emit("storage.port.call", budget, start)
                return _ok(diagnostics, extra={"lease_id": lease_id})
            return self._lease_reject(
                db, lease_id, expected_version, diagnostics, budget, start
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def _lease_reject(
        self,
        db: EnterpriseDb,
        lease_id: str,
        expected_version: int | None,
        diagnostics: Diagnostics,
        budget: Any,
        start: float,
    ) -> dict[str, JsonValue]:
        rows = db.execute(
            f"SELECT version FROM gateway_leases WHERE {self._scope_where()} AND lease_id = %s",
            (*self._scope_params(), lease_id),
        )
        if (
            rows
            and expected_version is not None
            and int(rows[0]["version"]) != expected_version
        ):
            return self._error(diagnostics, budget, start, "version_conflict")
        return self._error(diagnostics, budget, start, LEASE_HELD)
