"""Tests for the daily-cost segment in response notes."""

from __future__ import annotations

import json
import sqlite3
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest import mock

from tests.test_token_proxy import ProxyTestBase
from agent_gateway.services.proxy import usage_constants
from agent_gateway.services.proxy.proxy_response_note import (
    NoteBodyBuffer,
    SSENoteInjector,
    build_note,
    is_note_line,
    strip_notes_from_text,
)


class NoteCostSegmentUnitTests(unittest.TestCase):
    def test_build_note_appends_cost_in_both_languages(self) -> None:
        zh = build_note(
            "display-model",
            [],
            "zh-Hans",
            cost=("33.51", "¥"),
            cost_model="demo-model",
        )
        self.assertEqual(zh, "demo-model - 已使用 33.51¥ | 无改写")
        en = build_note(
            "display-model",
            [],
            "en",
            cost=("33.51", "$"),
            cost_model="demo-model",
        )
        self.assertEqual(en, "demo-model - 33.51$ used today | no rewrite")
        self.assertEqual(
            build_note("display-model", [], "zh-Hans"), "display-model | 无改写"
        )
        self.assertEqual(
            build_note("display-model", [], "zh-Hans", cost_model="alias-x"),
            "alias-x | 无改写",
        )
        self.assertIsNone(build_note("", [], "zh-Hans", cost=("1.00", "¥")))

    def test_sse_injector_uses_late_usage_and_keeps_all_block_stops(self) -> None:
        sse = (
            'event: message_start\ndata: {"type":"message_start","message":{"model":"resp-model","usage":{"input_tokens":0,"output_tokens":0}}}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"plan"}}\n\n'
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"hello"}}\n\n'
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n'
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":100,"output_tokens":5,"cache_read_input_tokens":60}}\n\n'
            'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
        injector = SSENoteInjector([], "zh-Hans")
        out = injector.feed(sse.encode()).decode() + injector.finish().decode()
        events = [
            json.loads(line[6:])
            for line in out.split("\n")
            if line.startswith("data: ")
        ]
        stops = [e["index"] for e in events if e["type"] == "content_block_stop"]
        self.assertEqual(stops, [0, 1])
        note_pos = next(
            i
            for i, e in enumerate(events)
            if e.get("type") == "content_block_delta"
            and "上下文 160" in e["delta"].get("text", "")
        )
        stop_pos = next(
            i
            for i, e in enumerate(events)
            if e.get("type") == "content_block_stop" and e["index"] == 1
        )
        self.assertEqual(note_pos, stop_pos - 1)
        self.assertIn("resp-model", events[note_pos]["delta"]["text"])

    def test_echo_with_cost_segment_is_stripped(self) -> None:
        line = "demo-model - 已使用 33.51¥ | 上下文 1.2 万 | 无改写"
        self.assertTrue(is_note_line(line))
        en_line = "demo-model - 33.51$ used today | 12K context | no rewrite"
        self.assertTrue(is_note_line(en_line))
        slash_line = "org/model - 已使用 33.51¥ | 上下文 1.2 万 | 无改写"
        self.assertTrue(is_note_line(slash_line))
        legacy_line = "demo-model | 上下文 1.2 万 | 无改写 | demo-model - 已使用 33.51¥"
        self.assertTrue(is_note_line(legacy_line))
        text = f"answer\n\n{line}\nmore"
        cleaned, removed = strip_notes_from_text(text)
        self.assertEqual(removed, 1)
        self.assertEqual(cleaned, "answer\nmore")
        self.assertFalse(is_note_line("a | b | c"))

    def test_sse_injector_and_body_buffer_use_cost_lookup(self) -> None:
        sse = (
            'event: message_start\ndata: {"type":"message_start","message":{"model":"resp-model","usage":{"input_tokens":5}}}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
            'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
        injector = SSENoteInjector(
            [],
            "zh-Hans",
            cost_lookup=lambda provider, model: (
                ("33.51", "¥") if (provider, model) == ("fake", "up-a") else None
            ),
            billing_provider="fake",
            billing_model="up-a",
            note_model="alias-x",
        )
        out = injector.feed(sse.encode()).decode() + injector.finish().decode()
        self.assertIn("alias-x - 已使用 33.51¥ |", out)
        self.assertNotIn("| alias-x - 已使用", out)

        buffer = NoteBodyBuffer(
            [],
            "zh-Hans",
            cost_lookup=lambda provider, model: ("33.51", "¥"),
            billing_provider="fake",
            billing_model="up-a",
        )
        body = {
            "model": "up-a",
            "content": [{"type": "text", "text": "hello"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        buffer.feed(json.dumps(body).encode())
        rendered = json.loads(buffer.finish())
        self.assertIn("up-a - 已使用 33.51¥ |", rendered["content"][-1]["text"])
        self.assertNotIn("| up-a - 已使用", rendered["content"][-1]["text"])


class ProxyNoteCostIntegrationTests(ProxyTestBase):
    provider_format = "anthropic"

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        with sqlite3.connect(usage_constants.db_path()) as conn:
            conn.execute("DELETE FROM api_usage WHERE requested_model LIKE 'note-%'")
            conn.commit()

    async def test_note_shows_today_cost_with_hit_model_label(self) -> None:
        providers = [
            {
                "name": "fake",
                "url": f"http://127.0.0.1:{self.upstream_server.port}",
                "api_format": "anthropic",
                "api_key": "",
                "models": ["note-up-a", "note-up-b"],
                "aliases": {
                    "note-alias-x": "note-up-a",
                    "note-alias-y": "note-up-b",
                },
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers_json=json.dumps(providers),
            providers=tuple(providers),
            response_note_enabled=True,
        )
        with sqlite3.connect(usage_constants.db_path()) as conn:
            conn.execute(
                "INSERT INTO api_usage (timestamp, model, requested_model, upstream_model, "
                "input_tokens, output_tokens, tenant_id, route_tier) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    "note-up-a",
                    "note-alias-x",
                    "note-up-a",
                    3351,
                    0,
                    "local",
                    "fake",
                ),
            )
            conn.commit()
        pricing_payload = {
            "currency_symbol": "¥",
            "models": [
                {
                    "provider": "fake",
                    "model": "note-up-a",
                    "formula": "input_tokens * 1 / 100",
                }
            ],
        }
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "note-up-a",
                "content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        )
        with (
            mock.patch(
                "agent_gateway.core.config.proxy_pricing",
                return_value=pricing_payload,
            ),
            mock.patch(
                "agent_gateway.services.proxy.proxy_rewrite.ui_language",
                return_value="zh-Hans",
            ),
        ):
            resp = await self.proxy.post(
                "/v1/messages",
                json={
                    "model": "note-alias-x",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("note-alias-x - 已使用 33.51¥ |", text)
        self.assertNotIn("| note-alias-x - 已使用", text)

        self.upstream.enqueue_json(
            {
                "id": "msg_2",
                "type": "message",
                "role": "assistant",
                "model": "note-up-b",
                "content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        )
        with (
            mock.patch(
                "agent_gateway.core.config.proxy_pricing", return_value=pricing_payload
            ),
            mock.patch(
                "agent_gateway.services.proxy.proxy_rewrite.ui_language",
                return_value="zh-Hans",
            ),
        ):
            resp2 = await self.proxy.post(
                "/v1/messages",
                json={
                    "model": "note-alias-y",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            text2 = await resp2.text()
        self.assertNotIn("已使用", text2)

        self.upstream.enqueue_json(
            {
                "id": "msg_3",
                "type": "message",
                "role": "assistant",
                "model": "note-up-a",
                "content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        )
        with (
            mock.patch(
                "agent_gateway.core.config.proxy_pricing", return_value=pricing_payload
            ),
            mock.patch(
                "agent_gateway.services.proxy.proxy_rewrite.ui_language",
                return_value="zh-Hans",
            ),
        ):
            resp3 = await self.proxy.post(
                "/v1/messages",
                json={
                    "model": "note-unmatched",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            text3 = await resp3.text()
        self.assertIn("note-up-a - 已使用 ", text3)
        self.assertNotIn("note-unmatched", text3)


if __name__ == "__main__":
    unittest.main()
