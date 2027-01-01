"""Route-level checks for storage administration denial auditing."""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.testclient import TestClient

from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.log_utils import _IdentityFormatter
from agent_gateway.core.observability import validate_event
from agent_gateway.core.principal import Principal, tenant_public_scope_id
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.rest import routes


class StorageAdminRouteTests(unittest.TestCase):
    def test_denied_admin_call_emits_audit(self) -> None:
        scope = tenant_public_scope_id("acme")
        principal = Principal(
            tenant_id="acme",
            user_id="u1",
            agent_id="agent-1",
            roles=("user",),
            readable_scope_ids=(scope,),
            writable_scope_ids=(scope,),
            active_scope_id=scope,
            mode="jwt",
        )
        app = Starlette(
            routes=[r for r in routes.REST_ROUTES if r.path.startswith("/api/storage/")]
        )
        client = TestClient(app)
        captured: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(self.format(record))

        handler = Capture()
        handler.setFormatter(_IdentityFormatter(json_format=True, fmt="%(message)s"))
        logger = logging.getLogger("server")
        logger.addHandler(handler)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                context = TenantContext(tenant_id="acme", user_id="u1", root=tmp)
                with (
                    bind_tenant_context(context),
                    patch.object(routes, "current_principal", return_value=principal),
                ):
                    response = client.get("/api/storage/health")
        finally:
            logger.removeHandler(handler)

        self.assertEqual(response.status_code, 403)
        events = [
            json.loads(line) for line in captured if '"storage.admin.audit"' in line
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reason_code"], "unauthorized")
        self.assertEqual(validate_event("server", "storage.admin.audit", events[0]), [])
        for field in IDENTITY_FIELDS:
            self.assertIn(field, events[0])


if __name__ == "__main__":
    unittest.main()
