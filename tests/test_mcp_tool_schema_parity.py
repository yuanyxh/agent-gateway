import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import unittest
from typing import Any

from agent_gateway.services.edge.app import build_mcp_server
from agent_gateway.services.mcp.server_tool_schema import build_tools


def _unwrap_optional(schema: dict[str, Any]) -> dict[str, Any]:
    """MCPServer renders `X | None` as anyOf; compare against the concrete branch."""
    if isinstance(schema, dict) and schema.get("anyOf"):
        concrete: list[dict[str, Any]] = [
            item for item in schema["anyOf"] if item.get("type") != "null"
        ]
        if len(concrete) == 1:
            merged = dict(concrete[0])
            if "description" in schema:
                merged["description"] = schema["description"]
            return merged
    return schema


def _old_schemas() -> dict[str, dict[str, Any]]:
    return {
        tool.name: tool.model_dump(by_alias=True, exclude_none=True)["inputSchema"]
        for tool in build_tools()
    }


MESH_TOOL_PREFIX = "service_"


def _new_schemas() -> dict[str, dict[str, Any]]:
    # Mesh tools have no legacy schema; test_mesh_tools.py covers their wiring.
    return {
        tool.name: tool.input_schema
        for tool in asyncio.run(build_mcp_server().list_tools())
        if not tool.name.startswith(MESH_TOOL_PREFIX)
    }


class ToolSchemaParityTest(unittest.TestCase):
    def test_same_tool_names(self) -> None:
        self.assertEqual(set(_old_schemas()), set(_new_schemas()))

    def test_properties_and_required_match(self) -> None:
        old, new = _old_schemas(), _new_schemas()
        for name in sorted(old):
            with self.subTest(tool=name):
                self.assertEqual(
                    set(old[name].get("properties", {})),
                    set(new[name].get("properties", {})),
                )
                self.assertEqual(
                    set(old[name].get("required", [])),
                    set(new[name].get("required", [])),
                )

    def test_property_shape_matches(self) -> None:
        old, new = _old_schemas(), _new_schemas()
        for name in sorted(old):
            for key, expected in old[name].get("properties", {}).items():
                with self.subTest(tool=name, prop=key):
                    actual = _unwrap_optional(new[name]["properties"][key])
                    expected = _unwrap_optional(expected)
                    for field in ("type", "enum", "description"):
                        self.assertEqual(expected.get(field), actual.get(field))
                    self.assertEqual(
                        _unwrap_optional(expected.get("items", {})),
                        _unwrap_optional(actual.get("items", {})),
                    )
                    if "default" in expected:
                        self.assertEqual(expected["default"], actual.get("default"))


if __name__ == "__main__":
    unittest.main()
