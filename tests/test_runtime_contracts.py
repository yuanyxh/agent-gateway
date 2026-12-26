import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.cli.runtime_contracts import (
    graph_protocol_contract,
    runtime_contract,
)
from agent_gateway.core import config_schema, daemon, project_paths, storage
from agent_gateway.core.principal import ScopeError
from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    ERROR_NAMESPACES,
    HEALTH_STATUSES,
    HEALTH_STATUS_OK,
    is_registered_error,
)
from agent_gateway.services.graph import analysis, indexer, project_scan
from agent_gateway.services.graph.constants import ENGINE_VERSION, SCHEMA_VERSION

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"


class _GraphEngine(TypedDict):
    version: str
    schema_version: str


class _ConventionsErrors(TypedDict):
    codes: list[str]


class _ProjectConfig(TypedDict):
    file: str
    location: str
    role: str
    fields: dict[str, object]
    current_version: int
    versions: list[int]


class _StateDirFiles(TypedDict):
    graph_db: str
    refresh_lock: str
    indexer_marker: str
    indexer_lock: str
    graph_log: str


class _StateDir(TypedDict):
    default: str
    tenant_default: str
    config_key: str
    resolution_order: list[str]
    files: _StateDirFiles


class _ResponseFields(TypedDict):
    fields: list[str]


class _OpResponse(TypedDict):
    response: _ResponseFields


class _OpVariantsResponse(TypedDict):
    response: dict[str, dict[str, list[str]]]


class _IndexFileResponse(TypedDict):
    variants: dict[str, list[str]]
    symbol_fields: list[str]


class _IndexFileOp(TypedDict):
    response: _IndexFileResponse


class _IndexBatchResponse(TypedDict):
    fields: list[str]
    item_fields: list[str]


class _IndexBatchOp(TypedDict):
    response: _IndexBatchResponse


class _GraphOps(TypedDict):
    ping: _OpResponse
    index_file: _IndexFileOp
    prepare: _OpResponse
    index_batch: _IndexBatchOp
    sync: _OpVariantsResponse
    status: _OpResponse
    remove_file: _OpResponse


class _ErrorResponse(TypedDict):
    fields: list[str]


class _Database(TypedDict):
    stats_fields: list[str]
    meta_keys: list[str]


class _GraphProtocolPayload(TypedDict):
    package: str
    contract_version: int
    engine: _GraphEngine
    ops: _GraphOps
    error_response: _ErrorResponse
    reason_codes: list[str]
    conventions_errors: _ConventionsErrors
    project_config: _ProjectConfig
    state_dir: _StateDir
    database: _Database


class _ServicePort(TypedDict):
    config_key: str
    launcher_base_port: int


class _Service(TypedDict, total=False):
    port: _ServicePort
    health_path: str
    transport: str


class _RuntimeState(TypedDict):
    dir: str
    files: dict[str, str]
    fields: dict[str, dict[str, object]]


class _HealthEndpoint(TypedDict):
    path: str
    fields: list[str]


class _Health(TypedDict):
    status_enum: list[str]
    status_ok: str
    endpoints: dict[str, _HealthEndpoint]


class _Polling(TypedDict):
    state_fields_polled: list[str]
    launcher_health_timeout_seconds: float
    wait_interval_seconds: float


class _RuntimePayload(TypedDict):
    package: str
    contract_version: int
    conventions_file: str
    services: dict[str, _Service]
    runtime_state: _RuntimeState
    health: _Health
    polling: _Polling


class GraphProtocolContractTest(unittest.TestCase):
    payload: _GraphProtocolPayload

    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = json.loads(
            (CONTRACTS_DIR / "graph-protocol.json").read_text(encoding="utf-8")
        )

    def test_contract_file_matches_builder(self) -> None:
        self.assertEqual(self.payload, graph_protocol_contract())
        self.assertEqual(self.payload["package"], "agent-gateway")
        self.assertEqual(self.payload["contract_version"], CONTRACT_VERSION)
        self.assertEqual(self.payload["engine"]["version"], ENGINE_VERSION)
        self.assertEqual(self.payload["engine"]["schema_version"], SCHEMA_VERSION)

    def test_reason_and_error_codes_are_registered(self) -> None:
        graph_codes = set(ERROR_NAMESPACES["graph"])
        for code in self.payload["reason_codes"]:
            self.assertTrue(is_registered_error(code), code)
            self.assertIn(code, graph_codes)
        self.assertIn("skipped_large", graph_codes)
        self.assertEqual(set(self.payload["conventions_errors"]["codes"]), graph_codes)

    def test_project_config_matches_actual_reader(self) -> None:
        contract = self.payload["project_config"]
        self.assertEqual(contract["current_version"], 2)
        self.assertEqual(contract["versions"], [2])
        self.assertNotIn("v1_compat", contract)
        self.assertEqual(
            set(contract["fields"]),
            {"version", "project", "ownership", "memory", "graph"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                project_scan.project_filter(str(root)).allowed_langs, frozenset()
            )
            state = root / project_paths.DEFAULT_STATE_DIR
            state.mkdir()
            (state / "config.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "graph": {
                            "includes": ["src/**"],
                            "excludes": ["**/*.gen.py"],
                            "languages": ["python"],
                        },
                        "ignored": True,
                    }
                ),
                encoding="utf-8",
            )
            filter_ = project_scan.project_filter(str(root))
            self.assertTrue(filter_.allows("src/app.py", "python"))
            self.assertFalse(filter_.allows("src/app.gen.py", "python"))
            self.assertFalse(filter_.allows("tests/app.py", "python"))
            self.assertFalse(filter_.allows("src/app.ts", "typescript"))

    def test_state_dir_rules_match_constants(self) -> None:
        state = self.payload["state_dir"]
        self.assertEqual(state["default"], project_paths.DEFAULT_STATE_DIR)
        self.assertEqual(
            state["tenant_default"],
            "<tenant_root>/" + project_paths.TENANT_STATE_DIR_TEMPLATE,
        )
        self.assertEqual(state["config_key"], "graph.stateDir")
        self.assertEqual(state["files"]["graph_db"], project_paths.GRAPH_DB)
        self.assertEqual(self.payload["project_config"]["file"], "config.json")
        self.assertEqual(state["files"]["refresh_lock"], "refresh.lock")
        self.assertEqual(state["files"]["indexer_marker"], "indexer.json")
        self.assertEqual(state["files"]["indexer_lock"], "indexer.lock")
        self.assertEqual(state["files"]["graph_log"], "graph.log")
        from agent_gateway.core.tenant import TenantContext

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tenant_root = base / "tenant"
            tenant_root.mkdir()
            real_tenant_root = Path(os.path.realpath(str(tenant_root)))
            root = base / "project"
            root.mkdir()
            ctx = TenantContext("tenant-a", "user-a", str(tenant_root))
            with mock.patch.dict(
                os.environ, {"GATEWAY_PROJECT_DIR": "custom-state"}, clear=False
            ):
                self.assertEqual(
                    project_paths.project_state_dir(str(root), ctx),
                    real_tenant_root / "custom-state",
                )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GATEWAY_PROJECT_DIR", None)
                expected = (
                    real_tenant_root
                    / "projects"
                    / project_paths._project_digest(str(root))
                    / project_paths.GRAPH_DB
                )
                self.assertEqual(project_paths.graph_db_path(str(root), ctx), expected)
            with mock.patch.dict(
                os.environ, {"GATEWAY_PROJECT_DIR": str(base / "abs")}, clear=False
            ):
                with self.assertRaises(ScopeError):
                    project_paths.graph_db_path(str(root), ctx)

    def test_legacy_host_skip_removed(self) -> None:
        self.assertIn(".agent-gateway", analysis.SKIP_DIRS)
        self.assertNotIn(".utility", analysis.SKIP_DIRS)
        self.assertTrue(analysis.skip_dir(".utility"))

    def test_indexer_ops_match_contract_output_fields(self) -> None:
        ops = self.payload["ops"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text(
                "def alpha():\n    return beta()\n\ndef beta():\n    return 1\n",
                encoding="utf-8",
            )
            ping = indexer.handle_line(json.dumps({"op": "ping"}))
            self.assertEqual(ping["op"], "ping")
            self.assertLessEqual(set(ping), set(ops["ping"]["response"]["fields"]))

            indexed = indexer.handle_line(
                json.dumps({"op": "index_file", "root": str(root), "path": "sample.py"})
            )
            self.assertTrue(indexed["ok"])
            allowed_index = set().union(
                *[
                    set(fields)
                    for fields in ops["index_file"]["response"]["variants"].values()
                ]
            )
            self.assertLessEqual(set(indexed), allowed_index)
            self.assertLessEqual(
                set(indexed["symbols"][0]),
                set(ops["index_file"]["response"]["symbol_fields"]),
            )

            unchanged = indexer.handle_line(
                json.dumps(
                    {
                        "op": "index_file",
                        "root": str(root),
                        "path": "sample.py",
                        "force": False,
                    }
                )
            )
            self.assertLessEqual(set(unchanged), allowed_index)

            skipped = indexer.handle_line(
                json.dumps(
                    {
                        "op": "index_file",
                        "root": str(root),
                        "path": ".agent-gateway/graph.sqlite",
                    }
                )
            )
            self.assertTrue(skipped["skipped"])
            self.assertLessEqual(set(skipped), allowed_index)

            prepared = indexer.handle_line(
                json.dumps(
                    {
                        "op": "prepare",
                        "root": str(root),
                        "paths": ["sample.py"],
                    }
                )
            )
            self.assertLessEqual(
                set(prepared), set(ops["prepare"]["response"]["fields"])
            )

            batch = indexer.handle_line(
                json.dumps(
                    {
                        "op": "index_batch",
                        "root": str(root),
                        "files": [{"path": "sample.py"}],
                    }
                )
            )
            self.assertLessEqual(
                set(batch), set(ops["index_batch"]["response"]["fields"])
            )
            item_allowed = set(ops["index_batch"]["response"]["item_fields"])
            self.assertLessEqual(set(batch["results"][0]), item_allowed)

            status = indexer.handle_line(
                json.dumps({"op": "status", "root": str(root)})
            )
            self.assertLessEqual(set(status), set(ops["status"]["response"]["fields"]))

            sync = indexer.handle_line(json.dumps({"op": "sync", "root": str(root)}))
            allowed_sync = set().union(
                *[
                    set(fields)
                    for fields in ops["sync"]["response"]["variants"].values()
                ]
            )
            self.assertLessEqual(set(sync), allowed_sync)

            removed = indexer.handle_line(
                json.dumps(
                    {
                        "op": "remove_file",
                        "root": str(root),
                        "path": "sample.py",
                    }
                )
            )
            self.assertLessEqual(
                set(removed), set(ops["remove_file"]["response"]["fields"])
            )

            error = indexer.handle_line(
                json.dumps({"op": "status", "root": str(root / "missing")})
            )
            self.assertFalse(error["ok"])
            self.assertLessEqual(
                set(error), set(self.payload["error_response"]["fields"])
            )
            self.assertIn(error["reason"], self.payload["reason_codes"])

            bad_json = indexer.handle_line("{not-json")
            self.assertFalse(bad_json["ok"])
            self.assertLessEqual(
                set(bad_json), set(self.payload["error_response"]["fields"])
            )

    def test_project_scan_output_and_db_fields_match_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
            result = project_scan.sync(str(root), ENGINE_VERSION, SCHEMA_VERSION)
            self.assertLessEqual(
                set(result),
                set(self.payload["ops"]["sync"]["response"]["variants"]["rebuilt"]),
            )
            stats = result["stats"]
            if not isinstance(stats, dict):
                self.fail("sync result stats must be an object")
            self.assertLessEqual(
                set(stats),
                set(self.payload["database"]["stats_fields"]),
            )
            from agent_gateway.services.graph import store

            db_path = project_paths.graph_db_path(str(root))
            with store.GraphStore(str(db_path), readonly=True) as db:
                self.assertLessEqual(
                    set(db.meta()), set(self.payload["database"]["meta_keys"])
                )


class RuntimeContractTest(unittest.TestCase):
    payload: _RuntimePayload

    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = json.loads(
            (CONTRACTS_DIR / "runtime.json").read_text(encoding="utf-8")
        )

    def test_contract_file_matches_builder(self) -> None:
        self.assertEqual(self.payload, runtime_contract())
        self.assertEqual(self.payload["package"], "agent-gateway")
        self.assertEqual(self.payload["contract_version"], CONTRACT_VERSION)

    def test_runtime_state_fields_match_daemon_writer(self) -> None:
        contract = self.payload["runtime_state"]
        self.assertEqual(
            set(contract["fields"]), {"service", "port", "pid", "startedAt"}
        )
        self.assertEqual(contract["files"]["gateway-edge"], "runtime/gateway-edge.json")
        self.assertEqual(
            contract["files"]["memory-worker"], "runtime/memory-worker.json"
        )
        self.assertEqual(
            contract["files"]["scheduler-worker"], "runtime/scheduler-worker.json"
        )
        self.assertEqual(contract["files"]["proxy"], "runtime/proxy.json")
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"GATEWAY_HOME": tmp}, clear=False):
                path = daemon.write_state(daemon.SERVICE_MCP, 9001, pid=4321)
                if path is None:
                    self.fail("write_state did not return a path")
                self.assertEqual(path, Path(tmp) / "runtime" / "mcp.json")
                payload = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(set(payload), set(contract["fields"]))
                self.assertEqual(payload["service"], "mcp")
                self.assertEqual(payload["port"], 9001)
                self.assertEqual(payload["pid"], 4321)
                self.assertIsInstance(payload["startedAt"], (int, float))
                self.assertEqual(daemon.read_state("mcp"), payload)
                daemon.clear_state("mcp")
                self.assertIsNone(daemon.read_state("mcp"))
                extra = daemon.write_state("mcp", 9001, pid=4321, custom="x")
                if extra is None:
                    self.fail("write_state did not return a path")
                self.assertEqual(
                    json.loads(extra.read_text(encoding="utf-8"))["custom"], "x"
                )
                daemon.clear_state("mcp")

    def test_service_ports_and_config_keys_match(self) -> None:
        services = self.payload["services"]
        for name in ("gatewayEdge", "proxy"):
            port = services[name]["port"]
            entry = config_schema.CONFIG_KEYS[port["config_key"]]
            self.assertEqual(entry["default"], port["launcher_base_port"])
        from agent_gateway.cli import minod

        self.assertEqual(minod.SERVICE_PORTS["gateway-edge"], ("server.mcp.port", 9001))
        self.assertEqual(minod.SERVICE_PORTS["proxy"], ("server.proxy.port", 8613))
        self.assertEqual(services["gatewayEdge"]["health_path"], "/health")
        self.assertEqual(services["proxy"]["health_path"], "/health")
        self.assertEqual(services["memoryWorker"]["transport"], "uds")
        self.assertEqual(services["schedulerWorker"]["transport"], "uds")

    def test_health_contract_matches_conventions(self) -> None:
        health = self.payload["health"]
        self.assertEqual(health["status_enum"], list(HEALTH_STATUSES))
        self.assertEqual(health["status_ok"], HEALTH_STATUS_OK)
        self.assertEqual(self.payload["conventions_file"], "conventions.json")
        data = json.loads((CONTRACTS_DIR / "data.json").read_text(encoding="utf-8"))
        data_names = {item["name"] for item in data["files"]}
        for filename in self.payload["runtime_state"]["files"].values():
            self.assertIn(filename, data_names)
        self.assertEqual(self.payload["runtime_state"]["dir"], storage.RUNTIME_DIR)

    def test_polling_fields_are_documented(self) -> None:
        polling = self.payload["polling"]
        self.assertEqual(polling["state_fields_polled"], ["port", "pid"])
        self.assertGreater(polling["launcher_health_timeout_seconds"], 0)
        self.assertGreater(polling["wait_interval_seconds"], 0)
        for endpoint in self.payload["health"]["endpoints"].values():
            self.assertIn("path", endpoint)
            self.assertIn("fields", endpoint)


if __name__ == "__main__":
    unittest.main()
