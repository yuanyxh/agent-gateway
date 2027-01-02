"""Assembly root for alert sinks and notification adapters."""

from __future__ import annotations

from collections.abc import Callable

from agent_gateway.core import config
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.alert.adapters.macos import MacOSNotificationAdapter
from agent_gateway.services.alert.notifier import (
    Notification,
    NotificationAdapter,
    NotificationDispatcher,
)
from agent_gateway.services.alert.protocol import AlertEvent, AlertRegistry, AlertSink

AdapterFactory = Callable[[TenantContext], NotificationAdapter]
_adapter_factories: dict[str, AdapterFactory] = {}


def register_notification_adapter(name: str, factory: AdapterFactory) -> None:
    _adapter_factories[name] = factory


def configured_adapter_names(context: TenantContext | None) -> list[str]:
    ctx = (
        context
        if context is not None
        else current_tenant_context() or TenantContext.default_local()
    )
    names: list[str] = []
    if config.proxy_notify_macos_enabled(ctx):
        names.append("macos")
    return names


def default_alert_registry(context: TenantContext | None = None) -> AlertRegistry:
    ctx = (
        context
        if context is not None
        else current_tenant_context() or TenantContext.default_local()
    )
    return AlertRegistry(
        dedup_cooldown_seconds=float(
            config.proxy_cache_alert_cooldown_minutes(ctx) * 60
        )
    )


def default_notification_dispatcher(
    context: TenantContext | None = None,
    alert_registry: AlertRegistry | None = None,
) -> NotificationDispatcher:
    """Build the dispatcher from configured adapters and bridge alerts to notifications."""
    ctx = (
        context
        if context is not None
        else current_tenant_context() or TenantContext.default_local()
    )
    dispatcher = NotificationDispatcher(
        dedup_cooldown_seconds=float(
            config.proxy_cache_alert_cooldown_minutes(ctx) * 60
        )
    )
    for name in configured_adapter_names(ctx):
        factory = _adapter_factories.get(name)
        if factory is None:
            continue
        dispatcher.register(factory(ctx))
    if alert_registry is not None:
        alert_registry.register(
            AlertSink(
                name="notifier_bridge",
                emit=lambda event: _bridge(dispatcher, event),
            )
        )
    return dispatcher


def _bridge(dispatcher: NotificationDispatcher, event: AlertEvent) -> bool:
    notification = Notification(
        title=event.title,
        body=event.body,
        channel="macos",
        severity=event.severity,
        dedup_key=event.dedup_key,
        metadata={
            "kind": event.kind,
            "model": event.model,
            "tenant_id": event.tenant_id,
            "trace_id": event.trace_id,
        },
    )
    return dispatcher.emit(notification) > 0


register_notification_adapter(
    "macos", lambda context: MacOSNotificationAdapter(context)
)
