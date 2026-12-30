import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core import config, config_loader, paths

SLASH_TMP = "/" + "tmp"


def _resolved(value: str) -> Path:
    return Path(os.path.abspath(value))


class PathsTest(unittest.TestCase):
    def test_gateway_home(self) -> None:
        with patch.dict(os.environ, {"GATEWAY_HOME": f"{SLASH_TMP}/gh"}, clear=True):
            self.assertEqual(paths.gateway_home(), _resolved(f"{SLASH_TMP}/gh"))

    def test_default_home_is_agent_gateway(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            expected = Path.home() / ".config" / "agent-gateway"
            self.assertEqual(paths.gateway_home(), expected.resolve())

    def test_gateway_cache_env_wins(self) -> None:
        with patch.dict(os.environ, {"GATEWAY_CACHE": f"{SLASH_TMP}/gc"}, clear=True):
            self.assertEqual(paths.gateway_cache(), _resolved(f"{SLASH_TMP}/gc"))

    def test_data_dir_prefers_gateway_home(self) -> None:
        with patch.dict(os.environ, {"GATEWAY_HOME": f"{SLASH_TMP}/gh"}, clear=True):
            self.assertEqual(config.data_dir(), f"{SLASH_TMP}/gh")


class ConfigFileTest(unittest.TestCase):
    def test_defaults_to_home_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gateway-home-") as home:
            with patch.dict(os.environ, {"GATEWAY_HOME": home}, clear=True):
                self.assertEqual(
                    config_loader.config_file(),
                    _resolved(home) / "agent-gateway.yaml",
                )

    def test_gateway_config_wins(self) -> None:
        env = {
            "GATEWAY_CONFIG": f"{SLASH_TMP}/x/custom.yaml",
            "GATEWAY_HOME": f"{SLASH_TMP}/gh",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                config_loader.config_file(), _resolved(f"{SLASH_TMP}/x/custom.yaml")
            )


if __name__ == "__main__":
    unittest.main()
