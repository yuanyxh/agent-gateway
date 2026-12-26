"""Central access policy helpers for role and scope write checks."""

from __future__ import annotations

from agent_gateway.core.conventions import (
    ERROR_SCOPE_FORBIDDEN,
    ERROR_UNAUTHORIZED,
)
from agent_gateway.core.principal import Principal, ScopeError, ScopeFilter
from agent_gateway.core.scope import current_principal, current_scope_filter


def is_admin(principal: Principal | None) -> bool:
    if principal is None:
        return False
    return principal.mode == "local" or "admin" in principal.roles


def require_admin(principal: Principal | None = None) -> Principal | None:
    actor = principal if principal is not None else current_principal()
    if not is_admin(actor):
        raise ScopeError("admin role required", code=ERROR_UNAUTHORIZED)
    return actor


def require_scope_write(
    scope_filter: ScopeFilter | None,
    scope_id: str,
) -> None:
    filt = scope_filter if scope_filter is not None else current_scope_filter()
    if filt is None:
        raise ScopeError("scope is not writable", code=ERROR_SCOPE_FORBIDDEN)
    if not filt.can_write(scope_id):
        raise ScopeError("scope is not writable", code=ERROR_SCOPE_FORBIDDEN)
