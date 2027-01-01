"""Explicit configuration and connection factory for the enterprise storage backend."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from agent_gateway.core.config import get
from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.memory_domain import DomainBoundaryError
from agent_gateway.core.tenant import TenantContext

DRIVER_LOCAL = "local"
DRIVER_ENTERPRISE = "enterprise"
DRIVERS = frozenset({DRIVER_LOCAL, DRIVER_ENTERPRISE})
ERROR_CAPABILITY_UNSUPPORTED = "capability_unsupported"
CONNECT_TIMEOUT_S = 2


class EnterpriseDbError(Exception):
    """Sanitized database failure; never carries DSN or row content."""


class EnterpriseBudgetTimeout(EnterpriseDbError):
    """Transaction exceeded its calibrated time budget and was rolled back."""


@dataclass(frozen=True)
class EnterpriseConnection:
    driver: str
    pg_dsn: str = field(repr=False)
    bucket: str
    trace_id: str = ""

    @classmethod
    def from_config(cls, context: TenantContext | None = None) -> EnterpriseConnection:
        trace_id = new_trace_id()
        driver = str(
            get("STORAGE_BACKEND_DRIVER", DRIVER_LOCAL, context=context) or DRIVER_LOCAL
        ).strip()
        if driver not in DRIVERS:
            raise DomainBoundaryError(
                "storage.backend.driver",
                "unsupported storage backend driver",
                reason_code="invalid_request",
                trace_id=trace_id,
            )
        if driver == DRIVER_LOCAL:
            return cls(driver=driver, pg_dsn="", bucket="", trace_id=trace_id)
        pg_dsn = str(get("STORAGE_PG_DSN", "", context=context) or "").strip()
        bucket = str(get("STORAGE_BUCKET", "", context=context) or "").strip()
        if not pg_dsn or not bucket:
            raise DomainBoundaryError(
                "storage.backend",
                "enterprise backend requires pgDsn and bucket",
                reason_code=ERROR_CAPABILITY_UNSUPPORTED,
                trace_id=trace_id,
            )
        return cls(driver=driver, pg_dsn=pg_dsn, bucket=bucket, trace_id=trace_id)


class EnterpriseDb:
    """Thin transaction-scoped wrapper over a Postgres connection."""

    def __init__(self, conn: Any, tenant_id: str, scope_id: str) -> None:
        self._conn = conn
        self.tenant_id = tenant_id
        self.scope_id = scope_id

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self._conn.execute(sql, params)
        if cur.description is None:
            return []
        columns = [column[0] for column in cur.description]
        return [
            dict(row)
            if isinstance(row, dict)
            else dict(zip(columns, row, strict=False))
            for row in cur.fetchall()
        ]

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def _open_db(
    connection: EnterpriseConnection, tenant_id: str, scope_id: str
) -> EnterpriseDb:
    if connection.driver != DRIVER_ENTERPRISE or not connection.pg_dsn:
        raise EnterpriseDbError("enterprise backend not configured")
    import psycopg
    from psycopg.rows import dict_row

    try:
        conn = psycopg.connect(
            connection.pg_dsn,
            connect_timeout=CONNECT_TIMEOUT_S,
            row_factory=dict_row,
        )
    except psycopg.Error:
        raise EnterpriseDbError("database connection failed") from None
    return EnterpriseDb(conn, tenant_id, scope_id)


@contextmanager
def enterprise_session(
    connection: EnterpriseConnection,
    tenant_id: str,
    scope_id: str,
    *,
    db_factory: Callable[[], EnterpriseDb] | None = None,
    admin: bool = False,
) -> Iterator[EnterpriseDb]:
    """Run one transaction with tenant/scope bound locally and sanitized failures."""
    factory = db_factory or (lambda: _open_db(connection, tenant_id, scope_id))
    db = factory()
    try:
        if admin:
            db.execute(
                "SELECT set_config('app.admin', 'true', true), "
                "set_config('app.tenant_id', '', true), "
                "set_config('app.scope_id', '', true)"
            )
        else:
            db.execute(
                "SELECT set_config('app.admin', 'false', true), "
                "set_config('app.tenant_id', %s, true), "
                "set_config('app.scope_id', %s, true)",
                (tenant_id, scope_id),
            )
        yield db
        db.commit()
    except Exception as exc:
        db.rollback()
        if isinstance(exc, EnterpriseDbError):
            raise
        raise EnterpriseDbError("database operation failed") from None
    finally:
        db.close()


def health_check(connection: EnterpriseConnection) -> bool:
    try:
        with enterprise_session(connection, "", "") as db:
            db.execute("SELECT 1")
    except EnterpriseDbError:
        return False
    return True
