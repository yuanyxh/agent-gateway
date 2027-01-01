"""Guard maintenance projection scan when the hot layer is not ready."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from agent_gateway.core.settings import ERR_HOT_LAYER_NOT_READY
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import projection, service


def _service() -> service.MemoryService:
    instance = object.__new__(service.MemoryService)
    instance._base_context = TenantContext.default_local()
    return instance


class MaintenanceProjectionScanHotGuardTests(unittest.TestCase):
    def test_scan_defers_when_hot_layer_not_ready(self) -> None:
        svc = _service()
        with (
            mock.patch.object(
                service,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=False),
            ),
            mock.patch.object(projection, "scan_pages") as scan_pages,
        ):
            result = asyncio.run(svc.maintenance_projection_scan(pages=5))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], ERR_HOT_LAYER_NOT_READY)
        scan_pages.assert_not_called()

    def test_scan_runs_when_hot_layer_ready(self) -> None:
        svc = _service()
        with (
            mock.patch.object(
                service,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                projection,
                "scan_pages",
                return_value={"status": "running"},
            ) as scan_pages,
        ):
            result = asyncio.run(svc.maintenance_projection_scan(pages=3))
        self.assertEqual(result["status"], "running")
        scan_pages.assert_called_once()
