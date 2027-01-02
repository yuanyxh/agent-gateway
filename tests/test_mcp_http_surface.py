import json
import os
import tempfile
from typing import Any

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import httpx2
import unittest

from starlette.applications import Starlette
from starlette.types import ASGIApp
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agent_gateway.services.edge import app as edge_app

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}

ACCEPT = {"Accept": "application/json, text/event-stream"}


def _as_object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AssertionError("expected JSON object")
    return {str(key): item for key, item in value.items()}


def _payload(response: httpx2.Response) -> dict[str, Any]:
    """Read the JSON-RPC body from a plain JSON or an SSE response."""
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return _as_object(json.loads(line[5:].strip()))
        raise AssertionError("no SSE data event")
    return _as_object(response.json())


def _app() -> ASGIApp:
    async def api_ping(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    rest = Starlette(routes=[Route("/api/ping", api_ping, methods=["GET"])])
    return edge_app.build_asgi(rest)


class McpHttpSurfaceTest(unittest.TestCase):
    def test_health_endpoint(self) -> None:
        with TestClient(
            _app(),
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        ) as client:
            response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertFalse(body["ready"])
        self.assertEqual(body["liveness"], {"status": "ok", "ready": True})
        self.assertIn("readiness", body)
        self.assertFalse(body["readiness"]["ready"])

    def test_api_route_precedes_mcp_route(self) -> None:
        with TestClient(
            _app(),
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        ) as client:
            response = client.get("/api/ping")
        self.assertEqual(response.json(), {"ok": True})

    def test_root_serves_json_rpc_initialize(self) -> None:
        with TestClient(
            _app(),
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        ) as client:
            response = client.post("/", json=INITIALIZE, headers=ACCEPT)
        self.assertEqual(response.status_code, 200)
        body = _payload(response)
        self.assertEqual(body["jsonrpc"], "2.0")
        self.assertIn("result", body)

    def test_mcp_endpoint_alias(self) -> None:
        with TestClient(
            _app(),
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        ) as client:
            response = client.post("/mcp", json=INITIALIZE, headers=ACCEPT)
        self.assertEqual(response.status_code, 200)
        self.assertIn("result", _payload(response))

    def test_oversized_body_is_rejected(self) -> None:
        with TestClient(
            _app(),
            base_url="http://127.0.0.1:9001",
            client=("127.0.0.1", 50000),
        ) as client:
            response = client.post(
                "/",
                content=b"x" * (5 * 1024 * 1024),
                headers={**ACCEPT, "Content-Type": "application/json"},
            )
        self.assertGreaterEqual(response.status_code, 400)
        self.assertLess(response.status_code, 500)


if __name__ == "__main__":
    unittest.main()
