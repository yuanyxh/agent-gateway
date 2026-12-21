import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.cli.runtime_contracts import (
    graph_protocol_contract,
    runtime_contract,
)
from agent_gateway.core import config_schema, daemon, project_paths, storage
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


class GraphProtocolContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(
            (CONTRACTS_DIR / "graph-protocol.json").read_text(encoding="utf-8")
        )

    def test_contract_file_matches_builder(self):
        self.assertEqual(self.payload, graph_protocol_contract())
        self.assertEqual(self.payload["package"], "agent-gateway")
        self.assertEqual(self.payload["contract_version"], CONTRACT_VERSION)
        self.assertEqual(self.payload["engine"]["version"], ENGINE_VERSION)
        self.assertEqual(self.payload["engine"]["schema_version"], SCHEMA_VERSION)

    def test_reason_and_error_codes_are_registered(self):
        graph_codes = set(ERROR_NAMESPACES["graph"])
        for code in self.payload["reason_codes"]:
            self.assertTrue(is_registered_error(code), code)
            self.assertIn(code, graph_codes)
        self.assertIn("skipped_large", graph_codes)
        self.assertEqual(set(self.payload["conventions_errors"]["codes"]), graph_codes)

    def test_project_config_matches_actual_reader(self):
        config_schema_fields = self.payload["project_config"]["fields"]
        self.assertEqual(
            set(config_schema_fields), {"includes", "excludes", "languages"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(project_scan._config(str(root)), {})
            state = root / project_paths.DEFAULT_STATE_DIR
            state.mkdir()
            (state / "config.json").write_text(
                json.dumps(
                    {
                        "includes": ["src/**"],
                        "excludes": ["**/*.gen.py"],
                        "languages": ["python"],
                        "ignored": True,
                    }
                ),
                encoding="utf-8",
            )
            loaded = project_scan._config(str(root))
            for field in config_schema_fields:
                self.assertIn(field, loaded)
                self.assertIsInstance(loaded[field], list)

    def test_state_dir_rules_match_constants(self):
        state = self.payload["state_dir"]
        self.assertEqual(state["default"], project_paths.DEFAULT_STATE_DIR)
        self.assertEqual(state["config_key"], "graph.stateDir")
        self.assertEqual(state["files"]["graph_db"], project_paths.GRAPH_DB)
        self.assertEqual(state["files"]["project_config"], "config.json")
        self.assertEqual(state["files"]["indexer_marker"], "indexer.json")
        self.assertEqual(state["files"]["indexer_lock"], "indexer.lock")
        self.assertEqual(state["files"]["graph_log"], "graph.log")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            with mock.patch.dict(
                os.environ, {"GATEWAY_PROJECT_DIR": "custom-state"}, clear=False
            ):
                self.assertEqual(
                    project_paths.project_state_dir(str(root)),
                    root / "custom-state",
                )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GATEWAY_PROJECT_DIR", None)
                self.assertEqual(
                    project_paths.graph_db_path(str(root)),
                    root / project_paths.DEFAULT_STATE_DIR / project_paths.GRAPH_DB,
                )

    def test_legacy_host_skip_removed(self):
        self.assertIn(".agent-gateway", analysis.SKIP_DIRS)
        self.assertNotIn(".utility", analysis.SKIP_DIRS)
        self.assertTrue(analysis.skip_dir(".utility"))

    def test_indexer_ops_match_contract_output_fields(self):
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

    def test_project_scan_output_and_db_fields_match_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
            result = project_scan.sync(str(root), ENGINE_VERSION, SCHEMA_VERSION)
            self.assertLessEqual(
                set(result),
                set(self.payload["ops"]["sync"]["response"]["variants"]["rebuilt"]),
            )
            self.assertLessEqual(
                set(result["stats"]),
                set(self.payload["database"]["stats_fields"]),
            )
            from agent_gateway.services.graph import store

            db_path = project_paths.graph_db_path(str(root))
            with store.GraphStore(str(db_path), readonly=True) as db:
                self.assertLessEqual(
                    set(db.meta()), set(self.payload["database"]["meta_keys"])
                )


class RuntimeContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(
            (CONTRACTS_DIR / "runtime.json").read_text(encoding="utf-8")
        )

    def test_contract_file_matches_builder(self):
        self.assertEqual(self.payload, runtime_contract())
        self.assertEqual(self.payload["package"], "agent-gateway")
        self.assertEqual(self.payload["contract_version"], CONTRACT_VERSION)

    def test_runtime_state_fields_match_daemon_writer(self):
        contract = self.payload["runtime_state"]
        self.assertEqual(
            set(contract["fields"]), {"service", "port", "pid", "startedAt"}
        )
        self.assertEqual(contract["files"]["mcp"], "runtime/mcp.json")
        self.assertEqual(contract["files"]["proxy"], "runtime/proxy.json")
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"GATEWAY_HOME": tmp}, clear=False):
                path = daemon.write_state(daemon.SERVICE_MCP, 9001, pid=4321)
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
                self.assertEqual(
                    json.loads(extra.read_text(encoding="utf-8"))["custom"], "x"
                )
                daemon.clear_state("mcp")

    def test_service_ports_and_config_keys_match(self):
        services = self.payload["services"]
        for name in ("mcp", "proxy"):
            port = services[name]["port"]
            entry = config_schema.CONFIG_KEYS[port["config_key"]]
            self.assertEqual(entry["default"], port["launcher_base_port"])
        from agent_gateway.cli import minod

        self.assertEqual(minod.SERVICE_PORTS["mcp"], ("server.mcp.port", 9001))
        self.assertEqual(minod.SERVICE_PORTS["proxy"], ("server.proxy.port", 8613))
        self.assertEqual(services["mcp"]["health_path"], "/health")
        self.assertEqual(services["proxy"]["health_path"], "/health")

    def test_health_contract_matches_conventions(self):
        health = self.payload["health"]
        self.assertEqual(health["status_enum"], list(HEALTH_STATUSES))
        self.assertEqual(health["status_ok"], HEALTH_STATUS_OK)
        self.assertEqual(self.payload["conventions_file"], "conventions.json")
        data = json.loads((CONTRACTS_DIR / "data.json").read_text(encoding="utf-8"))
        data_names = {item["name"] for item in data["files"]}
        for filename in self.payload["runtime_state"]["files"].values():
            self.assertIn(filename, data_names)
        self.assertEqual(self.payload["runtime_state"]["dir"], storage.RUNTIME_DIR)

    def test_polling_fields_are_documented(self):
        polling = self.payload["polling"]
        self.assertEqual(polling["state_fields_polled"], ["port", "pid"])
        self.assertGreater(polling["launcher_health_timeout_seconds"], 0)
        self.assertGreater(polling["wait_interval_seconds"], 0)
        for endpoint in self.payload["health"]["endpoints"].values():
            self.assertIn("path", endpoint)
            self.assertIn("fields", endpoint)


if __name__ == "__main__":
    unittest.main()
