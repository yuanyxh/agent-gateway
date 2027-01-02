import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import unittest
from typing import Any

from mcp.server import MCPServer
from mcp.types import TextContent

from agent_gateway.services.edge.app import build_mcp_server
from agent_gateway.services.mcp.server_tools import register_tools
from agent_gateway.services.mesh.tools import register_mesh_tools
from agent_gateway.services.protocol.skills import register_skill_tools
from agent_gateway.services.protocol.tool_schema import build_tools

EXPECTED_META = {"anthropic/alwaysLoad": True}
COMMON_TOOLS = {
    "project_lookup",
    "recall",
    "remember",
    "project_impact",
    "remember_batch",
    "websearch_engine",
    "tool_resource",
    "read_url",
    "service_send",
    "service_inbox",
    "service_list",
}


def _assert_meta(unittest_case: unittest.TestCase, tool: Any) -> None:
    expected = EXPECTED_META if tool.name in COMMON_TOOLS else None
    with unittest_case.subTest(tool=tool.name):
        unittest_case.assertEqual(tool.meta, expected)
        payload = tool.model_dump(by_alias=True, exclude_none=True)
        if expected is None:
            unittest_case.assertNotIn("_meta", payload)
        else:
            unittest_case.assertEqual(payload["_meta"], expected)


class ToolAlwaysLoadMetaTest(unittest.TestCase):
    def test_built_server_meta_only_on_common_tools(self) -> None:
        tools = asyncio.run(build_mcp_server().list_tools())
        names = {tool.name for tool in tools}
        self.assertTrue(COMMON_TOOLS <= names)
        for tool in tools:
            _assert_meta(self, tool)

    def test_dynamic_skill_tools_never_set_always_load_meta(self) -> None:
        names = ("md_lint", "proj_mem", "code_review", "token_analysis")

        def scanner() -> dict[str, dict[str, str]]:
            return {name: {"description": "probe"} for name in names}

        mcp = MCPServer("probe")
        register_skill_tools(mcp, scanner=scanner)
        tools = asyncio.run(mcp.list_tools())
        self.assertEqual({tool.name for tool in tools}, set(names))
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertIsNone(tool.meta)
                self.assertNotIn(
                    "_meta", tool.model_dump(by_alias=True, exclude_none=True)
                )

    def test_registered_paths_meta_only_on_common(self) -> None:
        async def fake(arguments: dict[str, Any]) -> list[TextContent]:
            return [TextContent(type="text", text="ok")]

        mcp = MCPServer("probe")
        register_tools(mcp, {"remember": fake, "anchor_get": fake})
        register_mesh_tools(mcp)
        tools = asyncio.run(mcp.list_tools())
        names = {tool.name for tool in tools}
        self.assertTrue(
            {"remember", "anchor_get", "service_send", "service_register"} <= names
        )
        for tool in tools:
            _assert_meta(self, tool)

    def test_legacy_build_tools_meta_only_on_common(self) -> None:
        tools = build_tools()
        self.assertGreater(len(tools), 0)
        for tool in tools:
            _assert_meta(self, tool)


if __name__ == "__main__":
    unittest.main()
