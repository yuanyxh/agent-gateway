"""Runtime status and metrics endpoints over the edge ASGI app."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from typing import Any
from unittest import mock

from starlette.testclient import TestClient

from agent_gateway.cli import runtime_status
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.edge.app import build_asgi


class _FakeMemoryClient:
    def __init__(self, status: dict[str, Any]) -> None:
        self._status = status

    async def status(self, context: TenantContext) -> dict[str, Any]:
        return dict(self._status)

    async def close(self) -> None:
        return None


class _FakeSchedulerClient:
    async def status(self, context: TenantContext) -> dict[str, Any]:
        return {"jobs": [{"name": "archive", "status": "ok"}]}

    async def close(self) -> None:
        return None


class RuntimeStatusEndpointTests(unittest.TestCase):
    def test_status_aggregates_queue_and_components(self) -> None:
        app = build_asgi(
            memory_client=_FakeMemoryClient(
                {"queue": {"remaining": 3, "quarantine": 1, "oldest_age_s": 12.5}}
            ),
            scheduler_client=_FakeSchedulerClient(),
        )
        with TestClient(
            app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
        ) as client:
            response = client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["ready"])
        self.assertEqual(body["queue"]["remaining"], 3)
        self.assertEqual(body["components"]["memory_worker"]["status"], "ok")

    def test_status_is_partial_when_worker_unavailable(self) -> None:
        class Broken:
            async def status(self, context: TenantContext) -> dict[str, Any]:
                raise RuntimeError("down")

            async def close(self) -> None:
                return None

        app = build_asgi(memory_client=Broken())
        with TestClient(
            app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
        ) as client:
            response = client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "partial")
        self.assertFalse(body["ready"])
        self.assertEqual(body["components"]["memory_worker"]["status"], "unavailable")

    def test_metrics_are_low_cardinality_prometheus_text(self) -> None:
        app = build_asgi(
            memory_client=_FakeMemoryClient(
                {"queue": {"remaining": 2, "quarantine": 0, "oldest_age_s": 4.0}}
            )
        )
        with TestClient(
            app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
        ) as client:
            response = client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("agent_gateway_up 1", response.text)
        self.assertIn("agent_gateway_queue_remaining 2", response.text)
        self.assertNotIn("tenant", response.text)
        self.assertNotIn("user", response.text)

    def test_runtime_health_cli_accepts_json_and_headers(self) -> None:
        buffer = io.StringIO()
        with (
            mock.patch.object(
                runtime_status, "fetch_status", return_value={"status": "ok"}
            ) as fetch,
            redirect_stdout(buffer),
        ):
            code = runtime_status.runtime_command(
                [
                    "health",
                    "--json",
                    "--url",
                    "http://127.0.0.1:1",
                    "--tenant-id",
                    "acme",
                    "--token",
                    "tok",
                ]
            )
        self.assertEqual(code, 0)
        fetch.assert_called_once_with(
            "http://127.0.0.1:1/health", tenant_id="acme", token="tok"
        )
        self.assertIn('"status": "ok"', buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
