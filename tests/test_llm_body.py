"""Thinking-disable carried over each API protocol."""

import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.types import JsonValue
from agent_gateway.llm import client


def _target(endpoint: str, api_format: str = client.API_OPENAI) -> client.LLMTarget:
    return client.LLMTarget(
        endpoint=endpoint, model="m", api_key="k", api_format=api_format
    )


class ThinkingBodyTest(unittest.TestCase):
    def _body(
        self, target: client.LLMTarget, disable_thinking: bool = True
    ) -> dict[str, JsonValue]:
        return client._body(
            "hi",
            target,
            system=None,
            temperature=None,
            max_tokens=128,
            disable_thinking=disable_thinking,
            extra_body=None,
        )

    def test_every_openai_endpoint_sends_both_disable_forms(self) -> None:
        for endpoint in (
            "https://api.xiaomimimo.com/v1/chat/completions",
            "https://api.example.com/v1/chat/completions",
        ):
            with self.subTest(endpoint=endpoint):
                body = self._body(_target(endpoint))
                self.assertEqual(body["thinking"], {"type": "disabled"})
                self.assertEqual(body["reasoning_effort"], "none")
                self.assertNotIn("enable_thinking", body)

    def test_openai_keeps_thinking_when_not_disabled(self) -> None:
        body = self._body(
            _target("https://api.example.com/v1/chat/completions"),
            disable_thinking=False,
        )
        self.assertNotIn("thinking", body)
        self.assertNotIn("reasoning_effort", body)
        self.assertNotIn("enable_thinking", body)

    def test_anthropic_keeps_thinking_block(self) -> None:
        body = self._body(
            _target("https://api.anthropic.com/v1/messages", client.API_ANTHROPIC)
        )
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", body)
        self.assertNotIn("enable_thinking", body)

    def test_system_prompt_is_folded_into_user_message(self) -> None:
        body = client._body(
            "hello",
            _target("https://api.example.com/v1/chat/completions"),
            system="rules",
            temperature=None,
            max_tokens=128,
            disable_thinking=False,
            extra_body=None,
        )
        self.assertEqual(
            body["messages"],
            [
                {
                    "role": "user",
                    "content": (
                        "---system_prompts\nrules\n---system_prompts\n\n"
                        "---content\nhello\n---content"
                    ),
                }
            ],
        )

    def test_empty_system_keeps_plain_user_message(self) -> None:
        body = client._body(
            "hello",
            _target("https://api.example.com/v1/chat/completions"),
            system="  ",
            temperature=None,
            max_tokens=128,
            disable_thinking=False,
            extra_body=None,
        )
        self.assertEqual(body["messages"], [{"role": "user", "content": "hello"}])


class ResponseExtractionTest(unittest.TestCase):
    def test_only_first_choice_and_block_determine_text(self) -> None:
        chat: dict[str, JsonValue] = {
            "choices": [
                {"message": {"content": "ok"}, "finish_reason": "stop"},
                {"delta": 5},
            ]
        }
        self.assertEqual(client._extract_text(chat, client.API_OPENAI), "ok")
        self.assertEqual(client._extract_required(chat, client.API_OPENAI), "ok")
        anthropic: dict[str, JsonValue] = {
            "content": [{"type": "text", "text": "ok"}, {"type": "tool_use"}],
            "stop_reason": "end_turn",
        }
        self.assertEqual(client._extract_text(anthropic, client.API_ANTHROPIC), "ok")
        self.assertEqual(
            client._extract_required(anthropic, client.API_ANTHROPIC), "ok"
        )

    def test_non_object_response_is_rejected(self) -> None:
        fake = mock.Mock()
        fake.post.return_value = SimpleNamespace(status_code=200, json=lambda: [])
        target = _target("https://api.example.com/v1/chat/completions")
        with mock.patch.object(client, "_SYNC_CLIENT", fake):
            self.assertIsNone(client.chat("hi", target=target))
            with self.assertRaises(client.LLMClientError) as ctx:
                client.chat("hi", target=target, raise_on_error=True)
        self.assertEqual(ctx.exception.kind, "invalid_response")
        self.assertIn("llm.response", str(ctx.exception))

    def test_malformed_first_choice_is_not_skipped(self) -> None:
        chat: dict[str, JsonValue] = {"choices": [5, {"message": {"content": "later"}}]}
        self.assertIsNone(client._extract_text(chat, client.API_OPENAI))
        with self.assertRaises(client.LLMClientError) as ctx:
            client._extract_required(chat, client.API_OPENAI)
        self.assertEqual(ctx.exception.kind, "no_choices")
        anthropic: dict[str, JsonValue] = {"content": [5, {"text": "later"}]}
        self.assertEqual(client._extract_text(anthropic, client.API_ANTHROPIC), "")
        with self.assertRaises(client.LLMClientError) as ctx:
            client._extract_required(anthropic, client.API_ANTHROPIC)
        self.assertEqual(ctx.exception.kind, "no_content")


if __name__ == "__main__":
    unittest.main()
