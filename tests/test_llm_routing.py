"""Stage 3 LLM profile resolution, routing priority and secret isolation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from agent_gateway.core import config as gateway_config
from agent_gateway.core import config_loader, project_config
from agent_gateway.core.project_config import ProjectConfig
from agent_gateway.core.project_registry import register_project
from agent_gateway.core.tenant import TenantContext
from agent_gateway.llm import client
from agent_gateway.services.proxy import proxy_config, proxy_state


class _Resp:
    status_code = 200
    text = ""

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}


class _FakeHttp:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _Resp:
        self.calls.append({"url": url, **kwargs})
        return _Resp()


class LlmRoutingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ctx = TenantContext("acme", "alice", str(self.root))
        (self.root / "agent-gateway.yaml").write_text(
            """
llm:
  baseURL: https://legacy.example/v1
  model: legacy-model
  apiKey: legacy-key
  defaultProfile: fast
  profiles:
    fast:
      baseURL: https://fast.example/v1
      model: fast-model
      apiFormat: openai
      apiKey: fast-key
    envkey:
      baseURL: https://env.example/v1
      model: env-model
      apiKey: inline-key
      apiKeyEnv: STAGE3_LLM_KEY
""",
            encoding="utf-8",
        )
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)
        self.addCleanup(self._tmp.cleanup)

    def test_profile_resolution_priority_and_env_key(self) -> None:
        config_loader.reset_cache()
        with mock.patch.dict(os.environ, {"STAGE3_LLM_KEY": "env-secret"}):
            fast = client.resolve_llm_target(self.ctx, "fast")
        self.assertEqual(fast.endpoint, "https://fast.example/v1/chat/completions")
        self.assertEqual(fast.model, "fast-model")
        self.assertEqual(fast.api_key, "fast-key")
        self.assertEqual(fast.api_format, "openai")
        with mock.patch.dict(os.environ, {"STAGE3_LLM_KEY": "env-secret"}):
            env_target = client.resolve_llm_target(self.ctx, "envkey")
        self.assertEqual(env_target.api_key, "env-secret")
        project = ProjectConfig(llm_provider_profile="envkey")
        with mock.patch.dict(os.environ, {"STAGE3_LLM_KEY": "env-secret"}):
            by_project = client.resolve_llm_target(self.ctx, None, project)
        self.assertEqual(by_project.model, "env-model")
        explicit = client.resolve_llm_target(self.ctx, "fast", project)
        self.assertEqual(explicit.model, "fast-model")
        default = client.resolve_llm_target(self.ctx, None)
        self.assertEqual(default.model, "fast-model")
        with mock.patch.object(gateway_config, "llm_default_profile", return_value=""):
            legacy = client.resolve_llm_target(self.ctx, None)
        self.assertEqual(legacy.endpoint, "https://legacy.example/v1/chat/completions")
        self.assertEqual(legacy.model, "legacy-model")
        self.assertEqual(legacy.api_key, "legacy-key")

    def test_profile_resolution_logs_without_secrets(self) -> None:
        with self.assertLogs("server", level="INFO") as captured:
            target = client.resolve_llm_target(self.ctx, "fast")
        joined = "\n".join(captured.output)
        self.assertIn("llm_profile_resolved", joined)
        self.assertIn("fast-model", joined)
        self.assertNotIn("fast-key", joined)
        self.assertNotIn("fast.example", joined)
        self.assertEqual(target.api_key, "fast-key")

    def test_chat_profile_selects_endpoint_model_and_key(self) -> None:
        from agent_gateway.core.tenant import bind_tenant_context

        fake = _FakeHttp()
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(client.logger, "log"),
            bind_tenant_context(self.ctx),
        ):
            text = client.chat("hello", profile="fast")
        self.assertEqual(text, "ok")
        call = fake.calls[0]
        self.assertEqual(call["url"], "https://fast.example/v1/chat/completions")
        self.assertEqual(call["json"]["model"], "fast-model")
        self.assertEqual(call["headers"]["authorization"], "Bearer fast-key")

    def test_rest_chat_accepts_profile_and_provider_alias(self) -> None:
        from agent_gateway.services.rest import routes as rest_routes

        for body_key in ("profile", "provider"):
            with mock.patch.object(
                client,
                "chat_result",
                return_value=client.LLMCallResult(text="ok"),
            ) as chat:
                import asyncio

                response = asyncio.run(
                    rest_routes.api_llm_chat(
                        cast(
                            Any,
                            SimpleNamespace(
                                json=mock.AsyncMock(
                                    return_value={"prompt": "hi", body_key: "fast"}
                                )
                            ),
                        )
                    )
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(chat.call_args.kwargs["profile"], "fast")

    def test_proxy_provider_priority_profile_model_default(self) -> None:
        providers = [
            {"name": "default", "url": "https://a.example", "models": ["m-default"]},
            {
                "name": "corp",
                "url": "https://corp.example",
                "models": ["m-corp"],
                "profile": "corp",
            },
            {"name": "fast", "url": "https://fast.example", "models": ["m-fast"]},
        ]
        cfg = cast(Any, SimpleNamespace(providers=providers, upstream_url=""))
        selected, model = proxy_config._resolve_provider("m-fast", cfg, "corp")
        self.assertEqual(selected["name"], "corp")
        self.assertEqual(model, "m-fast")
        selected, model = proxy_config._resolve_provider("m-fast", cfg, "missing")
        self.assertEqual(selected["name"], "fast")
        selected, model = proxy_config._resolve_provider("unknown", cfg, "")
        self.assertEqual(selected["name"], "default")
        self.assertEqual(model, "m-default")

    def test_proxy_project_config_profile_and_header_priority(self) -> None:
        project_root = self.root / "project"
        project_root.mkdir()
        project = project_root / ".agent-gateway"
        project.mkdir()
        (project / "config.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "ownership": {"tenant": self.ctx.tenant_id},
                    "llm": {"providerProfile": "corp"},
                }
            ),
            encoding="utf-8",
        )
        register_project(self.ctx, "proj", str(project_root))
        request = SimpleNamespace(headers={"X-Gateway-Project-Root": str(project_root)})
        self.assertEqual(
            proxy_state._request_profile(request, self.ctx),  # type: ignore[arg-type]
            "corp",
        )
        request_header = SimpleNamespace(
            headers={
                "X-Gateway-Profile": "fast",
                "X-Gateway-Project-Root": str(project_root),
            }
        )
        self.assertEqual(
            proxy_state._request_profile(request_header, self.ctx),  # type: ignore[arg-type]
            "fast",
        )
        self.assertEqual(
            project_config.load_project_config(str(project_root)).llm_provider_profile,
            "corp",
        )


if __name__ == "__main__":
    unittest.main()
