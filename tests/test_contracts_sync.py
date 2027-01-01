import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.cli import contracts
from agent_gateway.services.graph.constants import ENGINE_VERSION, SCHEMA_VERSION

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"


class ContractsSyncTest(unittest.TestCase):
    def test_repository_contracts_match_fresh_export(self) -> None:
        self.assertEqual(contracts.check_contracts(), [])

    def test_manifest_covers_exactly_all_contract_files(self) -> None:
        self.assertEqual(contracts.check_contracts(CONTRACTS_DIR), [])
        manifest = json.loads((CONTRACTS_DIR / "manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["package"], "agent-gateway")
        self.assertEqual(manifest["contract_version"], contracts.CONTRACT_VERSION)
        self.assertEqual(
            [name for name, _ in contracts.CONTRACT_FILES],
            [
                "env",
                "entries",
                "graph",
                "data",
                "prompts",
                "conventions",
                "config",
                "api",
                "tools",
                "graph-protocol",
                "runtime",
                "memory",
                "proxy",
                "quality",
                "summarize",
                "mesh",
                "observability",
                "storage",
                "maintenance",
            ],
        )
        expected = [
            {"name": name, "file": filename, "contract_version": 1}
            for name, filename in contracts.CONTRACT_FILES
        ]
        self.assertEqual(manifest["contracts"], expected)
        on_disk = sorted(
            path.name for path in CONTRACTS_DIR.iterdir() if path.is_file()
        )
        self.assertEqual(
            on_disk,
            sorted([f for _, f in contracts.CONTRACT_FILES] + ["manifest.json"]),
        )

    def test_env_contract_includes_standalone_config_surface_env(self) -> None:
        env = set(json.loads((CONTRACTS_DIR / "env.json").read_text("utf-8"))["env"])
        self.assertTrue(
            {
                "QDRANT_PATH",
                "FASTEMBED_CACHE_PATH",
                "EMBEDDER_MODEL",
                "MODEL_PROXY_CLASSIFIER_ADAPTERS",
                "MODEL_PROXY_CLIENT_TEXT",
            }
            <= env
        )

    def test_every_contract_file_has_contract_version(self) -> None:
        for _, filename in contracts.CONTRACT_FILES:
            payload = json.loads((CONTRACTS_DIR / filename).read_text("utf-8"))
            self.assertEqual(
                payload.get("contract_version"),
                contracts.CONTRACT_VERSION,
                filename,
            )
        graph = json.loads((CONTRACTS_DIR / "graph.json").read_text("utf-8"))
        self.assertEqual(graph["engine_version"], ENGINE_VERSION)
        self.assertEqual(graph["schema_version"], SCHEMA_VERSION)

    def test_contract_files_stay_under_size_limit(self) -> None:
        limit = 256 * 1024
        for _, filename in contracts.CONTRACT_FILES:
            size = (CONTRACTS_DIR / filename).stat().st_size
            self.assertLessEqual(size, limit, filename)

    def test_health_route_contract_matches_handler_surface(self) -> None:
        api = json.loads((CONTRACTS_DIR / "api.json").read_text("utf-8"))
        health = next(
            route
            for route in api["routes"]
            if route["path"] == "/health"
            and route["service"] == "mcp"
            and route["kind"] == "health"
        )
        self.assertEqual(health["handler"], "health_route")
        response = health["response"]
        self.assertEqual(set(response["health_status_enum"]), {"ok", "degraded"})
        self.assertTrue(
            {
                "status",
                "service",
                "ready",
                "components",
                "tenant_id",
                "auth_mode",
                "schedules",
            }
            <= set(response["fields"])
        )
        self.assertEqual(health["status_codes"], [200, 400])

    def test_check_contracts_reports_drift_without_modifying_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "contracts"
            shutil.copytree(CONTRACTS_DIR, copy)
            env_path = copy / "env.json"
            original = env_path.read_bytes()
            env_path.write_bytes(original + b"\n")
            differences = contracts.check_contracts(copy)
            self.assertIn("differs: env.json", differences)
            self.assertEqual(env_path.read_bytes(), original + b"\n")


if __name__ == "__main__":
    unittest.main()
