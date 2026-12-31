"""Protocol-format response note injectors: OpenAI and Responses (stream and body)."""

from __future__ import annotations

import json
import unittest
from typing import Any

from agent_gateway.services.proxy.proxy_response_note import (
    NoteBodyBuffer,
    OpenAISSEInjector,
    ResponsesSSEInjector,
    SSENoteInjector,
    SEG_JOIN,
)


def _data_events(text: str) -> list[Any]:
    out: list[Any] = []
    for line in text.splitlines():
        if line.startswith("data: ") and line[6:].strip() != "[DONE]":
            parsed = json.loads(line[6:])
            if isinstance(parsed, dict):
                out.append(parsed)
    return out


def _sse_events(text: str) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        etype = ""
        payload: Any = None
        for line in block.splitlines():
            if line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: "):
                parsed = json.loads(line[6:])
                if isinstance(parsed, dict):
                    payload = parsed
        if etype and payload is not None:
            out.append((etype, payload))
    return out


class OpenAINoteUnitTests(unittest.TestCase):
    _CHUNKS = [
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-x",
            "choices": [
                {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}
            ],
        },
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-x",
            "choices": [
                {"index": 0, "delta": {"content": "hello"}, "finish_reason": None}
            ],
        },
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-x",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-x",
            "choices": [],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 20},
            },
        },
    ]

    @staticmethod
    def _stream(chunks: list[Any]) -> str:
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return body + "data: [DONE]\n\n"

    def test_note_chunk_injected_before_finish_with_context(self) -> None:
        injector = OpenAISSEInjector([], "zh-Hans")
        payload = self._stream(self._CHUNKS).encode()
        out = b""
        for start in range(0, len(payload), 17):
            out += injector.feed(payload[start : start + 17])
        out += injector.finish()
        text = out.decode()
        events = _data_events(text)
        note_pos = next(
            i
            for i, event in enumerate(events)
            if any(
                SEG_JOIN in str((choice.get("delta") or {}).get("content", ""))
                for choice in event.get("choices", [])
            )
        )
        finish_pos = next(
            i
            for i, event in enumerate(events)
            if any(
                choice.get("finish_reason") == "stop"
                for choice in event.get("choices", [])
            )
        )
        self.assertLess(note_pos, finish_pos)
        note_text = events[note_pos]["choices"][0]["delta"]["content"]
        self.assertEqual(note_text, "\n\ngpt-x | 上下文 100 | 无改写")
        self.assertEqual(events[note_pos]["choices"][0]["index"], 0)
        self.assertIn("data: [DONE]", text)

    def test_note_skipped_for_tool_call_stream(self) -> None:
        chunks = [
            self._CHUNKS[0],
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-x",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "Read", "arguments": ""},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-x",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            },
        ]
        injector = OpenAISSEInjector([], "zh-Hans")
        text = (
            injector.feed(self._stream(chunks).encode()) + injector.finish()
        ).decode()
        self.assertNotIn(SEG_JOIN, text)

    def test_note_skipped_for_structured_reply(self) -> None:
        chunks = [
            self._CHUNKS[0],
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-x",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": '{"ok": true}'},
                        "finish_reason": None,
                    }
                ],
            },
            self._CHUNKS[2],
        ]
        injector = OpenAISSEInjector([], "zh-Hans")
        text = (
            injector.feed(self._stream(chunks).encode()) + injector.finish()
        ).decode()
        self.assertNotIn(SEG_JOIN, text)

    def test_body_buffer_appends_to_openai_message(self) -> None:
        buffer = NoteBodyBuffer([], "zh-Hans", api_format="openai")
        body = {
            "model": "gpt-x",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "hi"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 3},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertEqual(
            rendered["choices"][0]["message"]["content"],
            "hi\n\ngpt-x | 上下文 120 | 无改写",
        )

    def test_body_buffer_tool_call_and_json_untouched(self) -> None:
        for message, finish in (
            (
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c", "type": "function"}],
                },
                "tool_calls",
            ),
            ({"role": "assistant", "content": '{"ok": true}'}, "stop"),
        ):
            buffer = NoteBodyBuffer([], "zh-Hans", api_format="openai")
            body = {
                "model": "gpt-x",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10},
            }
            buffer.feed(json.dumps(body).encode())
            rendered = json.loads(buffer.finish())
            self.assertEqual(rendered["choices"][0]["message"], message)


class ResponsesNoteUnitTests(unittest.TestCase):
    _EVENTS = [
        (
            "response.created",
            {
                "type": "response.created",
                "response": {"id": "resp_1", "model": "resp-x", "output": []},
            },
        ),
        (
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "delta": "hello",
            },
        ),
        (
            "response.output_text.done",
            {
                "type": "response.output_text.done",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "text": "hello",
            },
        ),
        (
            "response.content_part.done",
            {
                "type": "response.content_part.done",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": "hello", "annotations": []},
            },
        ),
        (
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": "hello", "annotations": []}
                    ],
                },
            },
        ),
        (
            "response.completed",
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "model": "resp-x",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "hello",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {
                        "input_tokens": 50,
                        "output_tokens": 5,
                        "input_tokens_details": {"cached_tokens": 10},
                    },
                },
            },
        ),
    ]

    @staticmethod
    def _stream(events: list[Any]) -> str:
        return "".join(
            f"event: {etype}\ndata: {json.dumps(payload)}\n\n"
            for etype, payload in events
        )

    def test_note_delta_inserted_before_text_done(self) -> None:
        injector = ResponsesSSEInjector([], "zh-Hans")
        out = (
            injector.feed(self._stream(self._EVENTS).encode()) + injector.finish()
        ).decode()
        events = _sse_events(out)
        note_pos = next(
            i
            for i, (etype, data) in enumerate(events)
            if etype == "response.output_text.delta"
            and SEG_JOIN in str(data.get("delta", ""))
        )
        done_pos = next(
            i
            for i, (etype, _) in enumerate(events)
            if etype == "response.output_text.done"
        )
        self.assertLess(note_pos, done_pos)
        note_payload = events[note_pos][1]
        self.assertEqual(note_payload["item_id"], "msg_1")
        self.assertEqual(note_payload["output_index"], 0)
        expected = "hello\n\nresp-x | 上下文 50 | 无改写"
        self.assertEqual(note_payload["delta"], "\n\nresp-x | 上下文 50 | 无改写")
        done = next(
            data for etype, data in events if etype == "response.output_text.done"
        )
        self.assertEqual(done["text"], expected)
        part = next(
            data for etype, data in events if etype == "response.content_part.done"
        )
        self.assertEqual(part["part"]["text"], expected)
        item = next(
            data for etype, data in events if etype == "response.output_item.done"
        )
        self.assertEqual(item["item"]["content"][0]["text"], expected)
        completed = next(
            data for etype, data in events if etype == "response.completed"
        )
        self.assertEqual(
            completed["response"]["output"][0]["content"][0]["text"], expected
        )

    def test_note_skipped_for_function_call_output(self) -> None:
        events = [
            self._EVENTS[0],
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_1",
                        "model": "resp-x",
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "Read",
                                "arguments": "{}",
                            }
                        ],
                        "usage": {"input_tokens": 20, "output_tokens": 2},
                    },
                },
            ),
        ]
        injector = ResponsesSSEInjector([], "zh-Hans")
        out = (
            injector.feed(self._stream(events).encode()) + injector.finish()
        ).decode()
        self.assertNotIn(SEG_JOIN, out)

    def test_note_skipped_for_structured_reply(self) -> None:
        text = '{"ok": true}'
        events = [
            self._EVENTS[0],
            (
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 0,
                    "text": text,
                },
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_1",
                        "model": "resp-x",
                        "status": "completed",
                        "output": [
                            {
                                "id": "msg_1",
                                "type": "message",
                                "content": [{"type": "output_text", "text": text}],
                            }
                        ],
                        "usage": {"input_tokens": 20},
                    },
                },
            ),
        ]
        injector = ResponsesSSEInjector([], "zh-Hans")
        out = (
            injector.feed(self._stream(events).encode()) + injector.finish()
        ).decode()
        self.assertNotIn(SEG_JOIN, out)

    def test_note_injected_when_stream_has_no_done_event(self) -> None:
        events = [
            self._EVENTS[0],
            self._EVENTS[1],
            self._EVENTS[-1],
        ]
        injector = ResponsesSSEInjector([], "zh-Hans")
        out = (
            injector.feed(self._stream(events).encode()) + injector.finish()
        ).decode()
        parsed = _sse_events(out)
        note_pos = next(
            i
            for i, (etype, data) in enumerate(parsed)
            if etype == "response.output_text.delta"
            and SEG_JOIN in str(data.get("delta", ""))
        )
        completed_pos = next(
            i for i, (etype, _) in enumerate(parsed) if etype == "response.completed"
        )
        self.assertLess(note_pos, completed_pos)
        completed = parsed[completed_pos][1]
        self.assertIn(
            SEG_JOIN, completed["response"]["output"][0]["content"][0]["text"]
        )

    def test_body_buffer_appends_to_responses_output(self) -> None:
        buffer = NoteBodyBuffer([], "zh-Hans", api_format="responses")
        body = {
            "model": "resp-x",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hi"}],
                }
            ],
            "usage": {"input_tokens": 80, "output_tokens": 2},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertEqual(
            rendered["output"][0]["content"][0]["text"],
            "hi\n\nresp-x | 上下文 80 | 无改写",
        )

    def test_body_buffer_function_call_untouched(self) -> None:
        buffer = NoteBodyBuffer([], "zh-Hans", api_format="responses")
        body = {
            "model": "resp-x",
            "output": [{"type": "function_call", "name": "Read", "arguments": "{}"}],
            "usage": {"input_tokens": 10},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertEqual(rendered["output"][0]["type"], "function_call")
        self.assertNotIn(SEG_JOIN, json.dumps(rendered))

    def test_body_buffer_skips_failed_status(self) -> None:
        buffer = NoteBodyBuffer([], "zh-Hans", api_format="responses")
        body = {
            "status": "failed",
            "model": "resp-x",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "partial"}],
                }
            ],
            "usage": {"input_tokens": 10},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertEqual(rendered["output"][0]["content"][0]["text"], "partial")

    def test_body_buffer_skips_json_split_across_blocks(self) -> None:
        buffer = NoteBodyBuffer([], "zh-Hans", api_format="responses")
        body = {
            "model": "resp-x",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": '{"ok":'},
                        {"type": "output_text", "text": " true}"},
                    ],
                }
            ],
            "usage": {"input_tokens": 10},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertNotIn(SEG_JOIN, json.dumps(rendered))


class NoteEdgeUnitTests(unittest.TestCase):
    def test_anthropic_stop_then_error_does_not_inject(self) -> None:
        sse = (
            'event: message_start\ndata: {"type":"message_start","message":{"model":"m","usage":{"input_tokens":5}}}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
            'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
        )
        injector = SSENoteInjector([], "zh-Hans")
        out = injector.feed(sse.encode()) + injector.finish()
        self.assertNotIn(SEG_JOIN, out.decode())
        self.assertIn("content_block_stop", out.decode())
        self.assertIn("event: error", out.decode())
        self.assertLess(
            out.decode().index("content_block_stop"),
            out.decode().index("event: error"),
        )

    def test_openai_finish_chunk_with_content_keeps_order(self) -> None:
        chunks = [
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-x",
                "choices": [{"index": 0, "delta": {"content": "hel"}}],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-x",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "lo"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 30},
            },
        ]
        stream = (
            "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        )
        injector = OpenAISSEInjector([], "zh-Hans")
        out = (injector.feed(stream.encode()) + injector.finish()).decode()
        text_parts: list[str] = []
        for event in _data_events(out):
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if isinstance(content, str):
                    text_parts.append(content)
        self.assertEqual(
            "".join(text_parts),
            "hello\n\ngpt-x | 上下文 30 | 无改写",
        )

    def test_openai_finish_chunk_missing_meta_reuses_previous(self) -> None:
        chunks = [
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-x",
                "choices": [{"index": 0, "delta": {"content": "hi"}}],
            },
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        stream = (
            "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        )
        injector = OpenAISSEInjector([], "zh-Hans")
        out = (injector.feed(stream.encode()) + injector.finish()).decode()
        note_event = next(
            event for event in _data_events(out) if SEG_JOIN in json.dumps(event)
        )
        self.assertEqual(note_event["id"], "c1")
        self.assertEqual(note_event["object"], "chat.completion.chunk")
        self.assertEqual(note_event["created"], 1)
        self.assertEqual(note_event["model"], "gpt-x")

    def test_openai_body_appends_all_eligible_choices(self) -> None:
        buffer = NoteBodyBuffer([], "zh-Hans", api_format="openai")
        body = {
            "model": "gpt-x",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{}],
                    },
                    "finish_reason": "tool_calls",
                },
                {
                    "index": 1,
                    "message": {"role": "assistant", "content": "a"},
                    "finish_reason": "stop",
                },
                {
                    "index": 2,
                    "message": {"role": "assistant", "content": "b"},
                    "finish_reason": "stop",
                },
            ],
            "usage": {"prompt_tokens": 10},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertIsNone(rendered["choices"][0]["message"]["content"])
        self.assertTrue(rendered["choices"][1]["message"]["content"].endswith("无改写"))
        self.assertTrue(rendered["choices"][2]["message"]["content"].endswith("无改写"))

    def test_responses_multi_content_part_uses_last_content_index(self) -> None:
        events = [
            (
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "a",
                },
            ),
            (
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 1,
                    "delta": "b",
                },
            ),
            (
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 1,
                    "text": "b",
                },
            ),
            (
                "response.content_part.done",
                {
                    "type": "response.content_part.done",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 1,
                    "part": {"type": "output_text", "text": "b"},
                },
            ),
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "msg_1",
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "a"},
                            {"type": "output_text", "text": "b"},
                        ],
                    },
                },
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {
                        "model": "resp-x",
                        "output": [
                            {
                                "id": "msg_1",
                                "type": "message",
                                "content": [
                                    {"type": "output_text", "text": "a"},
                                    {"type": "output_text", "text": "b"},
                                ],
                            }
                        ],
                        "usage": {"input_tokens": 15},
                    },
                },
            ),
        ]
        stream = "".join(
            f"event: {etype}\ndata: {json.dumps(payload)}\n\n"
            for etype, payload in events
        )
        injector = ResponsesSSEInjector([], "zh-Hans")
        out = (injector.feed(stream.encode()) + injector.finish()).decode()
        parsed = _sse_events(out)
        note = next(
            data
            for etype, data in parsed
            if etype == "response.output_text.delta"
            and SEG_JOIN in str(data.get("delta"))
        )
        self.assertEqual(note["content_index"], 1)
        completed = next(
            data for etype, data in parsed if etype == "response.completed"
        )
        blocks = completed["response"]["output"][0]["content"]
        self.assertEqual(blocks[0]["text"], "a")
        self.assertIn(SEG_JOIN, blocks[1]["text"])

    def test_responses_missing_item_id_uses_event_item_id(self) -> None:
        events = [
            (
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": "msg_9",
                    "output_index": 0,
                    "content_index": 0,
                    "text": "hi",
                },
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {
                        "model": "resp-x",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "hi"}],
                            }
                        ],
                        "usage": {"input_tokens": 12},
                    },
                },
            ),
        ]
        stream = "".join(
            f"event: {etype}\ndata: {json.dumps(payload)}\n\n"
            for etype, payload in events
        )
        injector = ResponsesSSEInjector([], "zh-Hans")
        out = (injector.feed(stream.encode()) + injector.finish()).decode()
        parsed = _sse_events(out)
        note = next(
            data
            for etype, data in parsed
            if etype == "response.output_text.delta"
            and SEG_JOIN in str(data.get("delta"))
        )
        self.assertEqual(note["item_id"], "msg_9")
        completed = next(
            data for etype, data in parsed if etype == "response.completed"
        )
        self.assertIn(
            SEG_JOIN, completed["response"]["output"][0]["content"][0]["text"]
        )
