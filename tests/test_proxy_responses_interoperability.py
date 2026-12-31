"""Responses client interoperability: governance parity and cache-prefix stability."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from agent_gateway.services.proxy import (
    proxy_output_filter,
    proxy_rule_injection,
    proxy_tool_output_dedup,
)
from tests.test_token_proxy import ProxyTestBase

RULE_TEXT = "INTEROP_TEST_RULE"


def _responses_round(call_id: str, output: object) -> list[dict[str, Any]]:
    return [
        {
            "type": "function_call",
            "call_id": call_id,
            "name": "Bash",
            "arguments": '{"command":"echo hi"}',
        },
        {"type": "function_call_output", "call_id": call_id, "output": output},
    ]


class ResponsesDedupTest(unittest.TestCase):
    def test_duplicate_points_at_first_call_id(self) -> None:
        items = _responses_round("call_a", "same body") + _responses_round(
            "call_b", "same body"
        )
        replaced = proxy_tool_output_dedup.dedup_tool_results(
            {"input": items}, "responses", "zh-Hans"
        )
        self.assertEqual(replaced, 1)
        self.assertEqual(items[1]["output"], "same body")
        self.assertEqual(items[3]["call_id"], "call_b")
        self.assertEqual(
            items[3]["output"],
            "本次工具调用输出与上一次工具调用输出相同，可直接复用，可复用工具输出 id: call_a。这是明确的指示！",
        )

    def test_distinct_text_and_list_output(self) -> None:
        items = _responses_round(
            "call_a", [{"type": "input_text", "text": "same body"}]
        ) + _responses_round("call_b", "different body")
        self.assertEqual(
            proxy_tool_output_dedup.dedup_tool_results(
                {"input": items}, "responses", "en"
            ),
            0,
        )
        self.assertEqual(
            items[1]["output"], [{"type": "input_text", "text": "same body"}]
        )

    def test_duplicate_list_output_preserves_list_shape(self) -> None:
        items = _responses_round(
            "call_a", [{"type": "input_text", "text": "same body"}]
        ) + _responses_round("call_b", [{"type": "input_text", "text": "same body"}])
        self.assertEqual(
            proxy_tool_output_dedup.dedup_tool_results(
                {"input": items}, "responses", "en"
            ),
            1,
        )
        self.assertIn("reusable tool output id: call_a", items[3]["output"][0]["text"])


class ResponsesOutputFilterTest(unittest.TestCase):
    def test_shell_output_is_trimmed_and_non_shell_untouched(self) -> None:
        body = {
            "input": [
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "Bash",
                    "arguments": '{"command":"echo hi"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "c1",
                    "output": "A" * 9000,
                },
                {
                    "type": "function_call",
                    "call_id": "c2",
                    "name": "Read",
                    "arguments": '{"file_path":"a.txt"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "c2",
                    "output": "B" * 9000,
                },
            ]
        }
        stats = proxy_output_filter.filter_tool_outputs(
            body, "responses", json.dumps({"enabled": True}), "zh-Hans"
        )
        self.assertEqual(stats["truncated"], 1)
        self.assertLess(len(body["input"][1]["output"]), 9000)
        self.assertEqual(body["input"][3]["output"], "B" * 9000)


class ResponsesRuleInjectionTest(unittest.TestCase):
    def test_rules_injected_idempotently_and_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "System_Prompts.md"
            path.write_text(RULE_TEXT, encoding="utf-8")
            old = proxy_rule_injection.SYSTEM_PROMPTS_FILE
            proxy_rule_injection.SYSTEM_PROMPTS_FILE = str(path)
            proxy_rule_injection._sys_prompt_path = ""
            try:
                body: dict[str, Any] = {
                    "model": "m",
                    "input": [
                        {"role": "system", "content": "sys"},
                        "hello",
                        {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "again"}],
                        },
                        *_responses_round("c1", "tool out"),
                        {
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "hi"}],
                        },
                    ],
                }
                first, count = proxy_rule_injection._inject_system_prompt(body)
                self.assertEqual(count, 2)
                self.assertIn(RULE_TEXT, json.dumps(body["input"][1]))
                self.assertIn(RULE_TEXT, body["input"][2]["content"][0]["text"])
                self.assertEqual(
                    json.dumps(body["input"][3:]),
                    json.dumps(
                        [
                            *_responses_round("c1", "tool out"),
                            {
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "hi"}],
                            },
                        ]
                    ),
                )
                second, repeat = proxy_rule_injection._inject_system_prompt(body)
                self.assertEqual(repeat, 0)
                self.assertEqual(first, second)
            finally:
                proxy_rule_injection.SYSTEM_PROMPTS_FILE = old
                proxy_rule_injection._sys_prompt_path = ""


class ResponsesProxyGovernanceTests(ProxyTestBase):
    provider_format = "responses"

    def _ok_response(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 1},
            }
        )

    async def test_governance_and_cache_prefix_stability_on_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "System_Prompts.md"
            path.write_text(RULE_TEXT, encoding="utf-8")
            old = proxy_rule_injection.SYSTEM_PROMPTS_FILE
            proxy_rule_injection.SYSTEM_PROMPTS_FILE = str(path)
            proxy_rule_injection._sys_prompt_path = ""
            self._proxy_config = replace(
                self._proxy_config,
                tool_output_dedup_enabled=True,
                response_note_enabled=False,
            )
            try:
                first_input = [
                    {"role": "user", "content": "hello"},
                    *_responses_round("c1", "A" * 9000),
                    *_responses_round("c2", "A" * 9000),
                ]
                self._ok_response()
                resp = await self.proxy.post(
                    "/v1/responses", json={"model": "test-model", "input": first_input}
                )
                self.assertEqual(resp.status, 200)
                await resp.text()
                sent1 = self.upstream.requests[0]["body"]["input"]
                self.assertIn(RULE_TEXT, sent1[0]["content"])
                self.assertLess(len(sent1[2]["output"]), 9000)
                self.assertIn("可复用工具输出 id: c1", sent1[4]["output"])

                second_input = [*first_input, {"role": "user", "content": "next"}]
                self._ok_response()
                resp = await self.proxy.post(
                    "/v1/responses", json={"model": "test-model", "input": second_input}
                )
                self.assertEqual(resp.status, 200)
                await resp.text()
                sent2 = self.upstream.requests[1]["body"]["input"]
                self.assertEqual(sent2[: len(sent1)], sent1)
                self.assertIn(
                    RULE_TEXT,
                    sent2[len(sent1)]["content"],
                )
                self.assertEqual(
                    self.upstream.requests[0]["body"]["prompt_cache_key"],
                    self.upstream.requests[1]["body"]["prompt_cache_key"],
                )
            finally:
                proxy_rule_injection.SYSTEM_PROMPTS_FILE = old
                proxy_rule_injection._sys_prompt_path = ""


class ResponsesClientConvertedGovernanceTests(ProxyTestBase):
    provider_format = "openai"

    def _ok_response(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl_1",
                "object": "chat.completion",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1},
            }
        )

    async def test_governance_survives_conversion_with_stable_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "System_Prompts.md"
            path.write_text(RULE_TEXT, encoding="utf-8")
            old = proxy_rule_injection.SYSTEM_PROMPTS_FILE
            proxy_rule_injection.SYSTEM_PROMPTS_FILE = str(path)
            proxy_rule_injection._sys_prompt_path = ""
            self._proxy_config = replace(
                self._proxy_config,
                tool_output_dedup_enabled=True,
                response_note_enabled=False,
            )
            try:
                first_input = [
                    {"role": "user", "content": "hello"},
                    *_responses_round("c1", "A" * 9000),
                    *_responses_round("c2", "A" * 9000),
                ]
                self._ok_response()
                resp = await self.proxy.post(
                    "/v1/responses", json={"model": "test-model", "input": first_input}
                )
                self.assertEqual(resp.status, 200)
                await resp.text()
                sent1 = self.upstream.requests[0]["body"]["messages"]
                self.assertIn(RULE_TEXT, json.dumps(sent1))
                tool_msgs = [m for m in sent1 if m.get("role") == "tool"]
                self.assertEqual(len(tool_msgs), 2)
                self.assertLess(len(str(tool_msgs[0]["content"])), 9000)
                self.assertIn("可复用工具输出 id: c1", str(tool_msgs[1]["content"]))

                second_input = [*first_input, {"role": "user", "content": "next"}]
                self._ok_response()
                resp = await self.proxy.post(
                    "/v1/responses", json={"model": "test-model", "input": second_input}
                )
                self.assertEqual(resp.status, 200)
                await resp.text()
                sent2 = self.upstream.requests[1]["body"]["messages"]
                self.assertEqual(sent2[: len(sent1)], sent1)
            finally:
                proxy_rule_injection.SYSTEM_PROMPTS_FILE = old
                proxy_rule_injection._sys_prompt_path = ""


class ReviewedRegressionTests(unittest.TestCase):
    def test_mixed_image_output_is_never_deduplicated_or_trimmed(self) -> None:
        def _mixed(image: str) -> list[dict[str, Any]]:
            return [
                {"type": "input_text", "text": "A" * 9000},
                {"type": "input_image", "image_url": f"data:image/png;base64,{image}"},
            ]

        dedup_input = _responses_round("c1", _mixed("AAA")) + _responses_round(
            "c2", _mixed("BBB")
        )
        self.assertEqual(
            proxy_tool_output_dedup.dedup_tool_results(
                {"input": dedup_input}, "responses", "en"
            ),
            0,
        )
        self.assertEqual(dedup_input[1]["output"], _mixed("AAA"))
        self.assertEqual(dedup_input[3]["output"], _mixed("BBB"))

        filter_body = {"input": _responses_round("c1", _mixed("AAA"))}
        self.assertEqual(
            proxy_output_filter.filter_tool_outputs(
                filter_body, "responses", json.dumps({"enabled": True}), "en"
            ),
            {},
        )
        self.assertEqual(filter_body["input"][1]["output"], _mixed("AAA"))


class ResponsesStringInputRuleTests(unittest.TestCase):
    def test_string_input_injected_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "System_Prompts.md"
            path.write_text(RULE_TEXT, encoding="utf-8")
            old = proxy_rule_injection.SYSTEM_PROMPTS_FILE
            proxy_rule_injection.SYSTEM_PROMPTS_FILE = str(path)
            proxy_rule_injection._sys_prompt_path = ""
            try:
                body: dict[str, Any] = {"model": "m", "input": "hello"}
                first, count = proxy_rule_injection._inject_system_prompt(
                    body, api_format="responses"
                )
                self.assertEqual(count, 1)
                self.assertTrue(
                    body["input"].startswith(proxy_rule_injection.RULE_START_MARK)
                )
                self.assertIn(RULE_TEXT, body["input"])
                self.assertTrue(body["input"].endswith("hello"))
                second, repeat = proxy_rule_injection._inject_system_prompt(
                    body, api_format="responses"
                )
                self.assertEqual(repeat, 0)
                self.assertEqual(first, second)
            finally:
                proxy_rule_injection.SYSTEM_PROMPTS_FILE = old
                proxy_rule_injection._sys_prompt_path = ""

    def test_non_responses_format_ignores_stray_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "System_Prompts.md"
            path.write_text(RULE_TEXT, encoding="utf-8")
            old = proxy_rule_injection.SYSTEM_PROMPTS_FILE
            proxy_rule_injection.SYSTEM_PROMPTS_FILE = str(path)
            proxy_rule_injection._sys_prompt_path = ""
            try:
                body: dict[str, Any] = {
                    "model": "m",
                    "input": ["stray"],
                    "messages": [{"role": "user", "content": "hello"}],
                }
                _, count = proxy_rule_injection._inject_system_prompt(
                    body, api_format="anthropic"
                )
                self.assertEqual(count, 1)
                self.assertEqual(body["input"], ["stray"])
                self.assertIn(RULE_TEXT, body["messages"][0]["content"])
            finally:
                proxy_rule_injection.SYSTEM_PROMPTS_FILE = old
                proxy_rule_injection._sys_prompt_path = ""


class ResponsesNoteCoexistenceTests(ProxyTestBase):
    provider_format = "responses"

    def _ok_response(self, text: str) -> None:
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 1},
            }
        )

    async def test_note_injection_and_strip_with_governance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "System_Prompts.md"
            path.write_text(RULE_TEXT, encoding="utf-8")
            old = proxy_rule_injection.SYSTEM_PROMPTS_FILE
            proxy_rule_injection.SYSTEM_PROMPTS_FILE = str(path)
            proxy_rule_injection._sys_prompt_path = ""
            self._proxy_config = replace(
                self._proxy_config,
                tool_output_dedup_enabled=True,
                response_note_enabled=True,
            )
            try:
                first_input = [
                    {"role": "user", "content": "hello"},
                    *_responses_round("c1", "A" * 9000),
                    *_responses_round("c2", "A" * 9000),
                ]
                self._ok_response("ok")
                resp = await self.proxy.post(
                    "/v1/responses", json={"model": "test-model", "input": first_input}
                )
                data = await resp.json()
                note_text = data["output"][0]["content"][0]["text"]
                self.assertIn("test-model", note_text)
                sent1 = self.upstream.requests[0]["body"]["input"]
                self.assertIn(RULE_TEXT, sent1[0]["content"])
                self.assertIn("可复用工具输出 id: c1", sent1[4]["output"])

                second_input = [
                    *first_input,
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": note_text}],
                    },
                ]
                self._ok_response("ok")
                resp = await self.proxy.post(
                    "/v1/responses", json={"model": "test-model", "input": second_input}
                )
                self.assertEqual(resp.status, 200)
                await resp.text()
                sent2 = self.upstream.requests[1]["body"]["input"]
                self.assertEqual(sent2[: len(sent1)], sent1)
                self.assertNotIn("test-model", json.dumps(sent2[len(sent1) :]))
            finally:
                proxy_rule_injection.SYSTEM_PROMPTS_FILE = old
                proxy_rule_injection._sys_prompt_path = ""


if __name__ == "__main__":
    unittest.main()
