"""Process-level alert assembly cache."""

from __future__ import annotations

import threading

from agent_gateway.core import config
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.alert.factory import (
    default_alert_registry,
    default_notification_dispatcher,
)
from agent_gateway.services.alert.protocol import AlertRegistry

_lock = threading.Lock()
_registries: dict[tuple[str, str, tuple[bool, float, bool, str]], AlertRegistry] = {}


def get_alert_registry(context: TenantContext | None = None) -> AlertRegistry:
    """Return the tenant-scoped alert registry, reassembling when config changes."""
    ctx = (
        context
        if context is not None
        else current_tenant_context() or TenantContext.default_local()
    )
    signature = (
        bool(config.proxy_cache_alert_enabled(ctx)),
        float(config.proxy_cache_alert_cooldown_minutes(ctx)),
        bool(config.proxy_notify_macos_enabled(ctx)),
        str(config.raw("server.mesh.dataDir", "", context=ctx) or ""),
    )
    key = (ctx.tenant_id, ctx.root, signature)
    with _lock:
        existing = _registries.get(key)
        if existing is not None:
            return existing
        for stale in [k for k in _registries if k[:2] == key[:2] and k != key]:
            _registries.pop(stale, None)
        registry = default_alert_registry(ctx)
        if config.proxy_cache_alert_enabled(ctx):
            default_notification_dispatcher(ctx, registry)
        _registries[key] = registry
        return registry


def reset_alert_registries() -> None:
    with _lock:
        _registries.clear()
