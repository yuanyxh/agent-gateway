"""Prefix-stability regressions for cross-protocol request conversion."""

from __future__ import annotations

import copy
from dataclasses import replace
import json
import unittest
from typing import Any, cast

from agent_gateway.services.proxy import protocols
from agent_gateway.services.proxy.proxy_config import get_proxy_config
from agent_gateway.services.proxy.proxy_request_profiles import RequestPolicy
from agent_gateway.services.proxy.proxy_rewrite import _apply_rewrites
from agent_gateway.services.proxy.proxy_state import _ProxyState


def _client_body(turn: int) -> dict[str, Any]:
    assistant_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": "initial reasoning"},
        {"type": "tool_use", "id": "call_1", "name": "Read", "input": {"p": "a"}},
    ]
    user_blocks: list[dict[str, Any]] = [
        {
            "type": "tool_result",
            "tool_use_id": "call_1",
            "content": [{"type": "text", "text": "file a body"}],
        },
        {"type": "text", "text": "inline note text"},
    ]
    if turn >= 2:
        assistant_blocks.extend(
            [
                {"type": "text", "text": "second reasoning"},
                {
                    "type": "tool_use",
                    "id": "call_2",
                    "name": "Grep",
                    "input": {"q": "x"},
                },
            ]
        )
        user_blocks.extend(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "call_2",
                    "content": [{"type": "text", "text": "grep results"}],
                },
                {"type": "text", "text": "second note"},
            ]
        )
    return {
        "model": "example-model",
        "system": [{"type": "text", "text": "SYS"}],
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "start"},
            {"role": "system", "content": [{"type": "text", "text": "MID_SYSTEM_A"}]},
            {"role": "assistant", "content": assistant_blocks},
            {"role": "user", "content": user_blocks},
            {"role": "system", "content": [{"type": "text", "text": "MID_SYSTEM_B"}]},
        ],
    }


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _common_prefix_chars(first: list[Any], second: list[Any]) -> tuple[int, float]:
    count = 0
    while count < min(len(first), len(second)) and _dump(first[count]) == _dump(
        second[count]
    ):
        count += 1
    total = sum(len(_dump(item)) for item in first)
    return count, sum(len(_dump(item)) for item in first[:count]) / max(total, 1)


def _state(
    body: dict[str, Any],
    *,
    raw: bool = False,
    bypass: bool = False,
    api_format: str = "anthropic",
) -> _ProxyState:
    payload = copy.deepcopy(body)
    policy = (
        replace(RequestPolicy("example"), bypass_rewrites=True)
        if bypass
        else RequestPolicy("example")
    )
    return _ProxyState(
        request=cast(Any, None),
        path="v1/messages",
        api_format=api_format,
        provider={"name": "example"},
        provider_format="responses",
        request_body=payload,
        requested_model="example-model",
        body_bytes=json.dumps(payload).encode(),
        record_request_body=copy.deepcopy(body),
        note_parts=[],
        upstream="https://example.invalid/v1/responses",
        raw=raw,
        route_tier="example",
        route_reason="example",
        route_detail="",
        proxy_config=get_proxy_config(),
        policy=policy,
    )


class CachePrefixStabilityTests(unittest.TestCase):
    def test_responses_pairing_and_tool_history_in_prefix(self) -> None:
        first = protocols.convert_request(_client_body(1), "anthropic", "responses")
        second = protocols.convert_request(_client_body(2), "anthropic", "responses")
        count, retained = _common_prefix_chars(first["input"], second["input"])
        self.assertGreaterEqual(retained, 0.65)
        self.assertIn(
            "function_call_output", [i.get("type") for i in first["input"][:count]]
        )
        items = second["input"]
        calls = [
            (i, item["call_id"])
            for i, item in enumerate(items)
            if item.get("type") == "function_call"
        ]
        outputs = [
            (i, item["call_id"])
            for i, item in enumerate(items)
            if item.get("type") == "function_call_output"
        ]
        self.assertEqual([c for _, c in calls], [c for _, c in outputs])
        for (call_idx, call_id), (out_idx, _) in zip(calls, outputs):
            self.assertEqual(out_idx, call_idx + 1)
            self.assertEqual(items[out_idx]["call_id"], call_id)

    def test_openai_pairing_and_tool_history_in_prefix(self) -> None:
        first = protocols.convert_request(_client_body(1), "anthropic", "openai")
        second = protocols.convert_request(_client_body(2), "anthropic", "openai")
        count, retained = _common_prefix_chars(first["messages"], second["messages"])
        self.assertGreaterEqual(retained, 0.7)
        self.assertIn("tool", [m.get("role") for m in first["messages"][:count]])
        second_roles = [m.get("role") for m in second["messages"]]
        for index, role in enumerate(second_roles):
            if role == "tool":
                self.assertEqual(second_roles[index - 1], "assistant")

    def test_system_role_messages_are_preserved(self) -> None:
        responses = protocols.convert_request(_client_body(1), "anthropic", "responses")
        developers = [
            item for item in responses["input"] if item.get("role") == "developer"
        ]
        self.assertEqual(len(developers), 2)
        self.assertIn("MID_SYSTEM_A", developers[0]["content"][0]["text"])
        self.assertIn("MID_SYSTEM_B", developers[1]["content"][0]["text"])

        openai = protocols.convert_request(_client_body(1), "anthropic", "openai")
        system_texts = [
            m["content"] for m in openai["messages"] if m["role"] == "system"
        ]
        self.assertEqual(system_texts, ["SYS", "MID_SYSTEM_A", "MID_SYSTEM_B"])

    def test_duplicate_tool_result_keeps_first_full_output(self) -> None:
        body = {
            "model": "example-model",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "c1", "name": "Read", "input": {}}
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "c1",
                            "content": [{"type": "text", "text": "FULL CONTENT"}],
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": "c1",
                            "content": [{"type": "text", "text": "reuse note"}],
                        },
                    ],
                },
            ],
        }
        responses = protocols.convert_request(body, "anthropic", "responses")
        outputs = [
            i["output"]
            for i in responses["input"]
            if i.get("type") == "function_call_output"
        ]
        self.assertEqual(outputs, ["FULL CONTENT"])

        openai = protocols.convert_request(body, "anthropic", "openai")
        tools = [m["content"] for m in openai["messages"] if m.get("role") == "tool"]
        self.assertEqual(tools, ["FULL CONTENT"])

    def test_orphan_tool_result_is_not_duplicated(self) -> None:
        body = {
            "model": "example-model",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "orphan",
                            "content": [{"type": "text", "text": "data"}],
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": "orphan",
                            "content": [{"type": "text", "text": "data"}],
                        },
                    ],
                }
            ],
        }
        responses = protocols.convert_request(body, "anthropic", "responses")
        outputs = [
            i for i in responses["input"] if i.get("type") == "function_call_output"
        ]
        self.assertEqual(len(outputs), 1)
        openai = protocols.convert_request(body, "anthropic", "openai")
        self.assertEqual(
            len([m for m in openai["messages"] if m.get("role") == "tool"]), 1
        )

    def test_multi_block_user_message_not_split(self) -> None:
        body = {
            "model": "example-model",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "before"},
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": "AAAA",
                            },
                        },
                        {"type": "text", "text": "after"},
                    ],
                }
            ],
        }
        responses = protocols.convert_request(body, "anthropic", "responses")
        users = [i for i in responses["input"] if i.get("role") == "user"]
        self.assertEqual(len(users), 1)
        self.assertEqual(
            [b["type"] for b in users[0]["content"]],
            ["input_text", "input_image", "input_text"],
        )
        openai = protocols.convert_request(body, "anthropic", "openai")
        self.assertEqual(
            len([m for m in openai["messages"] if m.get("role") == "user"]), 1
        )

    def test_prompt_cache_key_stable_and_transparent_paths_exempt(self) -> None:
        first = _state(_client_body(1))
        _apply_rewrites(first)
        second = _state(_client_body(2))
        _apply_rewrites(second)
        key = str(first.request_body.get("prompt_cache_key") or "")
        self.assertEqual(len(key), 12)
        self.assertEqual(second.request_body.get("prompt_cache_key"), key)

        custom = {
            "model": "example-model",
            "instructions": "SYS",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
            ],
            "prompt_cache_key": "client-key",
        }
        preserved = _state(custom, api_format="responses")
        _apply_rewrites(preserved)
        self.assertEqual(preserved.request_body.get("prompt_cache_key"), "client-key")

        for state in (
            _state(_client_body(1), raw=True),
            _state(_client_body(1), bypass=True),
        ):
            _apply_rewrites(state)
            self.assertNotIn("prompt_cache_key", state.request_body)


if __name__ == "__main__":
    unittest.main()
