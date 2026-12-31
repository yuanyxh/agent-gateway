"""Model alias routing and default LLM target resolution."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import config_loader
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client
from agent_gateway.services.proxy import proxy_config


class DefaultTargetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("acme", "alice", str(self.root))
        (self.root / "agent-gateway.yaml").write_text(
            """
llm:
  model: legacy-model
server:
  proxy:
    port: 9333
""",
            encoding="utf-8",
        )
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def test_default_target_uses_model_and_local_proxy(self) -> None:
        target = client.resolve_llm_target(self.ctx)
        self.assertEqual(
            target.endpoint, "http://127.0.0.1:9333/raw/v1/chat/completions"
        )
        self.assertEqual(target.model, "legacy-model")
        self.assertEqual(target.tenant_id, "acme")
        self.assertEqual(target.api_format, "openai")
        self.assertFalse(hasattr(target, "api_key"))
        self.assertTrue(target.configured)

    def test_headers_mark_internal_strict_route_and_token(self) -> None:
        target = client.resolve_llm_target(self.ctx)
        with mock.patch.dict(
            os.environ, {"GATEWAY_INTERNAL_TOKEN": "secret-token"}, clear=False
        ):
            headers = client._headers(target)
        self.assertEqual(headers["x-gateway-internal-route"], "strict")
        self.assertEqual(headers["x-gateway-internal-token"], "secret-token")
        self.assertEqual(headers["x-tenant-id"], "acme")
        self.assertNotIn("authorization", headers)


class ModelAliasRoutingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.providers = [
            {
                "name": "personal",
                "url": "https://personal.example",
                "models": ["shared-model"],
            },
            {
                "name": "corp",
                "url": "https://corp.example",
                "models": ["shared-model", "corp-model"],
                "aliases": {"corp/shared": "shared-model"},
            },
            {
                "name": "invalid",
                "url": "https://invalid.example",
                "models": ["other-model"],
                "aliases": {"broken/alias": "not-listed"},
            },
            {
                "name": "empty-models",
                "url": "https://empty.example",
                "models": [],
                "aliases": {"empty/alias": "anything"},
            },
        ]
        self.cfg = cast(Any, SimpleNamespace(providers=self.providers))

    def test_model_match_selects_provider_when_no_alias_matches(self) -> None:
        selected, model, reason = proxy_config._match_provider("shared-model", self.cfg)
        self.assertEqual(
            (selected["name"], model, reason),
            ("personal", "shared-model", "model_match"),
        )

    def test_alias_wins_over_same_named_model_in_same_provider(self) -> None:
        cfg = cast(
            Any,
            SimpleNamespace(
                providers=[
                    {
                        "name": "p",
                        "url": "https://p.example",
                        "models": ["a", "b"],
                        "aliases": {"a": "b"},
                    }
                ],
            ),
        )
        selected, model, reason = proxy_config._match_provider("a", cfg)
        self.assertEqual((selected["name"], model, reason), ("p", "b", "alias_match"))

    def test_alias_shadows_another_providers_exact_model(self) -> None:
        cfg = cast(
            Any,
            SimpleNamespace(
                providers=[
                    {"name": "a", "url": "https://a.example", "models": ["m1"]},
                    {
                        "name": "b",
                        "url": "https://b.example",
                        "models": ["m2"],
                        "aliases": {"m1": "m2"},
                    },
                ],
            ),
        )
        selected, model, reason = proxy_config._match_provider("m1", cfg)
        self.assertEqual((selected["name"], model, reason), ("b", "m2", "alias_match"))

    def test_alias_selects_provider_and_real_upstream_model(self) -> None:
        selected, model, reason = proxy_config._match_provider("corp/shared", self.cfg)
        self.assertEqual(
            (selected["name"], model, reason), ("corp", "shared-model", "alias_match")
        )

    def test_alias_target_must_be_listed_in_provider_models(self) -> None:
        for alias in ("broken/alias", "empty/alias"):
            selected, model, reason = proxy_config._match_provider(alias, self.cfg)
            self.assertEqual(
                (selected["name"], model, reason),
                ("personal", "shared-model", "default_provider"),
            )

    def test_aliases_are_trimmed_and_non_string_ignored(self) -> None:
        cfg = cast(
            Any,
            SimpleNamespace(
                providers=[
                    {
                        "name": "p",
                        "url": "https://p.example",
                        "models": ["m"],
                        "aliases": {" a ": " m ", "bad": 1, "": "m"},
                    }
                ],
            ),
        )
        selected, model, reason = proxy_config._match_provider("a", cfg)
        self.assertEqual((selected["name"], model, reason), ("p", "m", "alias_match"))
        selected, model, reason = proxy_config._match_provider("bad", cfg)
        self.assertEqual(
            (selected["name"], model, reason), ("p", "m", "default_provider")
        )

    def test_unknown_model_falls_back_to_first_provider(self) -> None:
        selected, model, reason = proxy_config._match_provider("unknown", self.cfg)
        self.assertEqual(
            (selected["name"], model, reason),
            ("personal", "shared-model", "default_provider"),
        )


if __name__ == "__main__":
    unittest.main()
