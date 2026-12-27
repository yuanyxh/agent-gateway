"""Shared scope filter SQL for usage queries."""

from __future__ import annotations

from agent_gateway.core.principal import Principal, ScopeFilter
from agent_gateway.core.tenant import TenantContext


def usage_scope_sql(
    context: TenantContext,
    principal: Principal | None,
    scope_filter: ScopeFilter | None,
) -> tuple[str, list[object]]:
    """Return the SQL predicate and params restricting usage rows to readable scopes."""
    if principal is None or principal.mode == "local":
        return "", []
    scopes = list(
        scope_filter.readable_scope_ids
        if scope_filter is not None
        else principal.readable_scope_ids
    )
    if not scopes:
        return "1=0", []
    marks = ",".join("?" for _ in scopes)
    sql = (
        f"tenant_id=? AND (scope_id IN ({marks}) "
        "OR (COALESCE(scope_id, '') = '' AND user_id=?))"
    )
    return sql, [context.tenant_id, *scopes, context.user_id]
