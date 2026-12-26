"""Scope hierarchy resolution, request identity bindings and scope filters."""

from __future__ import annotations

import contextvars
import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
    tenant_scope_id,
    validate_scope_id,
)

OWNER_SCOPE_FIELD = "owner_scope_id"
VISIBILITY_SCOPE_FIELD = "visibility_scope_id"
SCOPE_FIELD = "scope_id"
_LEGACY_VISIBLE_FIELDS = (OWNER_SCOPE_FIELD, VISIBILITY_SCOPE_FIELD, SCOPE_FIELD)

_CURRENT_PRINCIPAL: contextvars.ContextVar[Principal | None] = contextvars.ContextVar(
    "agent_gateway_principal", default=None
)
_CURRENT_SCOPE: contextvars.ContextVar[ScopeRef | None] = contextvars.ContextVar(
    "agent_gateway_scope", default=None
)
_CURRENT_FILTER: contextvars.ContextVar[ScopeFilter | None] = contextvars.ContextVar(
    "agent_gateway_scope_filter", default=None
)


def current_principal() -> Principal | None:
    return _CURRENT_PRINCIPAL.get()


def current_scope_ref() -> ScopeRef | None:
    return _CURRENT_SCOPE.get()


def current_scope_filter() -> ScopeFilter | None:
    return _CURRENT_FILTER.get()


def legacy_unscoped_visible() -> bool:
    principal = current_principal()
    return principal is None or principal.mode == "local"


@contextmanager
def bind_principal(principal: Principal | None) -> Iterator[Principal | None]:
    token = _CURRENT_PRINCIPAL.set(principal)
    try:
        yield principal
    finally:
        _CURRENT_PRINCIPAL.reset(token)


@contextmanager
def bind_scope(scope: ScopeRef | None) -> Iterator[ScopeRef | None]:
    token = _CURRENT_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _CURRENT_SCOPE.reset(token)


@contextmanager
def bind_scope_filter(scope_filter: ScopeFilter | None) -> Iterator[ScopeFilter | None]:
    token = _CURRENT_FILTER.set(scope_filter)
    try:
        yield scope_filter
    finally:
        _CURRENT_FILTER.reset(token)


@contextmanager
def bind_identity(
    principal: Principal | None,
    scope: ScopeRef | None = None,
    scope_filter: ScopeFilter | None = None,
) -> Iterator[tuple[Principal | None, ScopeRef | None, ScopeFilter | None]]:
    tokens = (
        _CURRENT_PRINCIPAL.set(principal),
        _CURRENT_SCOPE.set(scope),
        _CURRENT_FILTER.set(scope_filter),
    )
    try:
        yield principal, scope, scope_filter
    finally:
        _CURRENT_FILTER.reset(tokens[2])
        _CURRENT_SCOPE.reset(tokens[1])
        _CURRENT_PRINCIPAL.reset(tokens[0])


@dataclass(frozen=True)
class ScopeNode:
    scope_id: str
    tenant_id: str
    scope_type: str
    parent_scope_id: str = ""
    owner_user_id: str = ""
    name: str = ""


def _scopes_table_exists(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scopes'"
    ).fetchone()
    return row is not None


def _connection_for_context(context: Any) -> sqlite3.Connection | None:
    if context is None:
        return None
    from agent_gateway.core import storage

    root = str(getattr(context, "root", "") or "")
    if not root:
        return None
    path = Path(root) / storage.MEMORY_GRAPH_DB
    if not path.is_file():
        return None
    try:
        return sqlite3.connect(str(path))
    except sqlite3.Error:
        return None


def _fallback_scope_connection() -> sqlite3.Connection | None:
    from agent_gateway.core.tenant import current_tenant_context

    return _connection_for_context(current_tenant_context())


def _scope_nodes(
    connection: sqlite3.Connection, tenant_id: str
) -> dict[str, ScopeNode]:
    if not _scopes_table_exists(connection):
        return {}
    rows = connection.execute(
        "SELECT scope_id, tenant_id, scope_type, parent_scope_id, owner_user_id, name "
        "FROM scopes WHERE tenant_id=?",
        (tenant_id,),
    ).fetchall()
    return {
        str(row[0]): ScopeNode(
            scope_id=str(row[0]),
            tenant_id=str(row[1]),
            scope_type=str(row[2] or "custom"),
            parent_scope_id=str(row[3] or ""),
            owner_user_id=str(row[4] or ""),
            name=str(row[5] or ""),
        )
        for row in rows
    }


def ensure_personal_scope(connection: sqlite3.Connection, principal: Principal) -> str:
    scope_id = personal_scope_id(principal.tenant_id, principal.user_id)
    if not _scopes_table_exists(connection):
        return scope_id
    row = connection.execute(
        "SELECT 1 FROM scopes WHERE scope_id=?", (scope_id,)
    ).fetchone()
    if row is None:
        now = __import__("datetime").datetime.now().isoformat()
        connection.execute(
            "INSERT INTO scopes (scope_id, tenant_id, scope_type, parent_scope_id, "
            "owner_user_id, name, config_json, created_at, updated_at) "
            "VALUES (?, ?, 'personal', ?, ?, ?, '{}', ?, ?) ON CONFLICT(scope_id) DO NOTHING",
            (
                scope_id,
                principal.tenant_id,
                tenant_scope_id(principal.tenant_id),
                principal.user_id,
                principal.user_id,
                now,
                now,
            ),
        )
    return scope_id


def readable_scopes(
    principal: Principal, connection: sqlite3.Connection | None = None
) -> frozenset[str]:
    if connection is None:
        fallback = _fallback_scope_connection()
        if fallback is not None:
            try:
                return readable_scopes(principal, fallback)
            finally:
                fallback.close()
        return frozenset(principal.readable_scope_ids)
    ensure_personal_scope(connection, principal)
    nodes = _scope_nodes(connection, principal.tenant_id)
    if not nodes:
        return frozenset(principal.readable_scope_ids)
    standard = {
        tenant_scope_id(principal.tenant_id),
        tenant_public_scope_id(principal.tenant_id),
        personal_scope_id(principal.tenant_id, principal.user_id),
    }
    allowed = {
        scope
        for scope in principal.readable_scope_ids
        if scope in nodes or scope in standard
    }
    changed = True
    while changed:
        changed = False
        for node in nodes.values():
            if node.parent_scope_id not in allowed or node.scope_id in allowed:
                continue
            if (
                node.scope_type == "personal"
                and node.owner_user_id != principal.user_id
            ):
                continue
            allowed.add(node.scope_id)
            changed = True
    return frozenset(allowed)


def resolve_scope(
    principal: Principal,
    active_scope_id: str | None,
    connection: sqlite3.Connection | None = None,
) -> ScopeRef:
    readable = readable_scopes(principal, connection)
    requested = active_scope_id or principal.active_scope_id
    if not requested:
        raise ScopeError("active scope is required")
    requested = validate_scope_id(requested)
    if requested not in readable:
        raise ScopeError("scope is not readable")
    return ScopeRef(
        tenant_id=principal.tenant_id,
        scope_id=requested,
        user_id=principal.user_id,
    )


def scope_filter_for(
    principal: Principal,
    mode: str,
    connection: sqlite3.Connection | None = None,
    *,
    active_scope_id: str | None = None,
) -> ScopeFilter:
    readable = readable_scopes(principal, connection)
    active = resolve_scope(principal, active_scope_id, connection).scope_id
    personal = personal_scope_id(principal.tenant_id, principal.user_id)
    writable = tuple(
        scope for scope in (principal.writable_scope_ids or ()) if scope in readable
    )
    if mode == "personal":
        if personal not in readable:
            raise ScopeError("personal scope is not authorized")
        return ScopeFilter(
            tenant_id=principal.tenant_id,
            readable_scope_ids=(personal,),
            active_scope_id=personal,
            mode="personal",
            writable_scope_ids=(personal,) if personal in writable else (),
        )
    if mode == "authorized":
        ordered = [scope for scope in principal.readable_scope_ids if scope in readable]
        ordered.extend(sorted(readable - set(ordered)))
        active_value = active if active in readable else ordered[0]
        return ScopeFilter(
            tenant_id=principal.tenant_id,
            readable_scope_ids=tuple(ordered),
            active_scope_id=active_value,
            mode="authorized",
            writable_scope_ids=writable,
        )
    if mode == "global":
        public = tenant_public_scope_id(principal.tenant_id)
        if public not in readable:
            raise ScopeError("global scope is not authorized")
        return ScopeFilter(
            tenant_id=principal.tenant_id,
            readable_scope_ids=(public,),
            active_scope_id=public,
            mode="global",
            writable_scope_ids=(public,) if public in writable else (),
        )
    raise ScopeError(f"unknown scope mode: {mode!r}")


def resolve_retrieval_mode(
    requested: str,
    principal: Principal,
    project_config: Any | None = None,
    connection: sqlite3.Connection | None = None,
    *,
    project_scope_id: str = "",
) -> ScopeFilter:
    """Resolve a retrieval mode without exceeding the principal's grants."""
    project_mode = str(getattr(project_config, "retrieval_mode", "") or "").strip()
    project_tenant = str(getattr(project_config, "tenant", "") or "").strip()
    if project_tenant and project_tenant != principal.tenant_id:
        raise ScopeError("project tenant does not match principal")
    mode = str(requested or "").strip() or project_mode or "personal"
    if mode not in ("personal", "authorized", "global"):
        raise ScopeError(f"unknown retrieval mode: {mode!r}")
    if project_mode:
        if project_mode not in ("personal", "authorized", "global"):
            raise ScopeError(f"unknown project retrieval mode: {project_mode!r}")
        if project_mode != mode:
            scope_filter_for(principal, project_mode, connection)
    base = scope_filter_for(principal, mode, connection)
    target = str(project_scope_id or "").strip()
    if not target or target == base.active_scope_id:
        return base
    local = principal.mode == "local"
    readable = list(base.readable_scope_ids)
    if target not in readable:
        if not local and not principal.has_scope(target):
            raise ScopeError(
                "project memory scope is not readable", code="scope_forbidden"
            )
        readable.append(target)
    writable = list(base.writable_scope_ids or ())
    if target not in writable and (local or principal.can_write(target)):
        writable.append(target)
    return ScopeFilter(
        tenant_id=principal.tenant_id,
        readable_scope_ids=tuple(readable),
        active_scope_id=target,
        mode=base.mode,
        writable_scope_ids=tuple(writable),
    )


def scope_filter_for_context(
    context: Any,
    connection: sqlite3.Connection | None = None,
    *,
    mode: str | None = None,
) -> ScopeFilter:
    bound = current_scope_filter()
    if bound is not None and mode is None:
        return bound
    principal = current_principal()
    if principal is None:
        principal = Principal.local(
            str(getattr(context, "tenant_id", "local") or "local"),
            str(getattr(context, "user_id", "") or ""),
        )
    selected = mode or "authorized"
    opened = False
    if connection is None:
        connection = _connection_for_context(context)
        opened = connection is not None
    try:
        return scope_filter_for(principal, selected, connection)
    finally:
        if opened and connection is not None:
            connection.close()


def tenant_wide_scope_filter(
    context: Any, connection: sqlite3.Connection | None = None
) -> ScopeFilter:
    """Internal tenant job view across every scope known for one tenant."""
    tenant_id = str(getattr(context, "tenant_id", "local") or "local")
    opened = False
    if connection is None:
        connection = _connection_for_context(context)
        opened = connection is not None
    scopes: set[str] = {
        tenant_scope_id(tenant_id),
        tenant_public_scope_id(tenant_id),
    }
    user_id = str(getattr(context, "user_id", "") or "")
    if user_id:
        scopes.add(personal_scope_id(tenant_id, user_id))
    try:
        if connection is not None:
            if _scopes_table_exists(connection):
                rows = connection.execute(
                    "SELECT scope_id FROM scopes WHERE tenant_id=?", (tenant_id,)
                ).fetchall()
                scopes.update(str(row[0]) for row in rows if str(row[0]))
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_nodes'"
            ).fetchone()
            if table is not None:
                rows = connection.execute(
                    "SELECT DISTINCT owner_scope_id FROM memory_nodes "
                    "UNION SELECT DISTINCT visibility_scope_id FROM memory_nodes"
                ).fetchall()
                scopes.update(str(row[0]) for row in rows if str(row[0]))
    finally:
        if opened and connection is not None:
            connection.close()
    ordered = tuple(sorted(scopes))
    active = (
        tenant_scope_id(tenant_id)
        if tenant_scope_id(tenant_id) in scopes
        else ordered[0]
    )
    return ScopeFilter(
        tenant_id=tenant_id,
        readable_scope_ids=ordered,
        active_scope_id=active,
        mode="authorized",
        writable_scope_ids=ordered,
    )


def active_scope_id(context: Any, connection: sqlite3.Connection | None = None) -> str:
    bound = current_scope_ref()
    if bound is not None:
        return bound.scope_id
    return scope_filter_for_context(context, connection).active_scope_id


def request_scope_id(
    context: Any = None,
    connection: sqlite3.Connection | None = None,
) -> str:
    """Active scope for the bound request; unscoped legacy calls return empty."""
    bound = current_scope_ref()
    if bound is not None:
        return bound.scope_id
    filt = current_scope_filter()
    if filt is not None:
        return filt.active_scope_id
    principal = current_principal()
    if principal is not None:
        return principal.active_scope_id
    if context is None:
        from agent_gateway.core.tenant import current_tenant_context

        context = current_tenant_context()
    if context is not None:
        user_id = str(getattr(context, "user_id", "") or "")
        tenant_id = str(getattr(context, "tenant_id", "local") or "local")
        if user_id:
            return personal_scope_id(tenant_id, user_id)
    return ""


def scope_visible(
    scope_id: str | None,
    scope_filter: ScopeFilter,
    *,
    legacy_user_id: str = "",
    owner_user_id: str = "",
) -> bool:
    if scope_id:
        return scope_filter.contains(scope_id)
    if legacy_user_id and owner_user_id:
        return legacy_user_id == owner_user_id
    return False


def metadata_visible(meta: Mapping[str, Any] | None, scope_filter: ScopeFilter) -> bool:
    values = meta or {}
    owner = str(values.get(OWNER_SCOPE_FIELD) or values.get(SCOPE_FIELD) or "")
    visibility = str(values.get(VISIBILITY_SCOPE_FIELD) or owner or "")
    if owner or visibility:
        return scope_filter.contains(owner or visibility) or scope_filter.contains(
            visibility
        )
    principal = current_principal()
    if principal is None or principal.mode == "local":
        return True
    legacy_user = str(values.get("user_id") or values.get("owner_user_id") or "")
    return bool(legacy_user and legacy_user == principal.user_id)


def metadata_writable(
    meta: Mapping[str, Any] | None, scope_filter: ScopeFilter
) -> bool:
    """Whether a row in this metadata may be mutated by the bound caller."""
    values = meta or {}
    owner = str(values.get(OWNER_SCOPE_FIELD) or values.get(SCOPE_FIELD) or "")
    visibility = str(values.get(VISIBILITY_SCOPE_FIELD) or owner or "")
    target = owner or visibility
    if target:
        return scope_filter.can_write(target)
    principal = current_principal()
    if principal is None or principal.mode == "local":
        return scope_filter.can_write(scope_filter.active_scope_id)
    legacy_user = str(values.get("user_id") or values.get("owner_user_id") or "")
    return bool(
        legacy_user
        and legacy_user == principal.user_id
        and scope_filter.can_write(scope_filter.active_scope_id)
    )


def row_writable(
    owner_scope_id: str,
    visibility_scope_id: str,
    scope_filter: ScopeFilter,
) -> bool:
    if owner_scope_id:
        return scope_filter.can_write(owner_scope_id)
    if visibility_scope_id:
        return scope_filter.can_write(visibility_scope_id)
    return False


def node_visible(node: Mapping[str, Any] | None, scope_filter: ScopeFilter) -> bool:
    if node is None:
        return False
    owner = str(node.get(OWNER_SCOPE_FIELD) or "")
    visibility = str(node.get(VISIBILITY_SCOPE_FIELD) or owner or "")
    if owner or visibility:
        return scope_filter.contains(owner) or scope_filter.contains(visibility)
    meta = node.get("metadata")
    if isinstance(meta, str) and meta.strip().startswith("{"):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = None
    return metadata_visible(meta if isinstance(meta, Mapping) else None, scope_filter)


def row_scope_visible(
    owner_scope_id: str,
    visibility_scope_id: str,
    scope_filter: ScopeFilter,
    *,
    legacy_user_id: str = "",
    owner_user_id: str = "",
) -> bool:
    if owner_scope_id or visibility_scope_id:
        return scope_filter.contains(owner_scope_id) or scope_filter.contains(
            visibility_scope_id
        )
    return scope_visible(
        "",
        scope_filter,
        legacy_user_id=legacy_user_id,
        owner_user_id=owner_user_id,
    )
