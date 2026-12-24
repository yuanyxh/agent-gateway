import json
import os
import sys
import tempfile
import unittest
from collections.abc import Collection
from pathlib import Path
from typing import Any, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.cli.api_contract import api_contract
from agent_gateway.core.conventions import CONTRACT_VERSION, is_registered_error

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"


class _ApiConventions(TypedDict):
    file: str
    error_namespaces: list[str]


class _ApiRoute(TypedDict):
    service: str
    path: str
    methods: list[str]
    kind: str
    handler: str
    request: dict[str, Any]
    response: dict[str, Any]
    error_codes: list[str]
    status_codes: list[int]
    streaming: bool
    sse: bool
    transport: str


class _ApiPayload(TypedDict):
    package: str
    contract_version: int
    route_count: int
    services: list[str]
    conventions: _ApiConventions
    routes: list[_ApiRoute]


def _declared(methods: Collection[str] | None) -> set[str]:
    if methods is None:
        raise AssertionError("route has no declared methods")
    values = set(methods)
    if "GET" in values:
        values.discard("HEAD")
    return values


class ApiContractTest(unittest.TestCase):
    payload: _ApiPayload
    routes: list[_ApiRoute]

    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = json.loads(
            (CONTRACTS_DIR / "api.json").read_text(encoding="utf-8")
        )
        cls.routes = cls.payload["routes"]

    def test_contract_file_matches_builder(self) -> None:
        self.assertEqual(self.payload, api_contract())
        self.assertEqual(self.payload["package"], "agent-gateway")
        self.assertEqual(self.payload["contract_version"], CONTRACT_VERSION)
        self.assertEqual(self.payload["route_count"], len(self.routes))
        self.assertEqual(self.payload["services"], ["mcp", "mesh", "proxy"])

    def test_every_route_has_required_metadata_and_registered_errors(self) -> None:
        for route in self.routes:
            with self.subTest(route=f"{route['service']}:{route['path']}"):
                self.assertTrue(route["methods"])
                self.assertIn("request", route)
                self.assertIn("response", route)
                self.assertTrue(route["handler"])
                for code in route["error_codes"]:
                    self.assertTrue(
                        is_registered_error(code), f"{route['path']}: {code}"
                    )
                for status in route["status_codes"]:
                    self.assertIsInstance(status, int)
                    self.assertTrue(100 <= status <= 599)

    def test_rest_routes_match_real_starlette_route_table(self) -> None:
        from agent_gateway.services.rest import routes as server_rest
        from agent_gateway.services.mcp.server_rest_spec import (
            SERVER_REST_ROUTE_SPECS,
        )

        actual: dict[str, set[str]] = {}
        for route in server_rest.REST_ROUTES:
            actual[route.path] = _declared(route.methods)
        for spec in SERVER_REST_ROUTE_SPECS:
            actual[spec["path"]] = set(spec["methods"])
        contract = {
            route["path"]: set(route["methods"])
            for route in self.routes
            if route["service"] == "mcp" and route["kind"] == "rest"
        }
        self.assertEqual(set(contract), set(actual))
        for path, methods in actual.items():
            self.assertEqual(contract[path], methods, path)
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.routing import Route

        async def noop(request: Request) -> None:
            return None

        app = Starlette(
            routes=[
                *server_rest.REST_ROUTES,
                *[
                    Route(
                        spec["path"],
                        endpoint=noop,
                        methods=list(spec["methods"]),
                    )
                    for spec in SERVER_REST_ROUTE_SPECS
                ],
            ]
        )
        table = {
            route.path: _declared(route.methods)
            for route in app.routes
            if isinstance(route, Route)
        }
        self.assertEqual(table, contract)

    def test_mesh_routes_match_real_route_table(self) -> None:
        from agent_gateway.services.mesh.api import build_mesh_routes
        from agent_gateway.services.mesh.registry import FileRegistry
        from agent_gateway.services.mesh.router import Router
        from agent_gateway.services.mesh.transport import DirectoryTransport

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            router = Router(
                FileRegistry(root / "mesh", "gw-test"),
                DirectoryTransport(root / "inbox"),
                gateway_id="gw-test",
            )
            routes = build_mesh_routes(
                router, "token", "gw-test", "http://127.0.0.1:9001"
            )
        actual = {route.path: _declared(route.methods) for route in routes}
        contract = {
            route["path"]: set(route["methods"])
            for route in self.routes
            if route["service"] == "mesh"
        }
        self.assertEqual(set(contract), set(actual))
        for path, methods in actual.items():
            self.assertEqual(contract[path], methods, path)

    def test_proxy_routes_match_aiohttp_route_table(self) -> None:
        from agent_gateway.services.proxy import token_proxy

        def normalize(path: str) -> str:
            return path.replace("{path:.*}", "{path}")

        app = token_proxy.create_app()
        actual: dict[str, set[str]] = {}
        for route in app.router.routes():
            resource = route.resource
            if resource is None:
                self.fail(f"route has no resource: {route!r}")
            path = normalize(resource.canonical)
            method = route.method if isinstance(route.method, str) else "*"
            actual[path] = {method}
        contract: dict[str, set[str]] = {}
        for contract_route in self.routes:
            if contract_route["service"] != "proxy":
                continue
            methods = set(contract_route["methods"])
            if "*" in methods:
                methods = {"*"}
            contract[normalize(contract_route["path"])] = methods
        self.assertEqual(set(contract), set(actual))
        for path, methods in actual.items():
            self.assertEqual(contract[path], methods, path)

    def test_mcp_transport_and_health_routes_cover_server_surface(self) -> None:
        from agent_gateway.services.mcp.server_rest_spec import (
            MCP_HEALTH_ROUTE,
            MCP_TRANSPORT_PATHS,
        )

        mcp_paths = {
            route["path"]
            for route in self.routes
            if route["service"] == "mcp" and route["kind"] in ("mcp", "health")
        }
        for path in MCP_TRANSPORT_PATHS:
            self.assertIn(path, mcp_paths)
        self.assertIn(MCP_HEALTH_ROUTE["path"], mcp_paths)
        for path in MCP_TRANSPORT_PATHS:
            route = next(
                item
                for item in self.routes
                if item["service"] == "mcp" and item["path"] == path
            )
            self.assertTrue(route["streaming"])
            self.assertTrue(route["sse"])
            self.assertEqual(route["transport"], "mcp-streamable-http")

    def test_streaming_and_health_exceptions_are_explicit(self) -> None:
        streaming = [
            (route["service"], route["path"])
            for route in self.routes
            if route["streaming"] or route["sse"]
        ]
        self.assertIn(("mcp", "/"), streaming)
        self.assertIn(("mcp", "/mcp"), streaming)
        self.assertIn(("proxy", "/v1/{path:.*}"), streaming)
        self.assertIn(("proxy", "/raw/{path:.*}"), streaming)
        health = {
            (route["service"], route["path"])
            for route in self.routes
            if route["kind"] == "health"
        }
        self.assertEqual(
            health,
            {("mcp", "/health"), ("proxy", "/health"), ("mesh", "/mesh/health")},
        )
        for route in self.routes:
            if route["kind"] == "health":
                self.assertIn(
                    "health", route["response"].get("conventions_ref", "health")
                )

    def test_error_envelopes_reference_conventions(self) -> None:
        conventions = self.payload["conventions"]
        self.assertEqual(conventions["file"], "conventions.json")
        self.assertIn("rest", conventions["error_namespaces"])
        for route in self.routes:
            if route["service"] == "mcp" and route["path"].startswith("/api/quality"):
                for code in ("invalid_request", "internal_error"):
                    if route["handler"] != "api_quality_stats":
                        self.assertIn(code, route["error_codes"])
                    else:
                        self.assertIn("internal_error", route["error_codes"])


if __name__ == "__main__":
    unittest.main()
