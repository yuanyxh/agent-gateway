"""Protocol adapter layer: registry, request/response/stream conversion."""

from __future__ import annotations

import json
import unittest
from typing import Any

from agent_gateway.services.proxy import protocols


class ProtocolRegistryTests(unittest.TestCase):
    def test_detection_matches_legacy_heuristics(self) -> None:
        self.assertEqual(
            protocols.detect_format({"system": [{"type": "text", "text": "s"}]}),
            "anthropic",
        )
        self.assertEqual(
            protocols.detect_format({"messages": [{"role": "system", "content": "s"}]}),
            "openai",
        )
        self.assertEqual(
            protocols.detect_format({"tools": [{"name": "a", "input_schema": {}}]}),
            "anthropic",
        )
        self.assertEqual(
            protocols.detect_format(
                {"tools": [{"type": "function", "function": {"name": "a"}}]}
            ),
            "openai",
        )
        self.assertEqual(protocols.detect_format({}), "anthropic")
        self.assertEqual(
            protocols.detect_format(
                {
                    "system": [{"type": "text", "text": "s"}],
                    "messages": [{"role": "system", "content": "s"}],
                }
            ),
            "anthropic",
        )

    def test_paths_and_provider_mapping(self) -> None:
        self.assertEqual(protocols.format_from_path("v1/messages"), "anthropic")
        self.assertEqual(
            protocols.format_from_path("v1/messages/count_tokens"), "anthropic"
        )
        self.assertEqual(protocols.format_from_path("v1/chat/completions"), "openai")
        self.assertEqual(protocols.format_from_path("v1/completions"), "openai")
        self.assertIsNone(protocols.format_from_path("v1/models"))
        self.assertEqual(
            protocols.provider_path("v1/messages", "openai"), "v1/chat/completions"
        )
        self.assertEqual(
            protocols.provider_path("v1/chat/completions", "anthropic"),
            "v1/messages",
        )
        self.assertEqual(
            protocols.provider_path("v1/completions", "anthropic"), "v1/messages"
        )
        self.assertEqual(
            protocols.provider_path("v1/messages", "anthropic"), "v1/messages"
        )
        self.assertEqual(
            protocols.provider_path("v1/messages/count_tokens", "openai"),
            "v1/messages/count_tokens",
        )

    def test_unknown_protocol_raises(self) -> None:
        with self.assertRaises(ValueError):
            protocols.get_protocol("gemini")


class AnthropicToOpenAIRequestTests(unittest.TestCase):
    def test_tool_reference_is_degraded_and_max_completion_tokens_used(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "gpt6",
                "max_tokens": 16,
                "system": [{"type": "text", "text": "SYS"}],
                "tools": [
                    {
                        "name": "get_x",
                        "description": "x",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "get_x",
                                "input": {"a": 1},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_1",
                                "content": [
                                    {
                                        "type": "tool_reference",
                                        "tool_name": "mcp__x__recall",
                                    },
                                    {"type": "text", "text": "done"},
                                ],
                            }
                        ],
                    },
                ],
            },
            "anthropic",
            "openai",
        )
        self.assertEqual(converted["max_completion_tokens"], 16)
        self.assertNotIn("max_tokens", converted)
        self.assertNotIn("tool_reference", json.dumps(converted))
        tool_messages = [m for m in converted["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0]["tool_call_id"], "toolu_1")
        self.assertIsInstance(tool_messages[0]["content"], str)
        self.assertIn("[tool loaded: mcp__x__recall]", tool_messages[0]["content"])
        self.assertIn("done", tool_messages[0]["content"])
        assistant = [m for m in converted["messages"] if m.get("role") == "assistant"]
        self.assertEqual(assistant[0]["tool_calls"][0]["function"]["name"], "get_x")
        self.assertEqual(
            assistant[0]["tool_calls"][0]["function"]["arguments"], '{"a": 1}'
        )
        self.assertEqual(converted["tools"][0]["type"], "function")
        self.assertEqual(
            converted["tools"][0]["function"]["parameters"],
            {"type": "object", "properties": {}},
        )
        self.assertEqual(converted["messages"][0], {"role": "system", "content": "SYS"})

    def test_images_tool_choice_stop_and_thinking(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "max_tokens": 2048,
                "stop_sequences": ["END"],
                "top_k": 10,
                "thinking": {"type": "enabled", "budget_tokens": 1024},
                "tools": [{"name": "t", "input_schema": {"type": "object"}}],
                "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "look"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": "AAAA",
                                },
                            },
                        ],
                    }
                ],
            },
            "anthropic",
            "openai",
        )
        self.assertEqual(converted["stop"], ["END"])
        self.assertNotIn("top_k", converted)
        self.assertNotIn("thinking", converted)
        self.assertEqual(converted["reasoning_effort"], "low")
        self.assertEqual(converted["tool_choice"], "required")
        self.assertIs(converted["parallel_tool_calls"], False)
        user = converted["messages"][0]
        self.assertIsInstance(user["content"], list)
        self.assertEqual(
            user["content"][1],
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,AAAA"},
            },
        )

    def test_tool_choice_named_tool(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "max_tokens": 8,
                "tool_choice": {"type": "tool", "name": "get_x"},
                "messages": [{"role": "user", "content": "hi"}],
            },
            "anthropic",
            "openai",
        )
        self.assertEqual(
            converted["tool_choice"],
            {"type": "function", "function": {"name": "get_x"}},
        )


class OpenAIToAnthropicRequestTests(unittest.TestCase):
    def test_developer_system_max_completion_images_and_parallel(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "max_completion_tokens": 256,
                "stop": "END",
                "reasoning_effort": "low",
                "parallel_tool_calls": False,
                "tool_choice": "required",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_x",
                            "description": "x",
                            "parameters": {"type": "object"},
                        },
                    }
                ],
                "messages": [
                    {"role": "developer", "content": "DEV"},
                    {"role": "system", "content": [{"type": "text", "text": "SYS"}]},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "look"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/jpeg;base64,BBBB"},
                            },
                        ],
                    },
                    {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "calling"}],
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_x",
                                    "arguments": '{"a": 1}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": [
                            {"type": "text", "text": "ok"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,CCCC"},
                            },
                            {"type": "input_audio", "input_audio": {}},
                        ],
                    },
                ],
            },
            "openai",
            "anthropic",
        )
        self.assertEqual(converted["max_tokens"], 256)
        self.assertEqual(converted["stop_sequences"], ["END"])
        self.assertEqual(
            converted["thinking"], {"type": "enabled", "budget_tokens": 255}
        )
        self.assertEqual(converted["tool_choice"]["type"], "any")
        self.assertIs(converted["tool_choice"]["disable_parallel_tool_use"], True)
        system_text = "".join(block.get("text", "") for block in converted["system"])
        self.assertEqual(system_text, "DEV\nSYS")
        user = converted["messages"][0]
        self.assertEqual(user["content"][1]["type"], "image")
        self.assertEqual(
            user["content"][1]["source"],
            {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"},
        )
        assistant = converted["messages"][1]
        self.assertEqual(assistant["content"][0]["text"], "calling")
        self.assertEqual(assistant["content"][1]["type"], "tool_use")
        self.assertEqual(assistant["content"][1]["input"], {"a": 1})
        tool_user = converted["messages"][2]
        self.assertEqual(tool_user["role"], "user")
        result_block = tool_user["content"][0]
        self.assertEqual(result_block["type"], "tool_result")
        self.assertEqual(result_block["tool_use_id"], "call_1")
        self.assertEqual(result_block["content"][0]["text"], "ok")
        self.assertEqual(result_block["content"][1]["source"]["type"], "base64")
        self.assertEqual(result_block["content"][2]["text"], "[input_audio content]")
        self.assertEqual(converted["tools"][0]["input_schema"], {"type": "object"})

    def test_consecutive_tool_messages_merge_into_one_user_message(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "messages": [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "a", "arguments": "{}"},
                            },
                            {
                                "id": "c2",
                                "type": "function",
                                "function": {"name": "b", "arguments": "{}"},
                            },
                        ],
                    },
                    {"role": "tool", "tool_call_id": "c1", "content": "r1"},
                    {"role": "tool", "tool_call_id": "c2", "content": "r2"},
                ],
            },
            "openai",
            "anthropic",
        )
        tool_messages = [m for m in converted["messages"] if m["role"] == "user"]
        self.assertEqual(len(tool_messages), 1)
        blocks = tool_messages[0]["content"]
        self.assertEqual([b["tool_use_id"] for b in blocks], ["c1", "c2"])
        self.assertEqual([b["content"] for b in blocks], ["r1", "r2"])


class ResponseConversionTests(unittest.TestCase):
    def test_openai_response_to_anthropic_usage_and_tool_calls(self) -> None:
        converted = protocols.convert_response(
            {
                "id": "chatcmpl_1",
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "hi",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "Read",
                                        "arguments": '{"p": "a"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 10,
                    "prompt_tokens_details": {"cached_tokens": 60},
                },
            },
            "openai",
            "anthropic",
        )
        self.assertEqual(converted["type"], "message")
        self.assertEqual(converted["stop_reason"], "tool_use")
        self.assertEqual(converted["content"][0], {"type": "text", "text": "hi"})
        self.assertEqual(converted["content"][1]["type"], "tool_use")
        self.assertEqual(converted["content"][1]["input"], {"p": "a"})
        self.assertEqual(converted["usage"]["input_tokens"], 40)
        self.assertEqual(converted["usage"]["cache_read_input_tokens"], 60)
        self.assertEqual(converted["usage"]["output_tokens"], 10)

    def test_anthropic_response_to_openai_usage_and_stop(self) -> None:
        converted = protocols.convert_response(
            {
                "id": "msg_1",
                "model": "m",
                "content": [
                    {"type": "thinking", "thinking": "t", "signature": "sig"},
                    {"type": "text", "text": "hi"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Read",
                        "input": {"p": "a"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 40,
                    "cache_read_input_tokens": 60,
                    "cache_creation_input_tokens": 5,
                    "output_tokens": 10,
                },
            },
            "anthropic",
            "openai",
        )
        self.assertEqual(converted["choices"][0]["finish_reason"], "tool_calls")
        message = converted["choices"][0]["message"]
        self.assertEqual(message["content"], "hi")
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "Read")
        self.assertEqual(
            message["tool_calls"][0]["function"]["arguments"], '{"p": "a"}'
        )
        self.assertEqual(converted["usage"]["prompt_tokens"], 105)
        self.assertEqual(converted["usage"]["completion_tokens"], 10)
        self.assertEqual(converted["usage"]["total_tokens"], 115)
        self.assertEqual(
            converted["usage"]["prompt_tokens_details"]["cached_tokens"], 60
        )

    def test_unknown_openai_finish_reason_falls_back(self) -> None:
        converted = protocols.convert_response(
            {"choices": [{"message": {"content": "x"}, "finish_reason": "weird"}]},
            "openai",
            "anthropic",
        )
        self.assertEqual(converted["stop_reason"], "end_turn")


class StreamConversionTests(unittest.TestCase):
    def test_openai_stream_to_anthropic(self) -> None:
        converter = protocols.create_stream_converter("openai", "anthropic")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [
                        {"index": 0, "delta": {"content": "hi"}, "finish_reason": None}
                    ],
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "Read",
                                            "arguments": '{"p":',
                                        },
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "function": {"arguments": "1}"}}
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 10,
                        "prompt_tokens_details": {"cached_tokens": 60},
                    },
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn("event: message_start", text)
        self.assertIn('"text": "hi"', text)
        self.assertIn('"type": "tool_use"', text)
        self.assertIn('"name": "Read"', text)
        self.assertIn('"partial_json": "1}"', text)
        self.assertIn('"stop_reason": "tool_use"', text)
        self.assertIn('"input_tokens": 40', text)
        self.assertIn('"cache_read_input_tokens": 60', text)
        self.assertIn('"output_tokens": 10', text)
        self.assertIn("event: message_stop", text)
        record = converter.record_body()
        assert record is not None
        self.assertEqual(record["model"], "m")
        self.assertEqual(record["stop_reason"], "tool_use")
        self.assertEqual(record["usage"]["prompt_tokens"], 100)
        self.assertEqual(record["usage"]["completion_tokens"], 10)

    def test_anthropic_stream_to_openai(self) -> None:
        converter = protocols.create_stream_converter("anthropic", "openai")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "type": "message_start",
                    "message": {
                        "model": "m",
                        "usage": {
                            "input_tokens": 40,
                            "cache_read_input_tokens": 10,
                            "cache_creation_input_tokens": 5,
                            "output_tokens": 0,
                        },
                    },
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "hello"},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Grep",
                        "input": {},
                    },
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": "{}"},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_start",
                    "index": 2,
                    "content_block": {"type": "thinking", "thinking": ""},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "thinking_delta", "thinking": "hmm"},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 10},
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn('"content": "hello"', text)
        self.assertIn('"name": "Grep"', text)
        self.assertIn('"arguments": "{}"', text)
        self.assertIn('"finish_reason": "tool_calls"', text)
        self.assertIn('"prompt_tokens": 55', text)
        self.assertIn('"completion_tokens": 10', text)
        self.assertIn('"cached_tokens": 10', text)
        self.assertNotIn("hmm", text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        record = converter.record_body()
        assert record is not None
        self.assertEqual(record["stop_reason"], "tool_use")
        self.assertEqual(record["usage"]["input_tokens"], 40)
        self.assertEqual(record["usage"]["output_tokens"], 10)


class ExtractionDispatchTests(unittest.TestCase):
    def test_sse_extractors_dispatch_by_format(self) -> None:
        openai_sse = (
            'data: {"model":"m","choices":[{"index":0,"delta":{"content":"hi",'
            '"tool_calls":[{"index":0,"function":{"name":"Read"}}]},'
            '"finish_reason":"stop"}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}\n\n'
            "data: [DONE]\n\n"
        ).encode()
        anthropic_sse = (
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
            '"content_block":{"type":"tool_use","id":"t","name":"Grep"}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"yo"}}\n\n'
        ).encode()
        usage = protocols.extract_usage_from_sse(openai_sse, "openai")
        assert usage is not None
        self.assertEqual(usage["stop_reason"], "end_turn")
        self.assertEqual(usage["usage"]["input_tokens"], 7)
        self.assertEqual(usage["usage"]["output_tokens"], 3)
        self.assertEqual(
            protocols.extract_tool_names_from_sse(openai_sse, "openai"), ["Read"]
        )
        self.assertEqual(protocols.extract_output_from_sse(openai_sse, "openai"), "hi")
        self.assertEqual(
            protocols.extract_tool_name_from_sse(anthropic_sse, "anthropic"), "Grep"
        )
        self.assertEqual(
            protocols.extract_output_from_sse(anthropic_sse, "anthropic"), "yo"
        )


class ResponseNamesTests(unittest.TestCase):
    def test_response_tool_names_by_protocol(self) -> None:
        anthropic_behaved: dict[str, Any] = {
            "content": [
                {"type": "tool_use", "name": "Read"},
                {"type": "tool_use", "name": "Grep"},
            ]
        }
        self.assertEqual(
            protocols.get_protocol("anthropic").response_tool_names(anthropic_behaved),
            ["Read", "Grep"],
        )
        openai_behaved: dict[str, Any] = {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "Read"}},
                            {"function": {"name": "Grep"}},
                        ]
                    }
                }
            ]
        }
        self.assertEqual(
            protocols.get_protocol("openai").response_tool_names(openai_behaved),
            ["Read", "Grep"],
        )


class ReviewRegressionTests(unittest.TestCase):
    def test_legacy_function_call_response_converts_to_tool_use(self) -> None:
        converted = protocols.convert_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": "x",
                            "function_call": {"name": "f", "arguments": '{"a": 1}'},
                        },
                        "finish_reason": "function_call",
                    }
                ]
            },
            "openai",
            "anthropic",
        )
        self.assertEqual(converted["stop_reason"], "tool_use")
        tool_blocks = [
            block for block in converted["content"] if block.get("type") == "tool_use"
        ]
        self.assertEqual(len(tool_blocks), 1)
        self.assertEqual(tool_blocks[0]["name"], "f")
        self.assertEqual(tool_blocks[0]["input"], {"a": 1})

    def test_legacy_function_call_stream_converts_to_tool_use(self) -> None:
        converter = protocols.create_stream_converter("openai", "anthropic")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "function_call": {
                                    "name": "f",
                                    "arguments": '{"a":',
                                }
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"function_call": {"arguments": "1}"}},
                            "finish_reason": "function_call",
                        }
                    ],
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn('"type": "tool_use"', text)
        self.assertIn('"name": "f"', text)
        self.assertIn('"partial_json": "1}"', text)
        self.assertIn('"stop_reason": "tool_use"', text)

    def test_anthropic_stream_unknown_stop_reason_keeps_raw_for_record(self) -> None:
        converter = protocols.create_stream_converter("anthropic", "openai")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "weird_reason"},
                    "usage": {"output_tokens": 1},
                }
            )
        )
        out.extend(converter.finish())
        self.assertIn('"finish_reason": "stop"', "".join(out))
        record = converter.record_body()
        assert record is not None
        self.assertEqual(record["stop_reason"], "weird_reason")

    def test_openai_stream_tool_without_name_is_flushed_on_finish(self) -> None:
        converter = protocols.create_stream_converter("openai", "anthropic")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": "0",
                                        "id": "c1",
                                        "function": {"arguments": "{}"},
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn('"type": "tool_use"', text)
        self.assertIn('"id": "c1"', text)
        self.assertIn('"partial_json": "{}"', text)

    def test_untrusted_json_boundaries(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "max_tokens": 64,
                "temperature": True,
                "top_p": False,
                "thinking": {"type": "enabled", "budget_tokens": True},
                "tools": [
                    {"type": "function", "function": {"name": "ok"}},
                    {"type": "other", "function": {"name": "skip"}},
                    {"type": "function", "function": "bad"},
                ],
                "messages": [{"role": "user", "content": "hi"}],
            },
            "openai",
            "anthropic",
        )
        self.assertNotIn("temperature", converted)
        self.assertNotIn("top_p", converted)
        self.assertEqual(converted["thinking"]["budget_tokens"], 63)
        self.assertEqual([tool["name"] for tool in converted["tools"]], ["ok"])

    def test_openai_system_multi_part_join_and_refusal_fallback(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "messages": [
                    {
                        "role": "system",
                        "content": [
                            {"type": "text", "text": "A"},
                            {"type": "text", "text": "B"},
                        ],
                    },
                    {"role": "user", "content": "hi"},
                ],
            },
            "openai",
            "anthropic",
        )
        self.assertEqual(
            "".join(block["text"] for block in converted["system"]), "A\nB"
        )
        refused = protocols.convert_response(
            {
                "choices": [
                    {
                        "message": {"content": "answer", "refusal": "nope"},
                        "finish_reason": "stop",
                    }
                ]
            },
            "openai",
            "anthropic",
        )
        self.assertEqual([block["text"] for block in refused["content"]], ["answer"])
