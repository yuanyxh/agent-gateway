"""Tenant-isolated project graph state and project-local declarative config."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.principal import ScopeError

DEFAULT_STATE_DIR = ".agent-gateway"
GRAPH_DB = "graph.sqlite"
PROJECT_CONFIG = "config.json"
TENANT_STATE_DIR_TEMPLATE = "projects/<sha256(realpath(project_root))[:16]>"


def context_or_default(context: Any = None) -> Any:
    if context is not None:
        return context
    from agent_gateway.core.tenant import (
        TenantContext,
        current_tenant_context,
        tenant_from_env,
    )

    ctx = current_tenant_context()
    if ctx is not None:
        return ctx
    tenant_id = (os.environ.get("GATEWAY_TENANT_ID") or "").strip()
    if tenant_id and tenant_id != "local":
        return tenant_from_env()
    return TenantContext.default_local()


def _name(context: Any) -> str:
    raw = (os.environ.get("GATEWAY_PROJECT_DIR") or "").strip()
    if raw:
        return raw
    node = config.raw("graph.stateDir", DEFAULT_STATE_DIR, context=context)
    if isinstance(node, str) and node.strip() and node.strip() != DEFAULT_STATE_DIR:
        return node.strip()
    # The default stateDir value is the legacy project-local directory; the
    # tenant-scoped default below always applies unless explicitly overridden.
    return ""


def _project_digest(project_root: str) -> str:
    canonical = os.path.realpath(project_root)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def project_state_dir(project_root: str, context: Any = None) -> Path:
    ctx = context_or_default(context)
    tenant_root = os.path.realpath(str(getattr(ctx, "root", "") or ""))
    if not tenant_root:
        raise ScopeError("tenant root is required", code="project_path_denied")
    raw = _name(ctx)
    if raw:
        expanded = os.path.expanduser(raw)
        if os.path.isabs(expanded):
            raise ScopeError(
                "project state dir must be relative", code="project_path_denied"
            )
        candidate = os.path.abspath(os.path.join(tenant_root, expanded))
        resolved = os.path.realpath(candidate)
        try:
            inside = (
                os.path.commonpath([candidate, tenant_root]) == tenant_root
                and os.path.commonpath([resolved, tenant_root]) == tenant_root
            )
        except ValueError:
            inside = False
        if not inside or candidate == tenant_root or resolved == tenant_root:
            raise ScopeError(
                "project state dir escapes tenant root", code="project_path_denied"
            )
        return Path(resolved)
    return Path(tenant_root) / "projects" / _project_digest(project_root)


def graph_db_path(project_root: str, context: Any = None) -> Path:
    return project_state_dir(project_root, context) / GRAPH_DB


def ensure_state_dir(project_root: str, context: Any = None) -> Path:
    target = project_state_dir(project_root, context)
    os.makedirs(target, exist_ok=True)
    return target


def project_declaration_dir(project_root: str) -> Path:
    """Read-only declarative config directory lives inside the project root."""
    return Path(os.path.abspath(project_root)) / DEFAULT_STATE_DIR


def project_config_path(project_root: str) -> Path:
    return project_declaration_dir(project_root) / PROJECT_CONFIG
