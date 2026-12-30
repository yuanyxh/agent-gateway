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

    def _tenant_predicate() -> tuple[str, list[object]]:
        return (
            "COALESCE(tenant_id, '') = ?",
            [context.tenant_id],
        )

    if principal is None or principal.mode == "local":
        return _tenant_predicate()
    if principal.tenant_id != context.tenant_id:
        return "1=0", []
    scopes = list(
        scope_filter.readable_scope_ids
        if scope_filter is not None
        else principal.readable_scope_ids
    )
    if not scopes:
        return "1=0", []
    marks = ",".join("?" for _ in scopes)
    sql = (
        f"COALESCE(tenant_id, '') = ? AND (scope_id IN ({marks}) "
        "OR (COALESCE(scope_id, '') = '' AND COALESCE(user_id, '') = ?))"
    )
    return sql, [context.tenant_id, *scopes, principal.user_id]
