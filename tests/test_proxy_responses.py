"""OpenAI Responses adapter: detection, paths, conversion, streaming, extraction."""

from __future__ import annotations

import json
import unittest
from typing import Any

from agent_gateway.services.proxy import protocols


class ResponsesRegistryTests(unittest.TestCase):
    def test_detection_and_paths(self) -> None:
        self.assertEqual(protocols.format_from_path("v1/responses"), "responses")
        self.assertEqual(
            protocols.detect_format({"model": "m", "input": "hi"}), "responses"
        )
        self.assertEqual(
            protocols.detect_format({"messages": [{"role": "user", "content": "hi"}]}),
            "anthropic",
        )
        self.assertEqual(
            protocols.provider_path("v1/messages", "responses"),
            "v1/responses",
        )
        self.assertEqual(
            protocols.provider_path("v1/chat/completions", "responses"),
            "v1/responses",
        )
        self.assertEqual(
            protocols.provider_path("v1/responses", "anthropic"),
            "v1/messages",
        )
        self.assertEqual(
            protocols.provider_path("v1/responses", "openai"),
            "v1/chat/completions",
        )
        self.assertIn("responses", protocols.protocol_names())


class ResponsesRequestConversionTests(unittest.TestCase):
    def test_anthropic_request_to_responses(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "gpt6",
                "max_tokens": 64,
                "system": [{"type": "text", "text": "SYS"}],
                "thinking": {"type": "enabled", "budget_tokens": 2048},
                "tools": [
                    {
                        "name": "get_x",
                        "description": "x",
                        "input_schema": {
                            "type": "object",
                            "properties": {},
                        },
                    }
                ],
                "tool_choice": {"type": "tool", "name": "get_x"},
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
                                "content": [{"type": "text", "text": "ok"}],
                            }
                        ],
                    },
                ],
            },
            "anthropic",
            "responses",
        )
        self.assertEqual(converted["instructions"], "SYS")
        self.assertEqual(converted["max_output_tokens"], 64)
        self.assertEqual(
            converted["reasoning"],
            {"effort": "medium", "summary": "auto"},
        )
        self.assertIs(converted["store"], False)
        self.assertEqual(
            converted["tools"],
            [
                {
                    "type": "function",
                    "name": "get_x",
                    "description": "x",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        )
        self.assertEqual(
            converted["tool_choice"], {"type": "function", "name": "get_x"}
        )
        items = converted["input"]
        self.assertEqual(items[0]["role"], "user")
        self.assertEqual(items[1]["type"], "function_call")
        self.assertEqual(items[1]["call_id"], "toolu_1")
        self.assertEqual(items[1]["arguments"], '{"a": 1}')
        self.assertEqual(items[2]["type"], "function_call_output")
        self.assertEqual(items[2]["call_id"], "toolu_1")
        self.assertEqual(items[2]["output"], "ok")

    def test_responses_request_to_anthropic(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "instructions": "SYS",
                "max_output_tokens": 128,
                "parallel_tool_calls": False,
                "reasoning": {"effort": "high"},
                "tools": [
                    {
                        "type": "function",
                        "name": "Read",
                        "description": "read",
                        "parameters": {"type": "object", "properties": {}},
                    }
                ],
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hi"}],
                    },
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "Read",
                        "arguments": '{"path":"a"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": "done",
                    },
                    {
                        "role": "developer",
                        "content": "DEV",
                    },
                ],
            },
            "responses",
            "anthropic",
        )
        self.assertEqual(converted["system"], [{"type": "text", "text": "SYS\nDEV"}])
        self.assertEqual(converted["max_tokens"], 128)
        self.assertEqual(converted["thinking"]["type"], "enabled")
        self.assertEqual(converted["thinking"]["budget_tokens"], 127)
        self.assertEqual(converted["tools"][0]["name"], "Read")
        self.assertEqual(
            converted["tool_choice"],
            {"type": "auto", "disable_parallel_tool_use": True},
        )
        roles = [m["role"] for m in converted["messages"]]
        self.assertEqual(roles, ["user", "assistant", "user"])
        assistant = converted["messages"][1]["content"]
        self.assertEqual(assistant[0]["type"], "tool_use")
        self.assertEqual(assistant[0]["id"], "call_1")
        tool_result = converted["messages"][2]["content"][0]
        self.assertEqual(tool_result["type"], "tool_result")
        self.assertEqual(tool_result["tool_use_id"], "call_1")

    def test_responses_request_to_openai_chat(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "input": "hello",
                "max_output_tokens": 16,
            },
            "responses",
            "openai",
        )
        self.assertEqual(converted["messages"][0]["content"], "hello")
        self.assertEqual(converted["max_completion_tokens"], 16)


class ResponsesResponseConversionTests(unittest.TestCase):
    def test_responses_response_to_anthropic(self) -> None:
        converted = protocols.convert_response(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "m",
                "output": [
                    {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "think"}],
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "hello"}],
                    },
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "Read",
                        "arguments": '{"path":"a"}',
                    },
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 60},
                },
            },
            "responses",
            "anthropic",
        )
        self.assertEqual(converted["model"], "m")
        types = [block["type"] for block in converted["content"]]
        self.assertEqual(types, ["thinking", "text", "tool_use"])
        self.assertEqual(converted["content"][1]["text"], "hello")
        self.assertEqual(converted["content"][2]["id"], "call_1")
        self.assertEqual(converted["stop_reason"], "tool_use")
        self.assertEqual(converted["usage"]["input_tokens"], 40)
        self.assertEqual(converted["usage"]["cache_read_input_tokens"], 60)
        self.assertEqual(converted["usage"]["output_tokens"], 10)

    def test_anthropic_response_to_responses(self) -> None:
        converted = protocols.convert_response(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": [
                    {"type": "text", "text": "hello"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Read",
                        "input": {"path": "a"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 40,
                    "cache_read_input_tokens": 60,
                    "output_tokens": 10,
                },
            },
            "anthropic",
            "responses",
        )
        self.assertEqual(converted["object"], "response")
        self.assertEqual(converted["status"], "completed")
        self.assertEqual(
            [item["type"] for item in converted["output"]],
            ["message", "function_call"],
        )
        self.assertEqual(converted["output"][1]["arguments"], '{"path": "a"}')
        self.assertEqual(converted["usage"]["input_tokens"], 100)
        self.assertEqual(
            converted["usage"]["input_tokens_details"]["cached_tokens"], 60
        )
        self.assertEqual(converted["usage"]["output_tokens"], 10)

    def test_incomplete_max_tokens_to_anthropic_max_tokens(self) -> None:
        converted = protocols.convert_response(
            {
                "id": "resp_1",
                "object": "response",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "model": "m",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "cut"}],
                    }
                ],
                "usage": {"input_tokens": 5, "output_tokens": 2},
            },
            "responses",
            "anthropic",
        )
        self.assertEqual(converted["stop_reason"], "max_tokens")


class ResponsesStreamConversionTests(unittest.TestCase):
    def _responses_events(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "response.created",
                "response": {"id": "resp_1", "model": "m", "output": []},
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                },
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "output_index": 0,
                "delta": "hi",
            },
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "Read",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 1,
                "delta": '{"p":',
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "Read",
                    "arguments": '{"p":1}',
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "model": "m",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "Read",
                            "arguments": '{"p":1}',
                        }
                    ],
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 60},
                    },
                },
            },
        ]

    def test_responses_stream_to_anthropic(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        out: list[str] = []
        for chunk in self._responses_events():
            out.extend(converter.feed(chunk))
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn("event: message_start", text)
        self.assertIn('"text": "hi"', text)
        self.assertIn('"type": "tool_use"', text)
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
        self.assertEqual(record["usage"]["input_tokens"], 100)
        self.assertEqual(record["usage"]["output_tokens"], 10)

    def test_anthropic_stream_to_responses(self) -> None:
        converter = protocols.create_stream_converter("anthropic", "responses")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "type": "message_start",
                    "message": {
                        "model": "m",
                        "usage": {"input_tokens": 40, "output_tokens": 0},
                    },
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
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": "{}",
                    },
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
        self.assertIn("event: response.created", text)
        self.assertIn("event: response.output_text.delta", text)
        self.assertIn('"delta": "hello"', text)
        self.assertIn("event: response.function_call_arguments.delta", text)
        self.assertIn("event: response.output_item.done", text)
        self.assertIn("event: response.completed", text)
        self.assertIn('"input_tokens": 40', text)
        self.assertIn('"output_tokens": 10', text)
        self.assertIn('"call_id": "toolu_1"', text)


class ResponsesExtractionTests(unittest.TestCase):
    SSE = (
        'event: response.created\ndata: {"type":"response.created",'
        '"response":{"id":"resp_1","model":"m","output":[]}}\n\n'
        'event: response.output_item.added\ndata: {"type":"response.output_item.added",'
        '"output_index":0,"item":{"id":"fc_1","type":"function_call",'
        '"call_id":"call_1","name":"Read"}}\n\n'
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        '"item_id":"msg_1","output_index":0,"delta":"hi"}\n\n'
        'event: response.completed\ndata: {"type":"response.completed",'
        '"response":{"id":"resp_1","model":"m","status":"completed",'
        '"output":[{"type":"function_call","call_id":"call_1","name":"Read"}],'
        '"usage":{"input_tokens":7,"output_tokens":3,'
        '"input_tokens_details":{"cached_tokens":2}}}}\n\n'
    ).encode()

    def test_extractors(self) -> None:
        usage = protocols.extract_usage_from_sse(self.SSE, "responses")
        assert usage is not None
        self.assertEqual(usage["model"], "m")
        self.assertEqual(usage["stop_reason"], "tool_use")
        self.assertEqual(usage["usage"]["input_tokens"], 7)
        self.assertEqual(usage["usage"]["output_tokens"], 3)
        self.assertEqual(usage["usage"]["cache_read_input_tokens"], 2)
        self.assertEqual(protocols.extract_output_from_sse(self.SSE, "responses"), "hi")
        self.assertEqual(
            protocols.extract_tool_names_from_sse(self.SSE, "responses"),
            ["Read"],
        )

    def test_nonstream_extract_and_tool_names(self) -> None:
        body = {
            "id": "resp_1",
            "object": "response",
            "status": "completed",
            "model": "m",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "yo"}],
                },
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "Grep",
                },
            ],
            "usage": {"input_tokens": 4, "output_tokens": 2},
        }
        data = json.dumps(body).encode()
        self.assertEqual(protocols.extract_output_from_sse(data, "responses"), "yo")
        self.assertEqual(
            protocols.get_protocol("responses").response_tool_names(body),
            ["Grep"],
        )
        self.assertEqual(
            protocols.extract_tool_names_from_sse(data, "responses"), ["Grep"]
        )


class ResponsesReviewRegressionTests(unittest.TestCase):
    def test_encoder_emits_item_added_once_per_item(self) -> None:
        converter = protocols.create_stream_converter("anthropic", "responses")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "a"},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "b"},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "thinking_delta", "thinking": "t1"},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "thinking_delta", "thinking": "t2"},
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertEqual(text.count("event: response.output_item.added"), 2)
        self.assertEqual(text.count("event: response.content_part.added"), 1)
        self.assertEqual(text.count("event: response.reasoning_summary_part.added"), 1)
        self.assertEqual(text.count("event: response.output_text.delta"), 2)

    def test_failed_and_error_streams_are_not_success(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "type": "response.failed",
                    "response": {
                        "id": "resp_1",
                        "model": "m",
                        "status": "failed",
                        "output": [],
                        "error": {"message": "boom"},
                    },
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn("event: error", text)
        self.assertIn('"message": "boom"', text)
        self.assertNotIn('"end_turn"', text)
        self.assertNotIn("message_start", text)
        self.assertIsNotNone(converter.error)
        converter2 = protocols.create_stream_converter("responses", "anthropic")
        out2: list[str] = []
        out2.extend(
            converter2.feed(
                {
                    "type": "error",
                    "code": "rate_limit_exceeded",
                    "message": "slow down",
                }
            )
        )
        out2.extend(converter2.finish())
        text2 = "".join(out2)
        self.assertIn("event: error", text2)
        self.assertIn('"type": "rate_limit_error"', text2)
        self.assertIn('"message": "slow down"', text2)
        self.assertNotIn("message_start", text2)

    def test_empty_converted_stream_fails_explicitly(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        self.assertFalse(converter.has_output)
        fail = "".join(converter.fail("upstream returned an empty response stream"))
        self.assertIn("event: error", fail)
        self.assertIn('"message": "upstream returned an empty response stream"', fail)
        self.assertEqual(converter.finish(), [])

    def test_anthropic_error_event_converts_to_openai_error(self) -> None:
        converter = protocols.create_stream_converter("anthropic", "openai")
        out = converter.feed(
            {
                "type": "message_start",
                "message": {
                    "model": "m",
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                },
            }
        )
        out.extend(
            converter.feed(
                {
                    "type": "error",
                    "error": {"type": "overloaded_error", "message": "Overloaded"},
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn('"error"', text)
        self.assertIn("Overloaded", text)
        self.assertNotIn("[DONE]", text)
        self.assertFalse(converter.has_output)

    def test_empty_completed_stream_with_usage_is_not_output(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        converter.feed(
            {
                "type": "response.completed",
                "response": {
                    "id": "r",
                    "model": "m",
                    "status": "completed",
                    "output": [],
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            }
        )
        self.assertFalse(converter.has_output)

    def test_failed_stream_with_partial_output_keeps_model(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        out = converter.feed(
            {
                "type": "response.failed",
                "response": {
                    "id": "r",
                    "model": "real-model",
                    "status": "failed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "part"}],
                        }
                    ],
                    "error": {"message": "boom"},
                },
            }
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn('"model": "real-model"', text)
        self.assertIn("event: error", text)
        self.assertEqual(converter.stop_reason, "error")

    def test_duplicate_error_chunks_emit_one_error_event(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        out = converter.feed({"type": "error", "error": {"message": "bad"}})
        out.extend(converter.feed({"type": "error", "error": {"message": "bad2"}}))
        out.extend(converter.finish())
        text = "".join(out)
        self.assertEqual(text.count("event: error"), 1)
        self.assertIn('"message": "bad"', text)

    def test_upstream_error_mapping(self) -> None:
        from agent_gateway.services.proxy.protocols.mapping import (
            anthropic_error_type,
            upstream_error,
        )

        self.assertEqual(anthropic_error_type("RateLimitError"), "rate_limit_error")
        self.assertEqual(
            anthropic_error_type("context_length_exceeded"),
            "invalid_request_error",
        )
        self.assertEqual(upstream_error("boom"), ("api_error", "boom"))
        self.assertEqual(
            upstream_error({"type": "error", "code": "overloaded", "message": "busy"}),
            ("overloaded_error", "busy"),
        )

    def test_completed_only_stream_emits_text_and_tool(self) -> None:
        converter = protocols.create_stream_converter("responses", "anthropic")
        out: list[str] = []
        out.extend(
            converter.feed(
                {
                    "type": "response.created",
                    "response": {"id": "resp_1", "model": "m", "output": []},
                }
            )
        )
        out.extend(
            converter.feed(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_1",
                        "model": "m",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "hello"}],
                            },
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "Read",
                                "arguments": '{"p":1}',
                            },
                        ],
                        "usage": {"input_tokens": 5, "output_tokens": 2},
                    },
                }
            )
        )
        out.extend(converter.finish())
        text = "".join(out)
        self.assertIn('"text": "hello"', text)
        self.assertIn('"type": "tool_use"', text)
        self.assertIn('"partial_json": "{\\"p\\":1}"', text)
        self.assertIn('"stop_reason": "tool_use"', text)


class ResponsesRequestContextTests(unittest.TestCase):
    def test_session_context_and_tool_outputs(self) -> None:
        from agent_gateway.services.proxy import usage_extract

        body: dict[str, Any] = {
            "model": "m",
            "instructions": "SYS",
            "tools": [{"type": "function", "name": "Read"}],
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "Read",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "file body",
                },
            ],
        }
        other = dict(body, input=[{"role": "user", "content": "different"}])
        self.assertNotEqual(
            usage_extract.compute_session_key(body),
            usage_extract.compute_session_key(other),
        )
        ctx = usage_extract.extract_request_context(body)
        self.assertEqual(ctx["input_message_count"], 3)
        self.assertEqual(ctx["has_tool_result"], 1)
        self.assertEqual(ctx["request_type"], "tool_result")
        self.assertIn("hi", ctx["input_preview"])
        outputs = usage_extract.extract_tool_outputs(body, "responses")
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["tool_name"], "Read")
        self.assertEqual(outputs[0]["output_text"], "file body")
        failed = {
            "object": "response",
            "status": "failed",
            "output": [],
            "error": {"message": "boom"},
        }
        resp_ctx = usage_extract.extract_response_context(failed)
        self.assertEqual(resp_ctx["stop_reason"], "error")
        self.assertEqual(resp_ctx["response_valid"], 0)
