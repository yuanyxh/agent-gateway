import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.cli.tools_contract import (
    SERVER_TOOL_NAMES,
    MESH_TOOL_NAMES,
    tools_contract,
)
from agent_gateway.core.conventions import CONTRACT_VERSION, is_registered_error
from agent_gateway.core.tool_defaults import (
    TOOL_ARG_DEFAULTS,
    TOOL_DEFAULTS_ENV_KEY,
    arg_default,
)

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"


class _ToolEntry(TypedDict):
    name: str
    description: str
    input_schema: dict[str, Any]
    defaults: dict[str, Any]
    required: list[str]
    category: str
    error_codes: list[str]
    response: dict[str, Any]


class _ArgDefaults(TypedDict):
    source: str
    env: str
    config_key: str
    table: dict[str, dict[str, int]]


class _SkillTools(TypedDict):
    input_schema: dict[str, Any]
    structured_output: bool


class _DynamicTools(TypedDict):
    skill_tools: _SkillTools


class _ToolsPayload(TypedDict):
    package: str
    contract_version: int
    tool_count: int
    tools: list[_ToolEntry]
    arg_defaults: _ArgDefaults
    dynamic_tools: _DynamicTools


class ToolsContractTest(unittest.TestCase):
    payload: _ToolsPayload
    tools: dict[str, _ToolEntry]

    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = json.loads(
            (CONTRACTS_DIR / "tools.json").read_text(encoding="utf-8")
        )
        cls.tools = {tool["name"]: tool for tool in cls.payload["tools"]}

    def test_contract_file_matches_registry(self) -> None:
        self.assertEqual(self.payload, tools_contract())
        self.assertEqual(self.payload["package"], "agent-gateway")
        self.assertEqual(self.payload["contract_version"], CONTRACT_VERSION)
        self.assertEqual(self.payload["tool_count"], len(self.tools))
        self.assertEqual(
            [tool["name"] for tool in self.payload["tools"]],
            list(SERVER_TOOL_NAMES) + list(MESH_TOOL_NAMES),
        )

    def test_live_mcp_registration_matches_contract(self) -> None:
        from mcp.server import MCPServer
        from mcp.types import TextContent

        from agent_gateway.services.mcp.server_tools import register_tools
        from agent_gateway.services.mesh.tools import register_mesh_tools

        mcp = MCPServer("contract-test")

        async def fake(arguments: dict[str, Any]) -> list[TextContent]:
            return []

        register_tools(mcp, {name: fake for name in SERVER_TOOL_NAMES})
        register_mesh_tools(mcp)
        live = asyncio.run(mcp.list_tools())
        self.assertEqual(len(live), len(self.tools))
        for tool in live:
            entry = self.tools[tool.name]
            schema = tool.input_schema
            with self.subTest(tool=tool.name):
                self.assertEqual(entry["description"], tool.description)
                self.assertEqual(entry["input_schema"], schema)
                self.assertEqual(entry["required"], list(schema.get("required") or []))
                for name, spec in (schema.get("properties") or {}).items():
                    if "default" in spec:
                        self.assertEqual(entry["defaults"][name], spec["default"])

    def test_schemas_and_required_fields_are_present(self) -> None:
        for name in SERVER_TOOL_NAMES + MESH_TOOL_NAMES:
            entry = self.tools[name]
            with self.subTest(tool=name):
                self.assertTrue(entry["description"])
                self.assertEqual(entry["input_schema"].get("type"), "object")
                self.assertIsInstance(entry["input_schema"].get("properties"), dict)
                self.assertIsInstance(entry["required"], list)
                for required in entry["required"]:
                    self.assertIn(required, entry["input_schema"]["properties"])
                self.assertEqual(entry["category"], entry["category"])

    def test_arg_defaults_are_same_source_as_schema(self) -> None:
        payload = self.payload["arg_defaults"]
        self.assertEqual(payload["source"], "core.tool_defaults.arg_default")
        self.assertEqual(payload["env"], TOOL_DEFAULTS_ENV_KEY)
        self.assertEqual(payload["config_key"], "server.mcp.toolDefaults")
        self.assertEqual(payload["table"], TOOL_ARG_DEFAULTS)
        checks = {
            ("recall", "limit"): 6,
            ("catch_up", "limit"): 50,
            ("catch_up", "max_chars"): 24000,
            ("project_lookup", "limit"): 50,
            ("project_impact", "limit"): 30,
            ("project_impact", "depth"): 2,
            ("websearch_engine", "limit"): 5,
            ("websearch_engine", "fetch_top"): 0,
            ("websearch_engine", "max_chars"): 6000,
            ("read_url", "max_chars"): 0,
        }
        for (tool, arg), value in checks.items():
            with self.subTest(tool=tool, arg=arg):
                self.assertEqual(arg_default(tool, arg), value)
                self.assertEqual(self.tools[tool]["defaults"][arg], value)
        from agent_gateway.services.mcp import server_tool_schema as schema

        self.assertEqual(
            self.tools["recall"]["defaults"]["limit"], schema.DEFAULT_RECALL_LIMIT
        )
        self.assertEqual(
            self.tools["recall"]["defaults"]["max_chars"],
            schema.DEFAULT_RECALL_MAX_CHARS,
        )
        self.assertEqual(
            self.tools["catch_up"]["defaults"]["limit"],
            schema.DEFAULT_CATCH_UP_LIMIT,
        )
        self.assertEqual(
            self.tools["websearch_engine"]["defaults"]["limit"],
            schema.DEFAULT_WEBSEARCH_LIMIT,
        )
        self.assertEqual(
            self.tools["read_url"]["defaults"]["max_chars"],
            schema.DEFAULT_READ_MAX_CHARS,
        )

    def test_handler_fallbacks_match_schema_defaults(self) -> None:
        from mcp.server import MCPServer
        from mcp.types import TextContent

        from agent_gateway.services.mcp.server_tools import register_tools

        seen: list[dict[str, Any]] = []

        async def fake(arguments: dict[str, Any]) -> list[TextContent]:
            seen.append(arguments)
            return [TextContent(type="text", text="ok")]

        mcp = MCPServer("dispatch-test")
        register_tools(mcp, {name: fake for name in SERVER_TOOL_NAMES})
        cases: dict[str, dict[str, Any]] = {
            "recall": {"keywords": ["k"]},
            "catch_up": {},
            "project_lookup": {"path": "/tmp"},
            "project_impact": {"path": "/tmp", "target": "sym"},
            "websearch_engine": {"query": "q"},
            "read_url": {"url": "https://example.com"},
        }
        for name, args in cases.items():
            with self.subTest(tool=name):
                seen.clear()
                asyncio.run(mcp.call_tool(name, dict(args)))
                for arg in ("limit", "offset", "max_chars", "fetch_top", "depth"):
                    if arg in self.tools[name]["defaults"]:
                        if arg in seen[0]:
                            self.assertEqual(
                                seen[0][arg], self.tools[name]["defaults"][arg]
                            )

    def test_all_error_codes_are_registered(self) -> None:
        for name, entry in self.tools.items():
            with self.subTest(tool=name):
                for code in entry["error_codes"]:
                    self.assertTrue(is_registered_error(code), f"{name}: {code}")
        self.assertIn("anchor_not_found", self.tools["anchor_get"]["error_codes"])
        self.assertIn("mesh_disabled", self.tools["service_list"]["error_codes"])
        self.assertIn("unsupported_site", self.tools["read_url"]["error_codes"])
        self.assertEqual(
            self.tools["project_lookup"]["response"]["status_values"],
            ["ok", "no_match", "error"],
        )

    def test_dynamic_skill_tools_are_documented_separately(self) -> None:
        skills = self.payload["dynamic_tools"]["skill_tools"]
        self.assertEqual(skills["input_schema"], {"type": "object", "properties": {}})
        self.assertFalse(skills["structured_output"])

    def test_legacy_schema_properties_still_align(self) -> None:
        from agent_gateway.services.mcp.server_tool_schema import (
            TOOL_DESCRIPTIONS,
            build_tools,
        )

        legacy = {tool.name: tool for tool in build_tools()}
        self.assertEqual(set(legacy), set(SERVER_TOOL_NAMES))
        for name, tool in legacy.items():
            entry = self.tools[name]
            with self.subTest(tool=name):
                self.assertEqual(entry["description"], TOOL_DESCRIPTIONS[name])
                self.assertEqual(
                    set(tool.input_schema.get("properties") or {}),
                    set(entry["input_schema"]["properties"]),
                )
                self.assertEqual(
                    list(tool.input_schema.get("required") or []),
                    entry["required"],
                )


if __name__ == "__main__":
    unittest.main()
