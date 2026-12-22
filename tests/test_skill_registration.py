import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import unittest
from typing import Any
from unittest.mock import patch

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent

from agent_gateway.services.mcp import server_skills

SKILLS = {
    "alpha": {"name": "alpha", "description": "A", "content": "alpha body"},
    "beta": {"name": "beta", "description": "B", "content": "beta body"},
}


def _call(mcp: MCPServer[Any], name: str) -> CallToolResult:
    result = asyncio.run(mcp.call_tool(name, {}))
    assert isinstance(result, CallToolResult)
    return result


def _text(result: CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


class SkillRegistrationTest(unittest.TestCase):
    def _registered(self) -> MCPServer[Any]:
        mcp = MCPServer("probe")
        with patch.object(server_skills, "scan_skills", return_value=SKILLS):
            server_skills.register_skill_tools(mcp)
        return mcp

    def test_each_skill_returns_its_own_body(self) -> None:
        mcp = self._registered()
        with patch.object(server_skills, "scan_skills", return_value=SKILLS):
            alpha = _call(mcp, "alpha")
            beta = _call(mcp, "beta")
        self.assertEqual(_text(alpha), "alpha body")
        self.assertEqual(_text(beta), "beta body")

    def test_skill_result_has_no_structured_content(self) -> None:
        mcp = self._registered()
        with patch.object(server_skills, "scan_skills", return_value=SKILLS):
            alpha = _call(mcp, "alpha")
        self.assertIsNone(alpha.structured_content)

    def test_skill_body_is_read_per_call(self) -> None:
        mcp = self._registered()
        changed = {"alpha": {**SKILLS["alpha"], "content": "alpha updated"}}
        with patch.object(server_skills, "scan_skills", return_value=changed):
            alpha = _call(mcp, "alpha")
        self.assertEqual(_text(alpha), "alpha updated")


if __name__ == "__main__":
    unittest.main()
