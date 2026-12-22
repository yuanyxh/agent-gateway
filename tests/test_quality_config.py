import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config_loader  # noqa: E402
from agent_gateway.core import config as core_config  # noqa: E402
from agent_gateway.services.quality import config as quality_config  # noqa: E402


class QualityConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        for key in list(os.environ):
            if key.startswith("QUALITY_"):
                os.environ.pop(key, None)
        os.environ["GATEWAY_HOME"] = self.tmp.name
        os.environ["GATEWAY_CACHE"] = self.tmp.name

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_defaults_load_without_config_file(self) -> None:
        os.environ["GATEWAY_CONFIG"] = str(Path(self.tmp.name) / "missing.yaml")
        config_loader.reset_cache()
        cfg = quality_config.load_quality_config()
        self.assertIsInstance(cfg.enabled, bool)
        self.assertTrue(cfg.pipeline)
        profile = cfg.profile("default")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertTrue(profile.prompt)
        self.assertGreater(profile.max_chars, 0)
        self.assertAlmostEqual(sum(d.weight for d in profile.dimensions), 1.0)
        self.assertGreater(cfg.llm.timeout, 0)
        self.assertGreaterEqual(cfg.llm.concurrency, 1)
        self.assertGreaterEqual(cfg.rules.min_chars, 0)
        self.assertIsInstance(cfg.cache.enabled, bool)
        self.assertTrue(cfg.db_path.endswith("quality.sqlite"))

    def test_env_overrides_yaml_and_clamps_values(self) -> None:
        path = Path(self.tmp.name) / "agent-gateway.yaml"
        path.write_text(
            "quality:\n  enabled: true\n  llm:\n    timeout: 30\n    concurrency: 2\n",
            encoding="utf-8",
        )
        os.environ["GATEWAY_CONFIG"] = str(path)
        os.environ["QUALITY_LLM_TIMEOUT"] = "45"
        os.environ["QUALITY_LLM_CONCURRENCY"] = "3"
        os.environ["QUALITY_CACHE_ENABLED"] = "false"
        os.environ["QUALITY_PROFILES"] = (
            '{"default":{"prompt":"quality_score","maxChars":2000,'
            '"dimensions":[{"name":"depth","weight":2,"description":"d"},'
            '{"name":"evidence","weight":1,"description":"e"}]}}'
        )
        config_loader.reset_cache()
        cfg = quality_config.load_quality_config()
        self.assertEqual(cfg.llm.timeout, 45.0)
        self.assertEqual(cfg.llm.concurrency, 3)
        self.assertFalse(cfg.cache.enabled)
        profile = cfg.profile("default")
        assert profile is not None
        self.assertEqual(profile.max_chars, 2000)
        self.assertEqual([d.name for d in profile.dimensions], ["depth", "evidence"])

    def test_invalid_extreme_values_are_clamped(self) -> None:
        os.environ["GATEWAY_CONFIG"] = str(Path(self.tmp.name) / "missing.yaml")
        os.environ["QUALITY_LLM_TIMEOUT"] = "999"
        os.environ["QUALITY_LLM_CONCURRENCY"] = "0"
        os.environ["QUALITY_PROFILES"] = (
            '{"default":{"prompt":"quality_score","maxChars":1,'
            '"dimensions":[{"name":"depth","weight":1,"description":"d"}]}}'
        )
        config_loader.reset_cache()
        cfg = quality_config.load_quality_config()
        self.assertGreater(cfg.llm.timeout, 0)
        self.assertLess(cfg.llm.timeout, 999)
        self.assertGreaterEqual(cfg.llm.concurrency, 1)
        profile = cfg.profile("default")
        assert profile is not None
        self.assertGreater(profile.max_chars, 1)

    def test_invalid_profiles_json_falls_back_to_default(self) -> None:
        os.environ["GATEWAY_CONFIG"] = str(Path(self.tmp.name) / "missing.yaml")
        os.environ["QUALITY_PROFILES"] = "{not json"
        config_loader.reset_cache()
        cfg = quality_config.load_quality_config()
        self.assertIn("default", cfg.profiles)
        self.assertTrue(cfg.profiles["default"].dimensions)

    def test_yaml_fallback_registers_all_quality_env_keys(self) -> None:
        expected = {
            "QUALITY_ENABLED",
            "QUALITY_PIPELINE",
            "QUALITY_PROFILES",
            "QUALITY_DB_PATH",
            "QUALITY_LLM_TIMEOUT",
            "QUALITY_LLM_MAX_TOKENS",
            "QUALITY_LLM_CONCURRENCY",
            "QUALITY_LLM_MAX_ATTEMPTS",
            "QUALITY_LLM_CIRCUIT_THRESHOLD",
            "QUALITY_LLM_CIRCUIT_COOLDOWN",
            "QUALITY_RULES_MIN_CHARS",
            "QUALITY_CACHE_ENABLED",
            "QUALITY_CACHE_TTL_DAYS",
            "QUALITY_CACHE_MAX_ENTRIES",
            "QUALITY_STATS_RETENTION_DAYS",
        }
        self.assertTrue(expected.issubset(core_config._YAML_FALLBACKS))

    def test_pipeline_defaults_when_blank(self) -> None:
        os.environ["GATEWAY_CONFIG"] = str(Path(self.tmp.name) / "missing.yaml")
        os.environ["QUALITY_PIPELINE"] = " , "
        config_loader.reset_cache()
        cfg = quality_config.load_quality_config()
        self.assertTrue(cfg.pipeline)

    def test_db_path_expands_user_home(self) -> None:
        os.environ["GATEWAY_CONFIG"] = str(Path(self.tmp.name) / "missing.yaml")
        os.environ["QUALITY_DB_PATH"] = "~/quality/test.sqlite"
        config_loader.reset_cache()
        cfg = quality_config.load_quality_config()
        self.assertFalse(cfg.db_path.startswith("~"))
        self.assertTrue(cfg.db_path.endswith("quality/test.sqlite"))


if __name__ == "__main__":
    unittest.main()
