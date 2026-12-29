import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import unittest
from typing import Any

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent

from agent_gateway.services.mcp.server_tools import register_tools

MINIMAL_ARGS: dict[str, dict[str, Any]] = {
    "remember": {"content": "fact"},
    "remember_batch": {"memories": [{"content": "fact"}]},
    "recall": {"keywords": ["k"]},
    "catch_up": {},
    "forget": {},
    "set_memory_processed": {"memory_ids": ["m1"]},
    "memory_get": {"node_id": "n1"},
    "memory_graph": {"node_id": "n1"},
    "project_lookup": {"path": "/tmp"},
    "project_impact": {"path": "/tmp", "target": "sym"},
    "tool_resource": {"parentName": "write_plan", "path": "references/x.md"},
    "websearch_engine": {"query": "q"},
    "read_url": {"url": "https://example.com"},
    "anchor_get": {"anchor": "青禾"},
    "anchor_list": {},
}


class ToolDispatchTest(unittest.TestCase):
    def _server(self) -> tuple[MCPServer, list[dict[str, Any]]]:
        mcp = MCPServer("probe")
        seen: list[dict[str, Any]] = []

        async def fake(arguments: dict[str, Any]) -> list[TextContent]:
            seen.append(arguments)
            return [TextContent(type="text", text="ok")]

        register_tools(mcp, {name: fake for name in MINIMAL_ARGS})
        return mcp, seen

    def test_every_tool_forwards_arguments(self) -> None:
        for name, args in MINIMAL_ARGS.items():
            with self.subTest(tool=name):
                mcp, seen = self._server()
                result = asyncio.run(mcp.call_tool(name, dict(args)))
                assert isinstance(result, CallToolResult)
                self.assertFalse(result.is_error)
                content = result.content[0]
                assert isinstance(content, TextContent)
                self.assertEqual(content.text, "ok")
                self.assertEqual(len(seen), 1)

    def test_remember_forwards_content(self) -> None:
        mcp, seen = self._server()
        asyncio.run(mcp.call_tool("remember", {"content": "fact"}))
        self.assertEqual(seen[0]["content"], "fact")

    def test_optional_arguments_are_omitted_when_unset(self) -> None:
        mcp, seen = self._server()
        asyncio.run(mcp.call_tool("project_lookup", {"path": "/tmp"}))
        self.assertEqual(set(seen[0]), {"path", "limit", "include_callers"})


if __name__ == "__main__":
    unittest.main()
