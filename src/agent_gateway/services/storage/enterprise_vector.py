"""pgvector-backed VectorIndex port for the enterprise backend."""

from __future__ import annotations

import json
import time
from typing import Any

from agent_gateway.core.memory_domain import AccessPolicy, Diagnostics
from agent_gateway.core.storage_ports import Capability
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage.enterprise_connection import EnterpriseDb
from agent_gateway.services.storage.enterprise_relational import (
    _EnterprisePort,
    _now,
)
from agent_gateway.services.storage.local_ports import SCOPE_INVALID, _ok

MAX_VECTOR_CANDIDATES = 1000


def _vector_literal(vector: tuple[float, ...] | list[float]) -> str:
    return "[" + ",".join(str(float(value)) for value in vector) + "]"


class EnterpriseVectorIndex(_EnterprisePort):
    PORT = "VectorIndex"

    def upsert(
        self,
        point_id: str,
        vector: tuple[float, ...] | list[float],
        payload: dict[str, JsonValue] | None = None,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        row: dict[str, Any] = {
            "id": point_id,
            "vector": [float(value) for value in vector],
            "payload": payload or {},
            "scope": self._scope_stamp(),
        }
        if self._oversize(row, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)
        literal = _vector_literal(vector)
        encoded_payload = json.dumps(payload or {}, ensure_ascii=False)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            db.execute(
                "INSERT INTO gateway_vectors (tenant_id, scope_id, id, embedding, payload, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, scope_id, id) DO UPDATE SET "
                "embedding = EXCLUDED.embedding, payload = EXCLUDED.payload, "
                "updated_at = EXCLUDED.updated_at",
                (
                    *self._scope_params(),
                    point_id,
                    literal,
                    encoded_payload,
                    _now(),
                ),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"id": point_id})

        return self._run_sql(diagnostics, budget, start, operation)

    def query(
        self,
        vector: tuple[float, ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        cursor: str = "",
        limit: int = 0,
        filters: dict[str, JsonValue] | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, "scope_invalid")
        if filters is not None:
            unsupported = self._require(
                Capability.VECTOR_FILTER, diagnostics, budget, start
            )
            if unsupported is not None:
                return unsupported
        literal = _vector_literal(vector)
        extra_where = ""
        extra_params: tuple[Any, ...] = ()
        for key, value in (filters or {}).items():
            extra_where += " AND payload::jsonb ->> %s = %s"
            extra_params += (str(key), str(value))

        def transform(row: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": row["id"],
                "score": round(float(row["score"]), 6),
                "payload": json.loads(row["payload"]),
            }

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            return self._query_page(
                db,
                "gateway_vectors",
                "embedding <=> %s",
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
                select_columns="id, payload, 1 - (embedding <=> %s) AS score",
                select_params=(literal,),
                order_params=(literal,),
                extra_where=extra_where,
                extra_params=extra_params,
                transform=transform,
                max_total=MAX_VECTOR_CANDIDATES,
            )

        return self._run_sql(diagnostics, budget, start, operation)
