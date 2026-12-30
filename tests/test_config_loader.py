import json
import os
import sys
import tempfile
import unittest

from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config, config_loader
from agent_gateway.core.types import BoundaryError

SLASH_TMP = "/" + "tmp"


class ConfigLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        config_loader.reset_cache()

    def tearDown(self) -> None:
        config_loader.reset_cache()
        self._tmp.cleanup()

    def _write(self, text: str) -> None:
        (self.root / "agent-gateway.yaml").write_text(text, encoding="utf-8")

    def test_missing_file_is_empty(self) -> None:
        self.assertEqual(config_loader.load(self.root / "agent-gateway.yaml"), {})

    def test_nested_value_and_missing_level(self) -> None:
        self._write("llm:\n  apiKey: secret\n  model: m1\n")
        data = config_loader.load(self.root / "agent-gateway.yaml")
        llm = data.get("llm")
        assert isinstance(llm, dict)
        self.assertEqual(llm["apiKey"], "secret")
        self.assertEqual(config_loader.value("llm.model"), None)

    def test_dotted_value_reads_loaded_file(self) -> None:
        self._write("language: en\n")
        with mock.patch.dict(os.environ, {"GATEWAY_HOME": str(self.root)}):
            config_loader.reset_cache()
            self.assertEqual(config_loader.value("language"), "en")

    def test_invalid_yaml_falls_back_to_empty(self) -> None:
        self._write("llm: [unclosed\n")
        self.assertEqual(config_loader.load(self.root / "agent-gateway.yaml"), {})

    def test_yaml_date_nodes_are_serialized_as_strings(self) -> None:
        self._write("created: 2026-12-22\nupdated: 2026-12-22T10:30:00\n")
        data = config_loader.load(self.root / "agent-gateway.yaml")
        self.assertEqual(data.get("created"), "2026-12-22")
        self.assertEqual(data.get("updated"), "2026-12-22T10:30:00")

    def test_non_mapping_document_is_empty(self) -> None:
        self._write("- a\n- b\n")
        self.assertEqual(config_loader.load(self.root / "agent-gateway.yaml"), {})

    def test_invalid_nodes_raise_boundary_error_with_path_and_do_not_cache(
        self,
    ) -> None:
        path = self.root / "agent-gateway.yaml"
        for text, where in (
            ("llm:\n  1: value\n", "config.llm"),
            ("ratio: .nan\n", "config.ratio"),
            ("a: &a\n  b: *a\n", "config.a"),
        ):
            with self.subTest(text=text):
                self._write(text)
                with self.assertRaises(BoundaryError) as ctx:
                    config_loader.load(path)
                self.assertIn(where, ctx.exception.where)
        self._write("llm:\n  model: recovered\n")
        data = config_loader.load(path)
        self.assertEqual(data.get("llm"), {"model": "recovered"})

    def test_cache_invalidates_when_file_changes(self) -> None:
        self._write("llm:\n  model: first\n")
        path = self.root / "agent-gateway.yaml"
        first = config_loader.load(path).get("llm")
        assert isinstance(first, dict)
        self.assertEqual(first["model"], "first")
        self._write("llm:\n  model: second-longer-name\n")
        second = config_loader.load(path).get("llm")
        assert isinstance(second, dict)
        self.assertEqual(second["model"], "second-longer-name")


class ConfigFallbackTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        config_loader.reset_cache()
        self._env = mock.patch.dict(
            os.environ, {"GATEWAY_HOME": str(self.root)}, clear=False
        )
        self._env.start()
        for key in config._YAML_FALLBACKS:
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        self._env.stop()
        config_loader.reset_cache()
        self._tmp.cleanup()

    def _write(self, text: str) -> None:
        (self.root / "agent-gateway.yaml").write_text(text, encoding="utf-8")
        config_loader.reset_cache()

    def test_neuron_review_concurrency_reads_yaml(self) -> None:
        self._write("memory:\n  neuron:\n    reviewConcurrency: 6\n")
        self.assertEqual(config.memory_neuron_review_concurrency(), 6)

    def test_env_wins_over_yaml(self) -> None:
        self._write("llm:\n  model: from-yaml\nserver:\n  proxy:\n    port: 9000\n")
        os.environ["SUMMARY_MODEL"] = "from-env"
        os.environ["MODEL_PROXY_PORT"] = "9123"
        try:
            self.assertEqual(config.summary_model(), "from-env")
            self.assertEqual(config.model_proxy_port(), 9123)
        finally:
            os.environ.pop("SUMMARY_MODEL")
            os.environ.pop("MODEL_PROXY_PORT")

    def test_text_fallback(self) -> None:
        self._write("llm:\n  model: m1\nserver:\n  proxy:\n    port: 9000\n")
        self.assertEqual(config.summary_model(), "m1")
        self.assertEqual(config.model_proxy_port(), 9000)
        self.assertEqual(config.llm_proxy_base_url(), "http://127.0.0.1:9000/raw/v1")
        self.assertFalse(hasattr(config, "ai_api_key"))
        self.assertFalse(hasattr(config, "summary_api_url"))

    def test_numeric_fallback_keeps_convention(self) -> None:
        self._write("llm:\n  timeout: 45\n")
        self.assertEqual(config.llm_timeout(), 45.0)
        self._write("llm:\n  timeout: 0\n")
        self.assertEqual(config.llm_timeout(), 120.0)

    def test_csv_fallback(self) -> None:
        self._write("notes:\n  excludeTags:\n    - a\n    - b\n")
        self.assertEqual(config.summary_exclude_tags(), {"a", "b"})

    def test_null_key_uses_default(self) -> None:
        self._write("notes:\n  excludeTags:\n")
        self.assertEqual(config.summary_exclude_tags(), set())

    def test_notes_dir_derives_from_config_root(self) -> None:
        self._write("notes:\n  dir: ''\n")
        self.assertEqual(config.notes_dir(), str(self.root / "notes"))

    def test_notes_dir_honours_configured_path(self) -> None:
        self._write(f"notes:\n  dir: {SLASH_TMP}/some-notes\n")
        self.assertEqual(config.notes_dir(), f"{SLASH_TMP}/some-notes")

    def test_unknown_key_uses_default(self) -> None:
        self._write("llm:\n  model: m1\n")
        self.assertEqual(config.get("NOT_INJECTED_ENV", "x"), "x")

    def test_output_filter_camel_case_and_numeric_coercion(self) -> None:
        self._write(
            "server:\n"
            "  proxy:\n"
            "    outputFilter:\n"
            "      maxBytes: true\n"
            "      bypassTools: [read]\n"
            "      rules:\n"
            "        - command: npm\n"
            "          maxBytes: true\n"
            "          dropLines: [a, b]\n"
        )
        payload = json.loads(config.proxy_output_filter_text())
        self.assertEqual(payload["max_bytes"], 1)
        self.assertEqual(payload["bypass_tools"], ["read"])
        self.assertEqual(payload["rules"][0]["max_bytes"], 1)
        self.assertEqual(payload["rules"][0]["drop_lines"], ["a", "b"])
        self.assertEqual(config._coerce_int(float("nan"), 7), 7)
        self.assertEqual(config._coerce_int(float("inf"), 7), 7)
        self.assertEqual(config._coerce_int(True, 7), 1)

    def test_zero_protect_threshold_disables_it(self) -> None:
        # 0 must mean "off": every importance is >= 0, so returning 0 would make
        # the weekly pass treat every memory as protected.
        self._write("memory:\n  protectImportance: 0\n")
        self.assertIsNone(config.memory_protect_importance())

    def test_protect_threshold_is_read_from_config(self) -> None:
        self._write("memory:\n  protectImportance: 8\n")
        self.assertEqual(config.memory_protect_importance(), 8)

    def test_zero_summary_budget_disables_folding(self) -> None:
        self._write("memory:\n  maxSummaries: 0\n  maxSummariesPerEpisode: 0\n")
        self.assertIsNone(config.memory_max_summaries())
        self.assertIsNone(config.memory_max_summaries_per_episode())

    def test_rank_signals_default_to_zero(self) -> None:
        self._write("memory:\n  rankSignal:\n    recency: 0.2\n")
        weights = config.rank_signal_weights()

        self.assertEqual(weights["recency"], 0.2)
        self.assertEqual(weights["access"], 0.0)


if __name__ == "__main__":
    unittest.main()
