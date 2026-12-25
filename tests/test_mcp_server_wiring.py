import json
import os
import tempfile
from typing import Any

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
os.environ.setdefault(
    "GATEWAY_CACHE", tempfile.mkdtemp(prefix="agent-gateway-test-cache-")
)

import httpx2
import unittest

from mcp.server import MCPServer
from starlette.applications import Starlette
from starlette.testclient import TestClient

from agent_gateway.services.edge import app as edge_app
from agent_gateway.services.mcp.server_skills import scan_skills

ACCEPT = {"Accept": "application/json, text/event-stream"}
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


def _client() -> TestClient:
    return TestClient(
        edge_app.build_asgi(Starlette()),
        base_url="http://127.0.0.1:9001",
        client=("127.0.0.1", 50000),
    )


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


def _rpc(
    client: TestClient,
    request_id: int,
    method: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return _payload(client.post("/", json=body, headers=ACCEPT))


def _probe_app() -> Starlette:
    mcp = MCPServer("probe")

    async def _boom() -> str:
        raise ValueError("boom")

    mcp.add_tool(_boom, name="__boom__")
    return mcp.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        host="127.0.0.1",
    )


class McpServerWiringTest(unittest.TestCase):
    def test_tools_list_contains_static_and_skill_tools(self) -> None:
        # 16 legacy tools + 8 mesh service_* tools, plus every scanned skill.
        expected = 24 + len(scan_skills())
        with _client() as client:
            client.post("/", json=INITIALIZE, headers=ACCEPT)
            body = _rpc(client, 2, "tools/list")
        self.assertEqual(len(body["result"]["tools"]), expected)

    def test_unknown_tool_returns_error_result(self) -> None:
        with _client() as client:
            client.post("/", json=INITIALIZE, headers=ACCEPT)
            body = _rpc(client, 3, "tools/call", {"name": "missing", "arguments": {}})
        self.assertTrue(body["result"]["isError"])
        self.assertIn("Unknown tool", body["result"]["content"][0]["text"])

    def test_tool_exception_returns_error_result(self) -> None:
        with TestClient(_probe_app(), base_url="http://127.0.0.1:9001") as client:
            client.post("/", json=INITIALIZE, headers=ACCEPT)
            body = _rpc(client, 4, "tools/call", {"name": "__boom__", "arguments": {}})
        self.assertTrue(body["result"]["isError"])
        self.assertIn("boom", body["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
