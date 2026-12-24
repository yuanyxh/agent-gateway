import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.cli import contracts


class EntryContractTest(unittest.TestCase):
    def test_every_entry_exposes_sync_main(self) -> None:
        self.assertEqual(contracts.check_entries(), [])

    def test_export_writes_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = contracts.export(Path(tmp))
            self.assertTrue((target / "env.json").is_file())
            text = (target / "entries.json").read_text(encoding="utf-8")
            self.assertIn('"gatewayEdge"', text)
            self.assertIn("agent_gateway.services.edge.server", text)
            self.assertIn('"memoryWorker"', text)
            self.assertIn('"schedulerWorker"', text)

    def test_export_declares_persistent_data_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = contracts.export(Path(tmp))
            payload = (target / "data.json").read_text(encoding="utf-8")
        self.assertIn("memory_graph.sqlite", payload)
        self.assertIn("token_usage.sqlite", payload)
        self.assertIn("retrieval_thresholds.json", payload)
        self.assertIn("summarize_last_run", payload)
        self.assertIn("mesh", payload)

    def test_env_suffix_constants_are_collected(self) -> None:
        names = contracts.collect_env_names()
        self.assertIn("GATEWAY_RENDER_PROVIDER", names)
        self.assertIn("QUALITY_ENABLED", names)
        self.assertIn("QUALITY_PROFILES", names)

    def test_async_main_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp) / "fake_entry.py"
            module.write_text("async def main():\n    pass\n", encoding="utf-8")
            with mock.patch.object(contracts, "_module_path", lambda _m: module):
                problems = contracts.check_entries()
        self.assertTrue(any("must be sync" in problem for problem in problems))


if __name__ == "__main__":
    unittest.main()
