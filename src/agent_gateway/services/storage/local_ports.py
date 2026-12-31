"""Local reference adapters for the remaining twelve storage and model ports."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from agent_gateway.core import trace_context
from agent_gateway.core.config import notes_dir
from agent_gateway.core.conventions import (
    ERROR_BUDGET_EXCEEDED,
    TRACE_ID_PATTERN,
    new_trace_id,
)
from agent_gateway.core.memory_domain import AccessPolicy, Diagnostics, MemoryRecord
from agent_gateway.core.platform import PlatformLockBusy, file_lock
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import (
    bound_scope_id,
    current_principal,
    current_scope_filter,
    current_scope_ref,
)
from agent_gateway.core.storage_ports import (
    PORT_CAPABILITIES,
    Capability,
    PortBudget,
)
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.core.types import BoundaryError, JsonValue
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event

SCOPE_INVALID = "scope_invalid"
CAPABILITY_UNSUPPORTED = "capability_unsupported"
INVALID_REQUEST = "invalid_request"
LEASE_HELD = "lease_held"
EMBED_DIMS = 16
ALLOWED_ACTIONS = frozenset({"read", "write", "recall", "search", "list"})


def _inside(root: Path, candidate: Path) -> Path:
    base = Path(os.path.realpath(str(root)))
    resolved = Path(os.path.realpath(str(candidate)))
    if resolved != base and base not in resolved.parents:
        raise BoundaryError("storage.scope", "scope_invalid: path escapes root")
    return resolved


def _port_scope(context: Any = None, tenant_id: str = "") -> str:
    """Resolve the active scope without bound_scope_id (always empty for local)."""
    ctx = context if context is not None else current_tenant_context()
    tenant = tenant_id or str(getattr(ctx, "tenant_id", "") or "")
    raw = getattr(ctx, "scope_id", "")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    ref = current_scope_ref()
    if ref is not None and (not tenant or ref.tenant_id == tenant):
        return ref.scope_id
    filt = current_scope_filter()
    if filt is not None and (not tenant or filt.tenant_id == tenant):
        if filt.active_scope_id:
            return filt.active_scope_id
        if filt.readable_scope_ids:
            return filt.readable_scope_ids[0]
    principal = current_principal()
    if principal is not None and (not tenant or principal.tenant_id == tenant):
        if principal.active_scope_id:
            return principal.active_scope_id
        if principal.readable_scope_ids:
            return principal.readable_scope_ids[0]
    bound = bound_scope_id(ctx)
    if bound:
        return bound
    return tenant_public_scope_id(tenant or "local")


def _scope_of(raw: Any) -> ScopeRef | None:
    if isinstance(raw, ScopeRef):
        return raw
    if not isinstance(raw, dict):
        return None
    tenant = raw.get("tenant_id")
    scope = raw.get("scope_id")
    if tenant is None or scope is None:
        return None
    try:
        return ScopeRef(
            tenant_id=str(tenant),
            scope_id=str(scope),
            user_id=str(raw.get("user_id") or ""),
        )
    except ScopeError:
        return None


def _ok(
    diagnostics: Diagnostics,
    *,
    reason_code: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, JsonValue]:
    payload: dict[str, Any] = {
        "ok": True,
        "reason_code": reason_code,
        "trace_id": diagnostics.trace_id,
        "request_id": diagnostics.request_id,
    }
    if extra:
        payload.update(extra)
    return cast(dict[str, JsonValue], payload)


class _LocalPort:
    PORT: str = ""
    FILENAME: str = ""

    def __init__(self, context: Any = None) -> None:
        self.context = context
        raw = notes_dir(context)
        if not raw and hasattr(context, "path"):
            raw = str(context.path("data/notes"))
        self.root = Path(os.path.realpath(raw)) if raw else Path.cwd().resolve()
        self.tenant_id = self._tenant_id()
        self.scope_id = _port_scope(context, self.tenant_id)
        self.scope_key = f"{self.tenant_id or 'local'}\0{self.scope_id}"

    def _budget(self, diagnostics: Diagnostics) -> PortBudget:
        budget = calibrated_budget(
            self.PORT,
            trace_id=diagnostics.trace_id,
            request_id=diagnostics.request_id,
        )
        PORT_CAPABILITIES[self.PORT].validate_budget(budget)
        return budget

    def _tenant_id(self) -> str:
        context = self.context if self.context is not None else current_tenant_context()
        return str(getattr(context, "tenant_id", "") or "")

    def _visible_scope(self, access: AccessPolicy) -> str:
        filt = access.scope_filter
        return (
            filt.active_scope_id
            or (filt.readable_scope_ids[0] if filt.readable_scope_ids else "")
            or self.scope_id
        )

    def _scope_stamp(self) -> dict[str, str]:
        return {"tenant_id": self.tenant_id, "scope_id": self.scope_id}

    def _scope_ok(
        self,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        *,
        scope: ScopeRef | None = None,
        raw_scope: Any = None,
        budget: PortBudget | None = None,
        start: float = 0.0,
    ) -> bool:
        tenant = self.tenant_id
        active = self._visible_scope(access)
        readable = access.scope_filter.readable_scope_ids
        ok = (
            (not tenant or access.principal.tenant_id == tenant)
            and (
                not access.scope_filter.tenant_id
                or not tenant
                or access.scope_filter.tenant_id == tenant
            )
            and active == self.scope_id
            and (not readable or active in readable)
        )
        parsed = _scope_of(raw_scope) if raw_scope is not None else scope
        if raw_scope is not None or scope is not None:
            ok = (
                ok
                and parsed is not None
                and parsed.tenant_id == (tenant or access.principal.tenant_id)
                and parsed.scope_id == self.scope_id
                and (not readable or parsed.scope_id in readable)
            )
        if not ok and budget is not None:
            self._emit("storage.port.reject", budget, start, SCOPE_INVALID)
        return ok

    def _row_scope_ok(self, entry: Any, *, strict: bool = False) -> bool:
        if not isinstance(entry, dict):
            return False
        raw = entry.get("scope")
        parsed = _scope_of(raw)
        if parsed is not None:
            return (
                parsed.tenant_id == self.tenant_id and parsed.scope_id == self.scope_id
            )
        if isinstance(raw, str):
            return raw == self.scope_id
        return not strict

    def _emit(
        self,
        kind: str,
        budget: PortBudget,
        start: float,
        reason_code: str | None = None,
    ) -> None:
        elapsed = int((time.monotonic() - start) * 1000) if start else 0
        emit_port_event(kind, budget, elapsed, reason_code=reason_code)

    def _error(
        self,
        diagnostics: Diagnostics,
        budget: PortBudget,
        start: float,
        reason: str,
        *,
        kind: str = "storage.port.reject",
    ) -> dict[str, JsonValue]:
        self._emit(kind, budget, start, reason)
        return cast(
            dict[str, JsonValue],
            {
                "ok": False,
                "reason_code": reason,
                "trace_id": diagnostics.trace_id,
                "request_id": diagnostics.request_id,
            },
        )

    def _exceeded(
        self,
        diagnostics: Diagnostics,
        budget: PortBudget,
        start: float,
        cursor: str = "",
        *,
        paginated: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, JsonValue]:
        self._emit("storage.port.budget_exceeded", budget, start, ERROR_BUDGET_EXCEEDED)
        payload: dict[str, Any] = {
            "ok": False,
            "reason_code": ERROR_BUDGET_EXCEEDED,
            "trace_id": diagnostics.trace_id,
            "request_id": diagnostics.request_id,
        }
        if paginated and budget.pagination_mode == "cursor":
            payload["next_cursor"] = cursor
            payload["truncated"] = True
        if extra:
            payload.update(extra)
        return cast(dict[str, JsonValue], payload)

    def _require(
        self,
        capability: Capability,
        diagnostics: Diagnostics,
        budget: PortBudget,
        start: float,
    ) -> dict[str, JsonValue] | None:
        if capability in PORT_CAPABILITIES[self.PORT].capabilities:
            return None
        return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)

    def _oversize(
        self, value: Any, diagnostics: Diagnostics, budget: PortBudget, start: float
    ) -> bool:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        return len(encoded) > budget.max_item_chars

    def _dir(self, *, create: bool = False) -> Path:
        slug = re.sub(r"[^A-Za-z0-9_-]", "_", self.scope_key)
        digest = hashlib.sha256(self.scope_key.encode("utf-8")).hexdigest()[:8]
        base = self.root / "_ports" / f"{slug}-{digest}"
        _inside(self.root, base)
        if create:
            base.mkdir(parents=True, exist_ok=True)
        return base

    def _path(self, *, create: bool = False) -> Path:
        return _inside(self.root, self._dir(create=create) / self.FILENAME)

    def _read_jsonl(self) -> list[dict[str, Any]]:
        path = self._path()
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except ValueError as exc:
                raise BoundaryError(
                    "storage.state", f"corrupt JSONL state: {path}"
                ) from exc
            if isinstance(parsed, dict):
                rows.append(parsed)
        return rows

    def _atomic_write(self, payload: str) -> None:
        path = self._path(create=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)

    def _write_jsonl(self, rows: list[dict[str, Any]]) -> None:
        payload = "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows
        )
        self._atomic_write(payload)

    def _read_json(self, default: dict[str, Any]) -> dict[str, Any]:
        path = self._path()
        if not path.is_file():
            return dict(default)
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise BoundaryError("storage.state", f"corrupt JSON state: {path}") from exc
        if not isinstance(parsed, dict):
            raise BoundaryError("storage.state", f"corrupt JSON state: {path}")
        return parsed

    def _write_json(self, payload: dict[str, Any]) -> None:
        self._atomic_write(json.dumps(payload, ensure_ascii=False, sort_keys=True))

    def _run(
        self,
        diagnostics: Diagnostics,
        budget: PortBudget,
        start: float,
        operation: Callable[[], dict[str, JsonValue]],
        *,
        write: bool = False,
    ) -> dict[str, JsonValue]:
        if budget.timeout_seconds <= 0:
            return self._exceeded(diagnostics, budget, start)
        try:
            if write:
                with file_lock(
                    self._dir(create=True) / f"{self.FILENAME}.lock",
                    timeout=float(budget.timeout_seconds),
                ):
                    result = operation()
            else:
                result = operation()
        except PlatformLockBusy:
            return self._error(diagnostics, budget, start, "lock_busy")
        except BoundaryError as exc:
            reason = "state_corrupt" if "corrupt" in str(exc) else SCOPE_INVALID
            return self._error(diagnostics, budget, start, reason)
        except ValueError:
            return self._error(diagnostics, budget, start, "state_corrupt")
        if time.monotonic() - start > budget.timeout_seconds:
            return self._exceeded(diagnostics, budget, start)
        return result

    def _paginate(
        self,
        rows: list[dict[str, Any]],
        *,
        cursor: str,
        limit: int,
        diagnostics: Diagnostics,
        budget: PortBudget,
        start: float,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, JsonValue]:
        if limit > budget.max_batch_size:
            return self._exceeded(
                diagnostics,
                budget,
                start,
                paginated=True,
                extra={"clamped_to": budget.max_batch_size},
            )
        offset = int(cursor) if cursor.isdigit() else 0
        size = min(limit or budget.default_batch_size, budget.max_batch_size)
        page = rows[offset : offset + size]
        remaining = len(rows) > offset + size
        next_cursor = str(offset + size) if remaining else ""
        result: dict[str, Any] = {
            "ok": True,
            "items": page,
            "total": len(rows),
            "next_cursor": next_cursor,
            "truncated": remaining,
            "reason_code": ERROR_BUDGET_EXCEEDED if remaining else "",
            "trace_id": diagnostics.trace_id,
            "request_id": diagnostics.request_id,
        }
        if extra:
            result.update(extra)
        self._emit(
            "storage.port.budget_exceeded" if remaining else "storage.port.call",
            budget,
            start,
            ERROR_BUDGET_EXCEEDED if remaining else None,
        )
        return cast(dict[str, JsonValue], result)


class LocalMemoryStore(_LocalPort):
    PORT = "MemoryStore"
    FILENAME = "memory.jsonl"

    def _serialize(self, record: MemoryRecord) -> dict[str, Any]:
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
            "provenance": record.provenance,
            "evidence": list(record.evidence),
            "importance": record.importance,
            "dimensions": record.dimensions,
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

        def operation() -> dict[str, JsonValue]:
            for row in self._read_jsonl():
                if row.get("id") != record_id:
                    continue
                if not self._row_scope_ok(row):
                    return self._error(diagnostics, budget, start, SCOPE_INVALID)
                self._emit("storage.port.call", budget, start)
                return _ok(diagnostics, extra={"record": row})
            return self._error(diagnostics, budget, start, "not_found")

        return self._run(diagnostics, budget, start, operation)

    def put(
        self,
        record: MemoryRecord,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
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

        def operation() -> dict[str, JsonValue]:
            rows = self._read_jsonl()
            for index, row in enumerate(rows):
                if row.get("id") != record.id:
                    continue
                if not self._row_scope_ok(row):
                    return self._error(diagnostics, budget, start, SCOPE_INVALID)
                current_version = int(row.get("version") or 0)
                if expected_version is not None and current_version != expected_version:
                    return self._error(diagnostics, budget, start, "version_conflict")
                duplicate = (
                    current_version == record.version
                    and row.get("content") == record.content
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
                rows[index] = serialized
                self._write_jsonl(rows)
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
            rows.append(serialized)
            self._write_jsonl(rows)
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={"id": record.id, "version": record.version, "duplicate": False},
            )

        return self._run(diagnostics, budget, start, operation, write=True)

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

        def operation() -> dict[str, JsonValue]:
            rows = [row for row in self._read_jsonl() if self._row_scope_ok(row)]
            return self._paginate(
                rows,
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run(diagnostics, budget, start, operation)


class LocalVectorIndex(_LocalPort):
    PORT = "VectorIndex"
    FILENAME = "vectors.jsonl"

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

        def operation() -> dict[str, JsonValue]:
            rows = self._read_jsonl()
            for index, existing in enumerate(rows):
                if existing.get("id") != point_id:
                    continue
                if not self._row_scope_ok(existing):
                    return self._error(diagnostics, budget, start, SCOPE_INVALID)
                rows[index] = row
                self._write_jsonl(rows)
                self._emit("storage.port.call", budget, start)
                return _ok(diagnostics, extra={"id": point_id})
            rows.append(row)
            self._write_jsonl(rows)
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"id": point_id})

        return self._run(diagnostics, budget, start, operation, write=True)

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
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if filters is not None:
            unsupported = self._require(
                Capability.VECTOR_FILTER, diagnostics, budget, start
            )
            if unsupported is not None:
                return unsupported
        norm = math.sqrt(sum(float(value) ** 2 for value in vector))

        def operation() -> dict[str, JsonValue]:
            scores: list[dict[str, Any]] = []
            for row in self._read_jsonl():
                if not self._row_scope_ok(row):
                    continue
                payload = row.get("payload") or {}
                if filters and any(
                    payload.get(key) != value for key, value in filters.items()
                ):
                    continue
                stored = [float(value) for value in row.get("vector") or []]
                stored_norm = math.sqrt(sum(value**2 for value in stored))
                score = (
                    sum(a * b for a, b in zip(vector, stored, strict=False))
                    / (norm * stored_norm)
                    if norm and stored_norm
                    else 0.0
                )
                scores.append(
                    {
                        "id": row.get("id", ""),
                        "score": round(score, 6),
                        "payload": payload,
                    }
                )
            scores.sort(key=lambda item: (-float(item["score"]), str(item["id"])))
            return self._paginate(
                scores,
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run(diagnostics, budget, start, operation)


class LocalGraphStore(_LocalPort):
    PORT = "GraphStore"
    FILENAME = "graph.jsonl"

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

        def operation() -> dict[str, JsonValue]:
            self._write_jsonl([*self._read_jsonl(), row])
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"source": source, "target": target})

        return self._run(diagnostics, budget, start, operation, write=True)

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

        def operation() -> dict[str, JsonValue]:
            items: list[dict[str, Any]] = []
            for row in self._read_jsonl():
                if not self._row_scope_ok(row):
                    continue
                if row.get("source") == node_id:
                    items.append(
                        {
                            "neighbor": row.get("target", ""),
                            "relation": row.get("relation", ""),
                            "direction": "out",
                        }
                    )
                elif row.get("target") == node_id:
                    items.append(
                        {
                            "neighbor": row.get("source", ""),
                            "relation": row.get("relation", ""),
                            "direction": "in",
                        }
                    )
            items.sort(key=lambda item: str(item["neighbor"]))
            return self._paginate(
                items,
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run(diagnostics, budget, start, operation)


class LocalOutbox(_LocalPort):
    PORT = "Outbox"
    FILENAME = "outbox.jsonl"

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

        def operation() -> dict[str, JsonValue]:
            rows = self._read_jsonl()
            if any(
                row.get("idempotency_key") == key and self._row_scope_ok(row)
                for row in rows
            ):
                self._emit("storage.port.call", budget, start)
                return _ok(diagnostics, extra={"id": key, "duplicate": True})
            self._write_jsonl([*rows, entry])
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"id": key, "duplicate": False})

        return self._run(diagnostics, budget, start, operation, write=True)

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

        def operation() -> dict[str, JsonValue]:
            rows = [row for row in self._read_jsonl() if self._row_scope_ok(row)]
            return self._paginate(
                rows,
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run(diagnostics, budget, start, operation)


class LocalSchedulerLease(_LocalPort):
    PORT = "SchedulerLease"
    FILENAME = "leases.json"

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

        def operation() -> dict[str, JsonValue]:
            leases = self._read_json({})
            current = leases.get(lease_id)
            if current is not None and not self._row_scope_ok(current, strict=True):
                return self._error(diagnostics, budget, start, SCOPE_INVALID)
            version = (
                int(current.get("version") or 0) if isinstance(current, dict) else 0
            )
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            if (
                isinstance(current, dict)
                and float(current.get("lease_until") or 0.0) > now
                and str(current.get("owner") or "") != resolved_owner
            ):
                return self._error(diagnostics, budget, start, LEASE_HELD)
            attempts = int((current or {}).get("attempts") or 0) + 1
            next_version = version + 1
            leases[lease_id] = {
                "owner": resolved_owner,
                "lease_until": now + float(ttl_s),
                "heartbeat_at": now,
                "attempts": attempts,
                "version": next_version,
                "scope": self._visible_scope(access),
            }
            self._write_json(leases)
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "lease_id": lease_id,
                    "owner": resolved_owner,
                    "attempts": attempts,
                    "version": next_version,
                },
            )

        return self._run(diagnostics, budget, start, operation, write=True)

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

        def operation() -> dict[str, JsonValue]:
            leases = self._read_json({})
            current = leases.get(lease_id)
            if (
                not isinstance(current, dict)
                or not self._row_scope_ok(current, strict=True)
                or current.get("owner") != resolved_owner
            ):
                return self._error(diagnostics, budget, start, LEASE_HELD)
            version = int(current.get("version") or 0)
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            now = time.time()
            current["heartbeat_at"] = now
            current["lease_until"] = now + float(ttl_s)
            current["version"] = version + 1
            self._write_json(leases)
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={"lease_id": lease_id, "version": version + 1},
            )

        return self._run(diagnostics, budget, start, operation, write=True)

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

        def operation() -> dict[str, JsonValue]:
            leases = self._read_json({})
            current = leases.get(lease_id)
            if (
                not isinstance(current, dict)
                or not self._row_scope_ok(current, strict=True)
                or current.get("owner") != resolved_owner
            ):
                return self._error(diagnostics, budget, start, LEASE_HELD)
            version = int(current.get("version") or 0)
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            leases.pop(lease_id, None)
            self._write_json(leases)
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"lease_id": lease_id})

        return self._run(diagnostics, budget, start, operation, write=True)


class _LocalRecordStore(_LocalPort):
    FILENAME = "records.jsonl"

    def record(
        self,
        entry: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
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
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if self._oversize(row, diagnostics, budget, start):
            return self._exceeded(diagnostics, budget, start)

        def operation() -> dict[str, JsonValue]:
            rows = [*self._read_jsonl(), row]
            self._write_jsonl(rows)
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"count": len(rows)})

        return self._run(diagnostics, budget, start, operation, write=True)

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

        def operation() -> dict[str, JsonValue]:
            rows = [row for row in self._read_jsonl() if self._row_scope_ok(row)]
            return self._paginate(
                rows,
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run(diagnostics, budget, start, operation)


class LocalUsageStore(_LocalRecordStore):
    PORT = "UsageStore"
    FILENAME = "usage.jsonl"


class LocalQualityStore(_LocalRecordStore):
    PORT = "QualityStore"
    FILENAME = "quality.jsonl"


class LocalProjectGraphStore(_LocalPort):
    PORT = "ProjectGraphStore"
    FILENAME = "project_graph.jsonl"

    def upsert(
        self,
        symbol: str,
        entry: dict[str, JsonValue],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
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

        def operation() -> dict[str, JsonValue]:
            rows = self._read_jsonl()
            for index, existing in enumerate(rows):
                if existing.get("symbol") != symbol:
                    continue
                if not self._row_scope_ok(existing):
                    return self._error(diagnostics, budget, start, SCOPE_INVALID)
                rows[index] = row
                self._write_jsonl(rows)
                self._emit("storage.port.call", budget, start)
                return _ok(diagnostics, extra={"symbol": symbol})
            rows.append(row)
            self._write_jsonl(rows)
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"symbol": symbol})

        return self._run(diagnostics, budget, start, operation, write=True)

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
        needle = str(symbol).strip().lower()

        def operation() -> dict[str, JsonValue]:
            rows = [
                row
                for row in self._read_jsonl()
                if self._row_scope_ok(row)
                and (
                    not needle
                    or needle in str(row.get("symbol", "")).lower()
                    or (
                        fulltext
                        and needle
                        in json.dumps(
                            row.get("entry") or {}, ensure_ascii=False
                        ).lower()
                    )
                )
            ]
            rows.sort(key=lambda row: str(row.get("symbol", "")))
            return self._paginate(
                rows,
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run(diagnostics, budget, start, operation)


def _hash_vector(text: str, dims: int = EMBED_DIMS) -> list[float]:
    values = [
        int.from_bytes(
            hashlib.sha256(f"{index}\x00{text}".encode("utf-8")).digest()[:4], "big"
        )
        / float(2**32)
        for index in range(dims)
    ]
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [round(value / norm, 6) for value in values]


class LocalEmbedder(_LocalPort):
    PORT = "Embedder"
    FILENAME = "embedder.json"

    def embed(
        self,
        texts: tuple[str, ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        unsupported = self._require(Capability.BATCH, diagnostics, budget, start)
        if unsupported is not None:
            return unsupported
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if len(texts) > budget.max_batch_size or any(
            len(text) > budget.max_item_chars for text in texts
        ):
            return self._exceeded(diagnostics, budget, start)

        def operation() -> dict[str, JsonValue]:
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "vectors": [_hash_vector(text) for text in texts],
                    "dimensions": EMBED_DIMS,
                    "count": len(texts),
                },
            )

        return self._run(diagnostics, budget, start, operation)


class LocalReranker(_LocalPort):
    PORT = "Reranker"
    FILENAME = "reranker.json"

    def rank(
        self,
        pairs: tuple[tuple[str, str], ...],
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        unsupported = self._require(Capability.BATCH, diagnostics, budget, start)
        if unsupported is not None:
            return unsupported
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if len(pairs) > budget.max_batch_size or any(
            len(query) > budget.max_item_chars or len(text) > budget.max_item_chars
            for query, text in pairs
        ):
            return self._exceeded(diagnostics, budget, start)

        def operation() -> dict[str, JsonValue]:
            items: list[dict[str, Any]] = []
            for index, (query, text) in enumerate(pairs):
                q_tokens = set(re.findall(r"\w+", query.lower()))
                d_tokens = set(re.findall(r"\w+", text.lower()))
                overlap = (
                    len(q_tokens & d_tokens) / len(q_tokens | d_tokens)
                    if q_tokens | d_tokens
                    else 0.0
                )
                items.append({"index": index, "score": round(overlap, 6)})
            items.sort(key=lambda item: (-float(item["score"]), int(item["index"])))
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"items": items})

        return self._run(diagnostics, budget, start, operation)


class LocalPolicy(_LocalPort):
    PORT = "Policy"
    FILENAME = "policy.json"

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

        def operation() -> dict[str, JsonValue]:
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"decision": decision})

        return self._run(diagnostics, budget, start, operation)


class LocalBlobStore(_LocalPort):
    PORT = "BlobStore"
    FILENAME = "blobs.json"

    def put(
        self,
        blob: bytes,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        unsupported = self._require(Capability.SNAPSHOT, diagnostics, budget, start)
        if unsupported is not None:
            return unsupported
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if len(blob) > budget.max_item_chars:
            return self._exceeded(diagnostics, budget, start)
        digest = hashlib.sha256(blob).hexdigest()

        def operation() -> dict[str, JsonValue]:
            blobs = self._read_json({})
            current = blobs.get(digest)
            if current is not None and not self._row_scope_ok(current, strict=True):
                return self._error(diagnostics, budget, start, SCOPE_INVALID)
            version = (
                int(current.get("version") or 0) if isinstance(current, dict) else 0
            )
            if expected_version is not None and version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            blobs[digest] = {
                "encoding": "base64",
                "data": base64.b64encode(blob).decode("ascii"),
                "scope": self._visible_scope(access),
                "version": version + 1,
            }
            self._write_json(blobs)
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "digest": digest,
                    "size": len(blob),
                    "version": version + 1,
                    "duplicate": current is not None,
                },
            )

        return self._run(diagnostics, budget, start, operation, write=True)

    def get(
        self,
        key: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)

        def operation() -> dict[str, JsonValue]:
            entry = self._read_json({}).get(key)
            if not isinstance(entry, dict):
                return self._error(diagnostics, budget, start, "not_found")
            if not self._row_scope_ok(entry, strict=True):
                return self._error(diagnostics, budget, start, SCOPE_INVALID)
            raw = base64.b64decode(str(entry.get("data") or ""), validate=True)
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "blob": base64.b64encode(raw).decode("ascii"),
                    "encoding": "base64",
                    "size": len(raw),
                    "version": int(entry.get("version") or 0),
                },
            )

        return self._run(diagnostics, budget, start, operation)


def port_diagnostics() -> Diagnostics:
    trace = trace_context.current()
    if not re.fullmatch(TRACE_ID_PATTERN, trace):
        trace = new_trace_id()
    return Diagnostics(trace_id=trace, request_id=trace)


def port_access(context: Any = None, scope_id: str = "") -> AccessPolicy:
    ctx = context or current_tenant_context() or TenantContext.default_local()
    tenant = str(getattr(ctx, "tenant_id", "") or "local")
    scope = scope_id or _port_scope(ctx, tenant)
    principal = Principal(
        tenant_id=tenant,
        user_id=str(getattr(ctx, "user_id", "") or ""),
        readable_scope_ids=(scope,),
        agent_id="local",
    )
    return AccessPolicy(
        principal=principal,
        scope_filter=ScopeFilter(tenant_id=tenant, readable_scope_ids=(scope,)),
        mode="personal",
        diagnostics=port_diagnostics(),
    )


def _make_factory(
    adapter: type[_LocalPort],
) -> Callable[[TenantContext | None], _LocalPort]:
    def factory(context: TenantContext | None) -> _LocalPort:
        return adapter(context)

    return factory


def register_local_ports() -> None:
    from agent_gateway.services.storage import register_backend_ports, register_port

    factories: dict[str, type[_LocalPort]] = {
        "MemoryStore": LocalMemoryStore,
        "VectorIndex": LocalVectorIndex,
        "GraphStore": LocalGraphStore,
        "Outbox": LocalOutbox,
        "SchedulerLease": LocalSchedulerLease,
        "UsageStore": LocalUsageStore,
        "QualityStore": LocalQualityStore,
        "ProjectGraphStore": LocalProjectGraphStore,
        "Embedder": LocalEmbedder,
        "Reranker": LocalReranker,
        "Policy": LocalPolicy,
        "BlobStore": LocalBlobStore,
    }
    for name, adapter in factories.items():
        register_port(name, _make_factory(adapter))
    register_backend_ports()
