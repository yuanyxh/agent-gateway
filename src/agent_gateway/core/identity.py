"""Identity fields attached to every observability signal."""

from __future__ import annotations

from agent_gateway.core.scope import (
    bound_scope_id,
    current_principal,
    current_scope_filter,
    current_scope_ref,
)
from agent_gateway.core.tenant import LOCAL_TENANT_ID, current_tenant_context

IDENTITY_FIELDS: tuple[str, ...] = (
    "tenant_id",
    "user_id",
    "scope_id",
    "agent_id",
)


def current_identity() -> dict[str, str]:
    """Resolve the four identity fields from the current bound context."""
    context = current_tenant_context()
    principal = current_principal()
    scope_ref = current_scope_ref()
    scope_filter = current_scope_filter()
    tenant_id = (
        str(getattr(principal, "tenant_id", "") or "")
        or str(getattr(context, "tenant_id", "") or "")
        or str(getattr(scope_ref, "tenant_id", "") or "")
        or str(getattr(scope_filter, "tenant_id", "") or "")
        or LOCAL_TENANT_ID
    )
    user_id = (
        str(getattr(principal, "user_id", "") or "")
        or str(getattr(context, "user_id", "") or "")
        or str(getattr(scope_ref, "owner_user_id", "") or "")
    )
    agent_id = str(getattr(principal, "agent_id", "") or "")
    scope_id = bound_scope_id(context)
    if not scope_id:
        scope_id = str(getattr(scope_ref, "scope_id", "") or "") or str(
            getattr(scope_filter, "active_scope_id", "") or ""
        )
        if tenant_id == LOCAL_TENANT_ID:
            scope_id = ""
    return {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "scope_id": scope_id,
        "agent_id": agent_id,
    }


def identity_for_payload(payload: object = None) -> dict[str, str]:
    """Return authoritative bound identity; payload identity values never override it."""
    return current_identity()


def log_identity() -> dict[str, str]:
    """Return trace id and the four identity fields for a structured log line."""
    from agent_gateway.core import trace_context

    return {"trace_id": trace_context.current() or "", **current_identity()}
