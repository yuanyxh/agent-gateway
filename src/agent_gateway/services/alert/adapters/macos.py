"""macOS app notification adapter via mesh directory transport."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from agent_gateway.core import storage
from agent_gateway.core.identity import log_identity
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.alert.notifier import Notification, NotificationAdapter
from agent_gateway.services.mesh import settings as mesh_settings
from agent_gateway.services.mesh.models import MeshMessage, ServiceCard
from agent_gateway.services.mesh.transport import DirectoryTransport, TransportError

logger = logging.getLogger(__name__)

NOTIFIER_BOX = "utility-notifier"


class MacOSNotificationAdapter(NotificationAdapter):
    """Deliver notifications into the host's mesh inbox for AppEvent.notify."""

    def __init__(
        self,
        context: TenantContext | None = None,
        transport: DirectoryTransport | None = None,
    ) -> None:
        ctx = (
            context
            if context is not None
            else current_tenant_context() or TenantContext.default_local()
        )
        settings = mesh_settings.load(mcp_enabled=True, context=ctx)
        mesh_dir = settings.data_dir if settings else Path(ctx.path(storage.MESH_DIR))
        inbox_root = mesh_dir / "inbox"
        self.context = ctx
        self.transport = transport or DirectoryTransport(inbox_root)
        self.card = ServiceCard(
            id=NOTIFIER_BOX,
            name="Utility Notifier",
            endpoint=NOTIFIER_BOX,
        )
        super().__init__(name="macos", deliver=self._deliver)

    def _deliver(self, notification: Notification) -> bool:
        message = MeshMessage(
            sender="alert",
            recipient=NOTIFIER_BOX,
            kind="notify",
            payload={
                "title": notification.title,
                "body": notification.body,
                "channel": notification.channel,
                "severity": notification.severity,
                "dedup_key": notification.dedup_key,
                "metadata": dict(notification.metadata),
            },
        )
        try:
            self.transport.deliver(self.card, message)
        except (OSError, TransportError, ValueError) as exc:
            logger.warning(
                json.dumps(
                    {
                        "msg": "macos_notification_delivery_failed",
                        "dedup_key": notification.dedup_key,
                        "error": str(exc),
                        **log_identity(),
                    }
                )
            )
            return False
        return True
