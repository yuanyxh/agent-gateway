"""Postgres-backed auxiliary ports for the enterprise storage backend."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from agent_gateway.core.memory_domain import AccessPolicy, Diagnostics
from agent_gateway.core.storage_ports import Capability
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage.enterprise_connection import EnterpriseDb
from agent_gateway.services.storage.enterprise_relational import (
    _EnterprisePort,
    _now,
)
from agent_gateway.services.storage.local_ports import (
    ALLOWED_ACTIONS,
    CAPABILITY_UNSUPPORTED,
    INVALID_REQUEST,
    SCOPE_INVALID,
    _ok,
)


def _loads(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _payload_transform(row: dict[str, Any]) -> dict[str, Any]:
    return _loads(row["payload"])


def _like_pattern(needle: str) -> str:
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _parse_cursor(cursor: str) -> int:
    if not cursor:
        return 0
    if not cursor.isdigit() or len(cursor) > 18:
        raise ValueError("invalid cursor")
    return int(cursor)


def _page_bounds(cursor: str, limit: int, budget: Any) -> tuple[int, int]:
    offset = _parse_cursor(cursor)
    size = min(limit or budget.default_batch_size, budget.max_batch_size)
    return offset, size


def _policy_matches(doc: dict[str, Any], action: str, filters: Any) -> bool:
    rule_action = str(doc.get("action") or "").strip()
    if rule_action and rule_action != action:
        return False
    rule_filters = doc.get("filters")
    if isinstance(rule_filters, dict):
        if not isinstance(filters, dict):
            return False
        for key, value in rule_filters.items():
            if filters.get(key) != value:
                return False
    return True


class EnterpriseGraphStore(_EnterprisePort):
    PORT = "GraphStore"

    def add_edge(
        self,
        source: str,
        target: str,
        relation: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        row = {
            "source": source,
            "target": target,
            "relation": relation,
            "scope": self._scope_stamp(),
        }
        if self._oversize(row, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                "INSERT INTO gateway_graph_edges "
                "(tenant_id, scope_id, source, target, relation, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING edge_id",
                (*self._scope_params(), source, target, relation, _now()),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "source": source,
                    "target": target,
                    "edge_id": int(rows[0]["edge_id"]) if rows else 0,
                },
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def neighbors(
        self,
        node_id: str,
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
        if limit > budget.max_batch_size:
            return self._exceeded(
                diagnostics,
                budget,
                start,
                cursor=cursor or "0",
                paginated=True,
                extra={"clamped_to": budget.max_batch_size},
            )

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT source, target, relation, edge_id FROM gateway_graph_edges "
                f"WHERE {self._scope_where()} AND (source = %s OR target = %s) "
                f"ORDER BY edge_id",
                (*self._scope_params(), node_id, node_id),
            )
            matched: list[tuple[str, str, str, int]] = []
            for row in rows:
                edge_id = int(row["edge_id"])
                if row["source"] == node_id:
                    matched.append(
                        (str(row["target"]), str(row["relation"]), "out", edge_id)
                    )
                else:
                    matched.append(
                        (str(row["source"]), str(row["relation"]), "in", edge_id)
                    )
            matched.sort(key=lambda item: (item[0], item[3]))
            items = [
                {"neighbor": neighbor, "relation": relation, "direction": direction}
                for neighbor, relation, direction, _ in matched
            ]
            offset, size = _page_bounds(cursor, limit, budget)
            return self._page(
                items[offset : offset + size],
                len(items),
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run_sql(diagnostics, budget, start, operation)


class _EnterpriseRecordPort(_EnterprisePort):
    TABLE = ""
    ID_COLUMN = ""
    ID_KEY = ""

    def _entry_id(self, entry: dict[str, JsonValue]) -> str:
        for key in (self.ID_KEY, "id"):
            raw = entry.get(key)
            if raw is not None and str(raw).strip():
                return str(raw).strip()
        return uuid.uuid4().hex

    def record(
        self,
        entry: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(
            access,
            diagnostics,
            raw_scope=entry.get("scope"),
            budget=budget,
            start=start,
        ):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        row = {
            "entry": entry,
            "scope": self._visible_scope(access),
            "recorded_at": _now(),
        }
        if self._oversize(row, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)
        key = self._entry_id(entry)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT payload FROM {self.TABLE} WHERE {self._scope_where()} "
                f"AND {self.ID_COLUMN} = %s FOR UPDATE",
                (*self._scope_params(), key),
            )
            current = _loads(rows[0]["payload"]) if rows else {}
            version = int(current.get("version") or 0)
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            payload = {**row, "id": key, "version": version + 1}
            db.execute(
                f"INSERT INTO {self.TABLE} "
                f"(tenant_id, scope_id, {self.ID_COLUMN}, payload, created_at) "
                "VALUES (%s, %s, %s, %s, %s) "
                f"ON CONFLICT (tenant_id, scope_id, {self.ID_COLUMN}) DO UPDATE SET "
                "payload = EXCLUDED.payload, created_at = EXCLUDED.created_at",
                (
                    *self._scope_params(),
                    key,
                    json.dumps(payload, ensure_ascii=False),
                    _now(),
                ),
            )
            counted = db.execute(
                f"SELECT COUNT(*) AS count FROM {self.TABLE} "
                f"WHERE {self._scope_where()}",
                self._scope_params(),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "count": int(counted[0]["count"]) if counted else 1,
                    "id": key,
                    "version": version + 1,
                },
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
        if limit > budget.max_batch_size:
            return self._exceeded(
                diagnostics,
                budget,
                start,
                cursor=cursor or "0",
                paginated=True,
                extra={"clamped_to": budget.max_batch_size},
            )

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            return self._query_page(
                db,
                self.TABLE,
                f"created_at, {self.ID_COLUMN}",
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
                transform=_payload_transform,
            )

        return self._run_sql(diagnostics, budget, start, operation)


class EnterpriseUsageStore(_EnterpriseRecordPort):
    PORT = "UsageStore"
    TABLE = "gateway_usage_events"
    ID_COLUMN = "event_id"
    ID_KEY = "event_id"


class EnterpriseQualityStore(_EnterpriseRecordPort):
    PORT = "QualityStore"
    TABLE = "gateway_quality_records"
    ID_COLUMN = "record_id"
    ID_KEY = "record_id"


class EnterpriseProjectGraphStore(_EnterprisePort):
    PORT = "ProjectGraphStore"

    def upsert(
        self,
        symbol: str,
        entry: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        row = {
            "symbol": symbol,
            "entry": entry,
            "scope": self._visible_scope(access),
        }
        if self._oversize(row, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT payload FROM gateway_project_graph "
                f"WHERE {self._scope_where()} AND node_id = %s FOR UPDATE",
                (*self._scope_params(), symbol),
            )
            current = _loads(rows[0]["payload"]) if rows else {}
            if rows and current.get("scope") and current["scope"] != self.scope_id:
                return self._error(diagnostics, budget, start, SCOPE_INVALID)
            version = int(current.get("version") or 0)
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            payload = {**row, "version": version + 1}
            db.execute(
                "INSERT INTO gateway_project_graph "
                "(tenant_id, scope_id, node_id, payload, updated_at) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, scope_id, node_id) DO UPDATE SET "
                "payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at",
                (
                    *self._scope_params(),
                    symbol,
                    json.dumps(payload, ensure_ascii=False),
                    _now(),
                ),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"symbol": symbol, "version": version + 1})

        return self._run_sql(diagnostics, budget, start, operation)

    def query(
        self,
        symbol: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        cursor: str = "",
        limit: int = 0,
        fulltext: bool = False,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        capability = Capability.FULLTEXT if fulltext else Capability.GRAPH_TRAVERSAL
        unsupported = self._require(capability, diagnostics, budget, start)
        if unsupported is not None:
            return unsupported
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if limit > budget.max_batch_size:
            return self._exceeded(
                diagnostics,
                budget,
                start,
                cursor=cursor or "0",
                paginated=True,
                extra={"clamped_to": budget.max_batch_size},
            )
        needle = str(symbol).strip().lower()
        extra_where = ""
        extra_params: tuple[Any, ...] = ()
        if needle:
            pattern = _like_pattern(needle)
            if fulltext:
                extra_where = (
                    " AND (LOWER(node_id) LIKE %s ESCAPE '\\' "
                    "OR LOWER(payload) LIKE %s ESCAPE '\\')"
                )
                extra_params = (pattern, pattern)
            else:
                extra_where = " AND LOWER(node_id) LIKE %s ESCAPE '\\'"
                extra_params = (pattern,)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            return self._query_page(
                db,
                "gateway_project_graph",
                "node_id",
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
                extra_where=extra_where,
                extra_params=extra_params,
                transform=_payload_transform,
            )

        return self._run_sql(diagnostics, budget, start, operation)


class EnterprisePolicy(_EnterprisePort):
    PORT = "Policy"

    def set_policy(
        self,
        policy_id: str,
        doc: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(
            access, diagnostics, raw_scope=doc.get("scope"), budget=budget, start=start
        ):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if not policy_id.strip():
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        row = {"doc": doc, "scope": self._visible_scope(access)}
        if self._oversize(row, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT payload FROM gateway_policy_docs "
                f"WHERE {self._scope_where()} AND policy_id = %s FOR UPDATE",
                (*self._scope_params(), policy_id),
            )
            current = _loads(rows[0]["payload"]) if rows else {}
            version = int(current.get("version") or 0)
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            payload = {**row, "version": version + 1}
            db.execute(
                "INSERT INTO gateway_policy_docs "
                "(tenant_id, scope_id, policy_id, payload, updated_at) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, scope_id, policy_id) DO UPDATE SET "
                "payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at",
                (
                    *self._scope_params(),
                    policy_id,
                    json.dumps(payload, ensure_ascii=False),
                    _now(),
                ),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics, extra={"policy_id": policy_id, "version": version + 1}
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def get_policy(
        self,
        policy_id: str,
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
                f"SELECT payload FROM gateway_policy_docs "
                f"WHERE {self._scope_where()} AND policy_id = %s",
                (*self._scope_params(), policy_id),
            )
            if not rows:
                return self._error(diagnostics, budget, start, "not_found")
            stored = _loads(rows[0]["payload"])
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "policy_id": policy_id,
                    "document": stored.get("doc", {}),
                    "version": int(stored.get("version") or 0),
                },
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def delete_policy(
        self,
        policy_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT payload FROM gateway_policy_docs "
                f"WHERE {self._scope_where()} AND policy_id = %s FOR UPDATE",
                (*self._scope_params(), policy_id),
            )
            version = int(_loads(rows[0]["payload"]).get("version") or 0) if rows else 0
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            db.execute(
                f"DELETE FROM gateway_policy_docs "
                f"WHERE {self._scope_where()} AND policy_id = %s",
                (*self._scope_params(), policy_id),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"policy_id": policy_id})

        return self._run_sql(diagnostics, budget, start, operation)

    def decide(
        self,
        request: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if "filters" in request:
            unsupported = self._require(Capability.FILTER, diagnostics, budget, start)
            if unsupported is not None:
                return unsupported
        if not self._scope_ok(
            access,
            diagnostics,
            raw_scope=request.get("scope"),
            budget=budget,
            start=start,
        ):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if self._oversize(request, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)
        action = str(request.get("action") or "").strip()
        decision = "allow" if action in ALLOWED_ACTIONS else "deny"

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT policy_id, payload FROM gateway_policy_docs "
                f"WHERE {self._scope_where()} ORDER BY policy_id LIMIT %s",
                (*self._scope_params(), budget.max_batch_size),
            )
            resolved = decision
            matched_policy = ""
            for row in rows:
                doc = _loads(row["payload"]).get("doc")
                if not isinstance(doc, dict):
                    continue
                if not _policy_matches(doc, action, request.get("filters")):
                    continue
                rule = str(doc.get("decision") or "").strip()
                if rule in ("allow", "deny"):
                    resolved = rule
                    matched_policy = str(row["policy_id"])
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={"decision": resolved, "policy_id": matched_policy},
            )

        return self._run_sql(diagnostics, budget, start, operation)


class EnterpriseEmbedder(_EnterprisePort):
    PORT = "Embedder"

    def embed(
        self,
        texts: tuple[str, ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)


class EnterpriseReranker(_EnterprisePort):
    PORT = "Reranker"

    def rank(
        self,
        pairs: tuple[tuple[str, str], ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)
